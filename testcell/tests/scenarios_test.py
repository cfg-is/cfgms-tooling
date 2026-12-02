#!/usr/bin/env python3
"""Tests for the load scenarios, the target fence, the kill switch check and the
grant client. Run: python3 testcell/tests/scenarios_test.py"""

from __future__ import annotations

import contextlib
import io
import json
import os
import ssl
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, str(Path(__file__).resolve().parents[1] / "load"))
sys.path.insert(2, str(Path(__file__).resolve().parents[1]))

import cell  # noqa: E402
import credstore  # noqa: E402
import driver  # noqa: E402
import fence  # noqa: E402
import grant  # noqa: E402
from driver_test import CONTROLLER, ROWS, SID1, SID2, FakeClock, FakeCLI, composition, done, status_json  # noqa: E402

TENANT = "load-synthetic"
# Generated per run: no static secret in the tests.
CRED = "cfgag_" + secrets.token_hex(6) + "_" + secrets.token_urlsafe(24)
PUBLIC = "https://controller-api.example:8443"
RUN, RESULT = "run-0001", "result-0001"


def grant_comp(tmp, enabled, **over):
    load = {"scenarios": enabled,
            "grant": {"api_url": PUBLIC, "credential": {"systemd_credential": "load-grant"}},
            "script_run": {"script_id": "load-probe", "version": "1.0.0"},
            "web_session": {"authenticator": "load-operator"},
            "workflow_run": {"workflow": "load-probe-workflow", "version": "1.0.0"}}
    load.update(over)
    return composition(tmp, **load)


def results(tmp):
    return driver.read_results(os.path.join(tmp, "results"))[0]


def steps(rows):
    return [f"{r['scenario']}/{r['step']}" for r in rows]


class FakeController:
    """The automation grant routes the scenarios call, answered from tables."""

    def __init__(self, run_tenant=TENANT, result_statuses=("running", "completed"), script_status=201,
                 device_count=1, failed_jobs=0):
        self.requests, self.run_tenant = [], run_tenant
        self.result_statuses = list(result_statuses)
        self.script_status = script_status
        self.device_count, self.failed_jobs = device_count, failed_jobs

    def handle(self, method, path, headers, body):
        self.requests.append({"method": method, "path": path, "auth": headers.get("Authorization"),
                              "body": body})
        base = f"/api/v1/automation/runs/{RUN}"
        if method == "POST" and path == "/api/v1/automation/runs":
            return 201, {"data": {"run_id": RUN, "tenant_id": self.run_tenant or body["tenant_id"]}}
        if method == "POST" and path == base + "/end":
            return 200, {"data": {"run_id": RUN, "ended": True}}
        if method == "GET" and path == base + "/stewards":
            return 200, {"data": [{"id": SID1, "tenant_id": TENANT}, {"id": SID2, "tenant_id": TENANT}]}
        if method == "GET" and path.startswith(base + "/stewards/"):
            rest = path[len(base + "/stewards/"):]
            if rest.endswith("/dna"):
                return 200, {"data": {"attributes": {"os": "linux"}}}
            return 200, {"data": {"id": rest, "tenant_id": TENANT}}
        if method == "POST" and path == base + "/scripts":
            if self.script_status != 201:
                return self.script_status, {"error": {"code": "SCRIPT_NOT_APPROVED", "message": f"no {CRED}"}}
            return 201, {"data": {"run_id": RESULT, "tenant_id": TENANT, "device_count": self.device_count,
                                  "version": body["version"], "script_id": body["script_id"]}}
        if method == "GET" and path == f"{base}/results/{RESULT}":
            st = self.result_statuses.pop(0) if len(self.result_statuses) > 1 else self.result_statuses[0]
            return 200, {"data": {"run_id": RESULT, "status": st, "failed_jobs": self.failed_jobs}}
        return 404, {"error": {"code": "NOT_FOUND", "message": "x"}}

    def paths(self, method=None):
        return [r["path"] for r in self.requests if method in (None, r["method"])]


class Loopback:
    """A loopback HTTP server running a handler function(method, path, headers, body)
    -> (status, doc), or raw(handler) for full control of the reply."""

    def __init__(self, handle=None, raw=None):
        class H(BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                if raw is not None:
                    raw(self, body)
                    return
                status, doc = handle(self.command, self.path, dict(self.headers), body)
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _do

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def transport(self):
        """The grant module's real transport (redirect refusal included), with the
        https URL the client was given mapped onto this plain loopback server."""
        real = grant.urllib_transport(None)

        def transport(method, url, headers, body, timeout):
            assert url.startswith(PUBLIC + "/")
            return real(method, self.url + url[len(PUBLIC):], headers, body, timeout)
        return transport


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        Path(self.tmp, "rev").write_text("abc1234\n")
        self.clock = FakeClock()
        # Stand-in for the directory systemd fills from LoadCredentialEncrypted=: files
        # owner-only, as systemd creates them (the reader refuses anything wider).
        self.addCleanup(os.umask, os.umask(0o077))
        self.creds = os.path.join(self.tmp, "credentials")
        os.mkdir(self.creds, 0o700)
        self.put_grant(CRED + "\n")
        saved = os.environ.get("CREDENTIALS_DIRECTORY")
        os.environ["CREDENTIALS_DIRECTORY"] = self.creds
        self.addCleanup(lambda: os.environ.pop("CREDENTIALS_DIRECTORY", None) if saved is None
                        else os.environ.__setitem__("CREDENTIALS_DIRECTORY", saved))

    def put_grant(self, data):
        """Write the stand-in credential and leave its directory read-only (0500), as
        systemd does; the reader refuses a writable credentials directory."""
        os.chmod(self.creds, 0o700)
        Path(self.creds, "load-grant").write_bytes(data.encode() if isinstance(data, str) else data)
        os.chmod(self.creds, 0o500)

    def use_windows_store(self, reader):
        """Act as a Windows host whose Credential Manager answers through reader."""
        orig_platform, orig_reader = credstore.PLATFORM, credstore.read_windows_credential
        credstore.PLATFORM, credstore.read_windows_credential = "win32", reader

        def restore():
            credstore.PLATFORM, credstore.read_windows_credential = orig_platform, orig_reader
        self.addCleanup(restore)

    def tearDown(self):
        self._tmp.cleanup()

    def cycle(self, comp, cli=None, rows=ROWS, transport=None, cycle_no=0):
        cli = cli or FakeCLI(self.clock)
        driver.run_cycle(comp, driver.load_settings(comp), cycle_no, runner=cli, clock=self.clock,
                         sleep=self.clock.sleep, rows=rows, transport=transport)
        return cli, results(self.tmp)

    def with_server(self, ctl):
        srv = Loopback(ctl.handle)
        self.addCleanup(srv.close)
        return srv.transport()


# -- target fence ---------------------------------------------------------------------

class FenceTests(Base):
    def targets(self, rows, controller=CONTROLLER, real=None):
        comp = composition(self.tmp, scenarios=["config_push"])
        if real is not None:
            comp["real_stewards"] = real
        cli = FakeCLI(self.clock, controller=controller)
        ctx = driver.Context(comp, driver.load_settings(comp), cli, self.clock, self.clock.sleep,
                             driver.Recorder(os.path.join(self.tmp, "results")), "abc1234",
                             kill=fence.KillGuard(os.path.join(self.tmp, "KILL")))
        return driver.fenced_targets(ctx, rows), cli

    def test_all_four_conditions_met_is_a_target_in_name_order(self):
        targets, cli = self.targets(ROWS)
        self.assertEqual(targets, [SID1, SID2])
        # One confirmation call naming exactly the candidates, never the other tenant's.
        confirm = [c for c in cli.calls if c[3:5] == ["steward", "status"]]
        self.assertEqual(confirm, [["cfg", "--authenticator", "load-admin", "steward", "status",
                                    f"id:{SID1},{SID2}", "--json"]])

    def test_condition_1_an_undeclared_container_is_never_a_target(self):
        rows = [dict(r) for r in ROWS]
        rows[0]["declared"] = False          # SID2's container is surplus
        del rows[1]["declared"]              # SID1's row says nothing
        targets, _ = self.targets(rows)
        self.assertEqual(targets, [])

    def test_condition_2_an_identity_naming_another_tenant_is_never_a_target(self):
        rows = [dict(r) for r in ROWS]
        rows[1]["tenant_id"] = "other"
        targets, _ = self.targets(rows, controller={SID1: TENANT, SID2: TENANT})
        self.assertEqual(targets, [SID2])

    def test_condition_3_the_controller_must_place_it_in_the_load_tenant(self):
        targets, _ = self.targets(ROWS, controller={SID1: "other", SID2: TENANT})
        self.assertEqual(targets, [SID2])
        targets, _ = self.targets(ROWS, controller={SID2: TENANT})   # SID1 unknown to the controller
        self.assertEqual(targets, [SID2])

    def test_condition_4_a_declared_real_steward_is_never_a_target(self):
        targets, cli = self.targets(ROWS, real=[SID1])
        self.assertEqual(targets, [SID2])
        self.assertNotIn(SID1, " ".join(" ".join(c) for c in cli.calls))

    def test_an_id_whose_controller_rows_disagree_on_tenant_is_dropped(self):
        class Dup(FakeCLI):
            def __call__(self, argv, capture_output=True, text=True, timeout=None, **kw):
                self.calls.append(list(argv))
                return done(0, status_json([(SID1, TENANT), (SID1, "other"), (SID2, TENANT)]))
        comp = composition(self.tmp, scenarios=["config_push"])
        ctx = driver.Context(comp, driver.load_settings(comp), Dup(self.clock), self.clock, self.clock.sleep,
                             driver.Recorder(os.path.join(self.tmp, "results")), "abc1234",
                             kill=fence.KillGuard(os.path.join(self.tmp, "KILL")))
        self.assertEqual(driver.fenced_targets(ctx, ROWS), [SID2])
        self.assertEqual(cell.unique_tenants([("a", "t"), ("a", "u"), ("b", "t"), ("b", "t")]), {"b": "t"})

    def test_a_failed_confirmation_gives_no_targets_and_is_recorded(self):
        for answer in (done(1, "", "Error: 503 Service Unavailable"), done(0, "not json")):
            with self.subTest(answer=answer.stdout or answer.stderr):
                handlers = {("steward", "status"): answer}

                class Broken(FakeCLI):
                    def __call__(self, argv, capture_output=True, text=True, timeout=None, **kw):
                        self.calls.append(list(argv))
                        return handlers[("steward", "status")]
                comp = composition(self.tmp, scenarios=["config_push"])
                cli, rows = self.cycle(comp, cli=Broken(self.clock))
                self.assertFalse(any(c[3:5] == ["config", "upload"] for c in cli.calls))
                self.assertIn("cell/targets", steps(rows))
                self.assertEqual(rows[-1]["detail"], "no target stewards confirmed in the load tenant")
                os.remove(os.path.join(self.tmp, "results", os.listdir(os.path.join(self.tmp, "results"))[0]))

    def test_the_fence_gates_the_existing_scenarios_too(self):
        comp = composition(self.tmp)
        handlers = {("job", "submit"): done(0, "Job ID: b13b0aa9-2561-46f2-acd5-d1787acca0a8\nTarget count: 1\n"),
                    ("job", "status"): done(0, "Status:  completed\n")}
        cli, rows = self.cycle(comp, cli=FakeCLI(self.clock, handlers, controller={SID2: TENANT}))
        self.assertEqual(sorted(cli.uploaded), [SID2])
        pre = ["cfg", "--authenticator", "load-admin"]
        self.assertIn(pre + ["steward", "dna", f"id:{SID2}", "--json"], cli.calls)
        # Every selector names exactly the fenced steward: the job reaches SID2 only, not
        # every steward carrying the tag.
        self.assertIn(pre + ["job", "submit", "--selector", f"id:{SID2}", "--batch-size", "5"], cli.calls)
        self.assertEqual([c for c in cli.calls if c[3:5] == ["steward", "status"]],
                         [pre + ["steward", "status", f"id:{SID1},{SID2}", "--json"],   # the confirmation
                          pre + ["steward", "status", f"id:{SID2}", "--json"]])
        self.assertFalse(any(a.startswith("tag:") for c in cli.calls for a in c))
        self.assertTrue([r for r in rows if r["step"] == "job"][0]["ok"])

    def test_web_session_targets_only_the_fenced_stewards(self):
        cli, _ = self.cycle(grant_comp(self.tmp, ["web_session"]),
                            cli=FakeCLI(self.clock, controller={SID2: TENANT}))
        self.assertEqual(cli.calls[-1], ["cfg", "--authenticator", "load-operator", "steward", "status",
                                         f"id:{SID2}", "--json"])

    def test_a_job_that_targets_more_than_the_fence_is_not_followed(self):
        handlers = {("job", "submit"): done(0, "Job ID: b13b0aa9-2561-46f2-acd5-d1787acca0a8\nTarget count: 7\n")}
        cli, rows = self.cycle(composition(self.tmp, scenarios=["config_push"]), cli=FakeCLI(self.clock, handlers))
        self.assertFalse(any(c[3:5] == ["job", "status"] for c in cli.calls))
        job = rows[-1]
        self.assertEqual((job["step"], job["ok"], job["detail"]),
                         ("job", False, "job targets 7 stewards, the fence confirmed 2"))

    def test_an_empty_fence_means_no_action_in_any_scenario(self):
        ctl = FakeController()
        every = ["api_reads", "config_push", "api_read", "script_run", "web_session", "workflow_run"]
        for rows, controller in (([], CONTROLLER), (ROWS, {})):
            with self.subTest(rows=len(rows), controller=controller):
                cli, out = self.cycle(grant_comp(self.tmp, every), rows=rows,
                                      cli=FakeCLI(self.clock, controller=controller),
                                      transport=self.with_server(ctl))
                # Only the fence's own confirmation may run (when there are candidates).
                self.assertTrue(all(c[3:5] == ["steward", "status"] for c in cli.calls))
                self.assertEqual(len(cli.calls), 1 if rows else 0)
                self.assertEqual(ctl.requests, [])
                self.assertEqual(steps(out)[-1], "cell/no_targets")
                self.assertEqual(out[-1]["detail"], "no target stewards confirmed in the load tenant")
                os.remove(os.path.join(self.tmp, "results", os.listdir(os.path.join(self.tmp, "results"))[0]))

    def test_each_scenario_alone_does_nothing_without_targets(self):
        ctl = FakeController()
        comp = grant_comp(self.tmp, ["api_reads", "config_push", "api_read", "script_run", "web_session",
                                     "workflow_run"])
        cli = FakeCLI(self.clock)
        ctx = driver.Context(comp, driver.load_settings(comp), cli, self.clock, self.clock.sleep,
                             driver.Recorder(os.path.join(self.tmp, "results")), "abc1234",
                             kill=fence.KillGuard(os.path.join(self.tmp, "KILL")), transport=self.with_server(ctl))
        for name, fn in driver.RUNNERS.items():
            if name == "config_push":
                continue   # hv's scenario records its own "upload" failure without acting
            with self.subTest(scenario=name):
                fn(ctx, [], 0)
        driver.RUNNERS["config_push"](ctx, [], 0)
        self.assertEqual((cli.calls, ctl.requests), ([], []))
        with self.assertRaises(ValueError):
            fence.target_selector([])


# -- kill switch ----------------------------------------------------------------------

class KillSwitchTests(Base):
    def test_engaged_from_the_start_sends_nothing(self):
        Path(self.tmp, "KILL").write_text('{"by": "op", "reason": "maintenance"}')
        comp = composition(self.tmp)
        cli, rows = self.cycle(comp)
        self.assertEqual(cli.calls, [])
        self.assertEqual(steps(rows), ["cell/kill_switch"])
        self.assertIn("kill switch engaged", rows[0]["detail"])

    def test_checked_before_each_cli_action(self):
        kill = Path(self.tmp, "KILL")

        def engage(args):
            kill.write_text('{"by": "op", "reason": "now"}')
            return done(0, "ok\n")
        comp = composition(self.tmp)
        cli, rows = self.cycle(comp, cli=FakeCLI(self.clock, {("steward", "list"): engage}))
        self.assertEqual([c[3:5] for c in cli.calls],
                         [["steward", "status"], ["steward", "status"], ["steward", "list"]])
        self.assertEqual(steps(rows)[-1], "cell/kill_switch")
        self.assertIn("stopped before api_reads/steward_dna", rows[-1]["detail"])

    def test_engaged_at_the_start_does_not_even_read_the_cell(self):
        Path(self.tmp, "KILL").write_text("{}")
        comp = composition(self.tmp)
        reads = []
        orig_status, orig_podman = cell.status, cell.Podman
        cell.status = lambda c, rt: reads.append(1) or {"virtual": ROWS}
        cell.Podman = lambda: None
        try:
            cli = FakeCLI(self.clock)
            driver.run_cycle(comp, driver.load_settings(comp), 0, runner=cli, clock=self.clock,
                             sleep=self.clock.sleep)
        finally:
            cell.status, cell.Podman = orig_status, orig_podman
        self.assertEqual((reads, cli.calls), ([], []))
        self.assertEqual(steps(results(self.tmp)), ["cell/kill_switch"])

    def test_checked_before_each_job_status_poll(self):
        kill = Path(self.tmp, "KILL")

        def submit(args):
            kill.write_text("{}")
            return done(0, "Job ID: b13b0aa9-2561-46f2-acd5-d1787acca0a8\nTarget count: 2\n")
        comp = composition(self.tmp, scenarios=["config_push"])
        cli, rows = self.cycle(comp, cli=FakeCLI(self.clock, {("job", "submit"): submit}))
        self.assertFalse(any(c[3:5] == ["job", "status"] for c in cli.calls))
        self.assertIn("stopped before config_push/job_status", rows[-1]["detail"])

    def test_unreadable_state_fails_closed(self):
        Path(self.tmp, "state").write_text("a file where the state directory should be")
        comp = composition(self.tmp, kill_switch=os.path.join(self.tmp, "state", "KILL"))
        cli, rows = self.cycle(comp)
        self.assertEqual(cli.calls, [])
        self.assertEqual(steps(rows), ["cell/kill_switch"])
        self.assertIn("cannot be read", rows[0]["detail"])

    def test_a_symlink_loop_fails_closed(self):
        os.symlink(os.path.join(self.tmp, "KILL"), os.path.join(self.tmp, "KILL"))
        cli, rows = self.cycle(composition(self.tmp))
        self.assertEqual(cli.calls, [])
        self.assertEqual(steps(rows), ["cell/kill_switch"])

    def test_a_dangling_symlink_is_engaged(self):
        os.symlink(os.path.join(self.tmp, "no-such-target"), os.path.join(self.tmp, "KILL"))
        cli, rows = self.cycle(composition(self.tmp))
        self.assertEqual(cli.calls, [])
        self.assertEqual(steps(rows), ["cell/kill_switch"])
        self.assertIn("kill switch engaged", rows[0]["detail"])

    def test_without_a_kill_switch_nothing_is_sent(self):
        comp = composition(self.tmp)
        ctx = driver.Context(comp, driver.load_settings(comp), FakeCLI(self.clock), self.clock, self.clock.sleep,
                             driver.Recorder(os.path.join(self.tmp, "results")), "abc1234")
        with self.assertRaises(fence.Stopped):
            ctx.cli("api_reads", "steward_list", ["steward", "list"])
        self.assertEqual(ctx.runner.calls, [])

    def test_the_kill_switch_is_a_required_setting(self):
        comp = composition(self.tmp)
        del comp["load"]["kill_switch"]
        with self.assertRaises(cell.CompositionError):
            driver.load_settings(comp)
        comp["load"]["kill_switch"] = "relative/KILL"
        with self.assertRaises(cell.CompositionError):
            driver.load_settings(comp)

    def test_checked_before_each_http_call_and_the_run_is_still_ended(self):
        ctl = FakeController()
        kill = Path(self.tmp, "KILL")
        orig = ctl.handle

        def handle(method, path, headers, body):
            out = orig(method, path, headers, body)
            if path.endswith("/stewards"):
                kill.write_text("{}")
            return out
        ctl.handle = handle
        comp = grant_comp(self.tmp, ["api_read"])
        _, rows = self.cycle(comp, transport=self.with_server(ctl))
        self.assertEqual(ctl.paths(), ["/api/v1/automation/runs", f"/api/v1/automation/runs/{RUN}/stewards",
                                       f"/api/v1/automation/runs/{RUN}/end"])
        self.assertEqual(steps(rows), ["api_read/run_begin", "api_read/stewards", "api_read/run_end",
                                       "cell/kill_switch"])


# -- grant client ---------------------------------------------------------------------

class RawServer:
    def __init__(self, raw):
        self.seen = []
        outer = self

        def wrap(h, body):
            outer.seen.append({"path": h.path, "auth": h.headers.get("Authorization")})
            raw(h, body)
        self.srv = Loopback(raw=wrap)
        self.url = self.srv.url

    def close(self):
        self.srv.close()


class GrantClientTests(Base):
    def test_a_redirect_is_never_followed(self):
        sink = RawServer(lambda h, b: (h.send_response(200), h.send_header("Content-Length", "2"),
                                       h.end_headers(), h.wfile.write(b"{}")))
        self.addCleanup(sink.close)

        def redirect(h, b):
            h.send_response(302)
            h.send_header("Location", sink.url + h.path)
            h.send_header("Content-Length", "0")
            h.end_headers()
        hop = RawServer(redirect)
        self.addCleanup(hop.close)
        real = grant.urllib_transport(None)

        def transport(method, url, headers, body, timeout):
            return real(method, hop.url + url[len(PUBLIC):], headers, body, timeout)
        comp = grant_comp(self.tmp, ["api_read"])
        _, rows = self.cycle(comp, transport=transport)
        self.assertEqual(sink.seen, [])                 # nothing reached the Location
        self.assertEqual(len(hop.seen), 1)
        self.assertEqual(steps(rows), ["api_read/run_begin"])
        self.assertEqual((rows[0]["ok"], rows[0]["detail"]), (False, "HTTP_302"))

    def test_a_truncated_response_is_a_failed_step_not_a_crash(self):
        def truncated(h, b):
            h.send_response(201)
            h.send_header("Content-Length", "500")
            h.end_headers()
            h.wfile.write(b'{"data": {"run_')
            h.wfile.flush()
            h.close_connection = True
        srv = RawServer(truncated)
        self.addCleanup(srv.close)
        real = grant.urllib_transport(None)
        comp = grant_comp(self.tmp, ["api_read"])
        _, rows = self.cycle(comp, transport=lambda m, u, h, b, t: real(m, srv.url + u[len(PUBLIC):], h, b, t))
        self.assertEqual(steps(rows), ["api_read/run_begin"])
        self.assertEqual((rows[0]["ok"], rows[0]["detail"]), (False, "transport: IncompleteRead"))

    def test_http_client_exceptions_are_failed_calls(self):
        import http.client
        for exc in (http.client.IncompleteRead(b"{"), http.client.BadStatusLine("x"),
                    http.client.RemoteDisconnected("gone"), TimeoutError("slow")):
            def transport(*a, exc=exc):
                raise exc
            g = grant.GrantClient(PUBLIC, CRED, TENANT, fence.KillGuard(os.path.join(self.tmp, "KILL")),
                                  transport=transport)
            with self.subTest(exc=type(exc).__name__), self.assertRaises(grant.GrantError) as cm:
                g.call("GET", "/x")
            self.assertEqual(str(cm.exception), f"transport: {type(exc).__name__}")

    def test_https_only(self):
        guard = fence.KillGuard(os.path.join(self.tmp, "KILL"))
        for url in ("http://controller-api.example:8443", "http://127.0.0.1:1", "ftp://x", "https://"):
            with self.subTest(url=url), self.assertRaises(grant.GrantError):
                grant.GrantClient(url, CRED, TENANT, guard, transport=lambda *a: (200, b""))
        for url in ("http://controller-api.example:8443", "https:// spaced", "https://"):
            with self.subTest(setting=url), self.assertRaises(cell.CompositionError):
                driver.load_settings(grant_comp(self.tmp, ["api_read"],
                                                grant={"api_url": url,
                                                       "credential": {"systemd_credential": "load-grant"}}))

    def test_every_call_has_a_timeout_and_the_credential_only_in_the_header(self):
        seen = []

        def transport(method, url, headers, body, timeout):
            seen.append((url, headers, body, timeout))
            return 201, json.dumps({"data": {"run_id": RUN, "tenant_id": TENANT}}).encode()
        g = grant.GrantClient(PUBLIC, CRED, TENANT, fence.KillGuard(os.path.join(self.tmp, "KILL")),
                              transport=transport)
        g.begin()
        [(url, headers, body, timeout)] = seen
        self.assertEqual(timeout, grant.HTTP_TIMEOUT_S)
        self.assertEqual(headers["Authorization"], f"Bearer {CRED}")
        self.assertNotIn(CRED, url + body.decode())
        self.assertNotIn(CRED, repr(g))


# -- secret handling --------------------------------------------------------------------

class SecretTests(Base):
    """The grant credential comes from the OS credential store (credstore.py), never a
    file option. Stand-ins: a CREDENTIALS_DIRECTORY like the one systemd fills from an
    encrypted credential, and a fake CredReadW. The value is generated per run."""

    def test_systemd_source_is_read_into_the_client(self):
        ctl = FakeController()
        _, rows = self.cycle(grant_comp(self.tmp, ["api_read"]), transport=self.with_server(ctl))
        self.assertTrue(all(r["ok"] for r in rows), rows)
        self.assertTrue(ctl.requests and all(r["auth"] == f"Bearer {CRED}" for r in ctl.requests))

    def test_windows_source_is_read_through_credread(self):
        asked = []

        def fake_credread(target):
            asked.append(target)
            return CRED + "\r\n"
        self.use_windows_store(fake_credread)
        ctl = FakeController()
        comp = grant_comp(self.tmp, ["api_read"],
                          grant={"api_url": PUBLIC, "credential": {"windows_target": "cfgms-load-grant"}})
        _, rows = self.cycle(comp, transport=self.with_server(ctl))
        self.assertTrue(all(r["ok"] for r in rows), rows)
        self.assertEqual(set(asked), {"cfgms-load-grant"})
        self.assertTrue(all(r["auth"] == f"Bearer {CRED}" for r in ctl.requests))

    def test_windows_source_off_windows_is_a_clean_error(self):
        orig = credstore.PLATFORM
        credstore.PLATFORM = "linux"
        self.addCleanup(setattr, credstore, "PLATFORM", orig)
        with self.assertRaises(grant.CredentialError) as cm:
            grant.load_credential(("windows_target", "cfgms-load-grant"))
        self.assertIn("systemd_credential", str(cm.exception))
        # Raised "from None": a traceback of this error never prints the store's error.
        self.assertTrue(cm.exception.__suppress_context__)
        self.assertIsNone(cm.exception.__cause__)

    def test_the_file_option_is_refused_at_load_naming_both_sources(self):
        comp = grant_comp(self.tmp, ["api_read"],
                          grant={"api_url": PUBLIC, "credential_file": "/etc/cfgms-testcell/load-grant.cred"})
        with self.assertRaises(cell.CompositionError) as cm:
            driver.load_settings(comp)
        for word in ("credential_file", "windows_target", "systemd_credential"):
            self.assertIn(word, str(cm.exception))
        both = grant_comp(self.tmp, ["api_read"],
                          grant={"api_url": PUBLIC, "credential": {"systemd_credential": "load-grant"},
                                 "credential_file": "/x"})
        with self.assertRaises(cell.CompositionError):
            driver.load_settings(both)

    def test_bad_sources_are_refused_at_load(self):
        for cred in ({}, {"file": "/x"}, {"windows_target": "a", "systemd_credential": "b"},
                     {"windows_target": "has space"}, {"systemd_credential": "../escape"}, "load-grant", None):
            with self.subTest(cred=cred), self.assertRaises(cell.CompositionError):
                driver.load_settings(grant_comp(self.tmp, ["api_read"],
                                                grant={"api_url": PUBLIC, "credential": cred}))
        with self.assertRaises(cell.CompositionError) as cm:     # no source at all
            driver.load_settings(grant_comp(self.tmp, ["api_read"], grant={"api_url": PUBLIC}))
        self.assertIn("credential", str(cm.exception))

    def test_a_missing_or_wrong_value_is_a_recorded_error_without_the_secret(self):
        ctl = FakeController()
        os.chmod(self.creds, 0o700)
        os.remove(os.path.join(self.creds, "load-grant"))
        os.chmod(self.creds, 0o500)
        _, rows = self.cycle(grant_comp(self.tmp, ["api_read"]), transport=self.with_server(ctl))
        self.assertEqual((steps(rows), ctl.requests), (["api_read/error"], []))
        for f in os.listdir(os.path.join(self.tmp, "results")):
            os.remove(os.path.join(self.tmp, "results", f))
        wrong = "not-a-grant-" + secrets.token_urlsafe(16)
        self.put_grant(wrong + "\n")
        _, rows = self.cycle(grant_comp(self.tmp, ["api_read"]), transport=self.with_server(ctl))
        self.assertEqual((steps(rows), ctl.requests), (["api_read/error"], []))
        self.assertNotIn(wrong, json.dumps(rows))
        self.assertIn("does not hold a grant credential", rows[0]["detail"])

    def test_the_value_never_reaches_output(self):
        def boom_after_read(target):
            return CRED
        self.use_windows_store(boom_after_read)
        ctl = FakeController(script_status=403)     # the refusal echoes the credential
        comp = grant_comp(self.tmp, ["api_read", "script_run", "web_session"],
                          grant={"api_url": PUBLIC, "credential": {"windows_target": "cfgms-load-grant"}})
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            cli, rows = self.cycle(comp, transport=self.with_server(ctl))
        self.assertTrue(ctl.requests)
        self.assertNotIn(CRED, json.dumps(rows))
        self.assertNotIn(CRED, out.getvalue())
        self.assertNotIn(CRED, json.dumps(cli.calls))
        self.assertNotIn(CRED, json.dumps([k.get("env", {}) for k in cli.kwargs]))
        self.assertNotIn(CRED, json.dumps(driver.load_settings(comp)))
        # Error texts name the source, not the value.
        self.put_grant(b"\xff\xfe" + CRED.encode())
        with self.assertRaises(grant.CredentialError) as cm:
            grant.load_credential(("systemd_credential", "load-grant"))
        chain, e = [], cm.exception
        while e is not None and len(chain) < 10:   # every exception reachable from it
            chain.append(repr(e) + repr(getattr(e, "object", b"")))
            e = e.__cause__ or e.__context__
        self.assertNotIn(CRED, "".join(chain))
        self.assertNotIn(CRED.encode(), "".join(chain).encode())

    def test_redaction_of_result_rows(self):
        ctx = driver.Context({"controller_cli": ["cfg"]}, {}, None, None, None,
                             driver.Recorder(os.path.join(self.tmp, "results")), "abc1234")
        ctx.record("s", "x", False, 1, f"server said {CRED} and Authorization: Bearer abc.def")
        [row] = results(self.tmp)
        self.assertNotIn(CRED, row["detail"])
        self.assertNotIn("abc.def", row["detail"])
        self.assertIn("cfgag_<redacted>", row["detail"])

    def test_a_refusal_echoing_the_credential_is_redacted_and_argv_never_holds_it(self):
        ctl = FakeController(script_status=403)
        comp = grant_comp(self.tmp, ["script_run", "web_session"])
        cli, rows = self.cycle(comp, transport=self.with_server(ctl))
        self.assertNotIn(CRED, json.dumps(rows))
        self.assertNotIn(CRED, json.dumps(cli.calls))
        self.assertNotIn(CRED, json.dumps([k.get("env", {}) for k in cli.kwargs]))

    def test_cli_children_get_no_stdin_a_timeout_and_no_tls_skip(self):
        os.environ["CFGMS_TLS_INSECURE"] = "1"
        os.environ["CFGMS_TLS_INSECURE_CONFIRM"] = "1"
        try:
            cli, _ = self.cycle(composition(self.tmp))
        finally:
            del os.environ["CFGMS_TLS_INSECURE"], os.environ["CFGMS_TLS_INSECURE_CONFIRM"]
        self.assertTrue(cli.kwargs)
        for kw in cli.kwargs:
            self.assertIs(kw["stdin"], subprocess.DEVNULL)
            self.assertTrue(kw["timeout"])
            self.assertNotIn("CFGMS_TLS_INSECURE", kw["env"])
            self.assertNotIn("CFGMS_TLS_INSECURE_CONFIRM", kw["env"])

    def test_podman_children_get_no_stdin_and_a_timeout(self):
        seen = []

        def runner(args, **kw):
            seen.append(kw)
            return done(0, "[]")
        cell.Podman(runner=runner).observed("vsteward-")
        self.assertIs(seen[0]["stdin"], subprocess.DEVNULL)
        self.assertEqual(seen[0]["timeout"], cell.PODMAN_TIMEOUT_S)


# -- scenarios ------------------------------------------------------------------------

class ScenarioTests(Base):
    def test_api_read_reads_under_one_run_on_the_load_tenant(self):
        ctl = FakeController()
        comp = grant_comp(self.tmp, ["api_read"])
        cli, rows = self.cycle(comp, transport=self.with_server(ctl), cycle_no=1)
        self.assertEqual(steps(rows), ["api_read/run_begin", "api_read/stewards", "api_read/steward",
                                       "api_read/steward_dna", "api_read/run_end"])
        self.assertTrue(all(r["ok"] for r in rows), rows)
        base = f"/api/v1/automation/runs/{RUN}"
        self.assertEqual(ctl.paths(), ["/api/v1/automation/runs", base + "/stewards",
                                       f"{base}/stewards/{SID2}", f"{base}/stewards/{SID2}/dna", base + "/end"])
        self.assertEqual(ctl.requests[0]["body"]["tenant_id"], TENANT)
        self.assertTrue(all(r["auth"] == f"Bearer {CRED}" for r in ctl.requests))

    def test_a_run_bound_to_another_tenant_is_never_used(self):
        ctl = FakeController(run_tenant="other")
        _, rows = self.cycle(grant_comp(self.tmp, ["api_read", "script_run"]), transport=self.with_server(ctl))
        self.assertEqual(ctl.paths(), ["/api/v1/automation/runs", "/api/v1/automation/runs"])
        self.assertEqual([(r["step"], r["ok"], r["detail"]) for r in rows],
                         [("run_begin", False, "tenant-mismatch")] * 2)

    def test_a_steward_list_naming_another_tenant_is_a_failure(self):
        ctl = FakeController()
        orig = ctl.handle

        def handle(method, path, headers, body):
            if path.endswith("/stewards"):
                return 200, {"data": [{"id": SID1, "tenant_id": "other"}]}
            return orig(method, path, headers, body)
        ctl.handle = handle
        _, rows = self.cycle(grant_comp(self.tmp, ["api_read"], api_read={"operations": ["stewards"]}),
                             transport=self.with_server(ctl))
        self.assertEqual([(r["step"], r["ok"], r["detail"]) for r in rows][1], ("stewards", False, "tenant-mismatch"))

    def test_script_run_runs_on_one_fenced_steward_and_waits_for_the_result(self):
        ctl = FakeController(result_statuses=("pending", "running", "completed"))
        comp = grant_comp(self.tmp, ["script_run"], script_run={"script_id": "load-probe", "version": "1.2.3",
                                                                 "params": {"marker": "x"}})
        _, rows = self.cycle(comp, transport=self.with_server(ctl))
        self.assertEqual(steps(rows), ["script_run/run_begin", "script_run/submit", "script_run/complete",
                                       "script_run/run_end"])
        self.assertTrue(all(r["ok"] for r in rows), rows)
        self.assertGreaterEqual(rows[2]["ms"], 15000)     # three 5 s polls
        submit = [r for r in ctl.requests if r["path"].endswith("/scripts")][0]["body"]
        self.assertEqual(submit, {"target": f"id:{SID1}", "script_id": "load-probe", "version": "1.2.3",
                                  "params": {"marker": "x"}})

    def test_script_run_refusal_and_timeout(self):
        ctl = FakeController(script_status=403)
        _, rows = self.cycle(grant_comp(self.tmp, ["script_run"]), transport=self.with_server(ctl))
        self.assertEqual([(r["step"], r["ok"], r["detail"]) for r in rows][1], ("submit", False, "SCRIPT_NOT_APPROVED"))
        self.assertEqual(steps(rows)[-1], "script_run/run_end")
        os.remove(os.path.join(self.tmp, "results", os.listdir(os.path.join(self.tmp, "results"))[0]))
        ctl = FakeController(result_statuses=("running",))
        comp = grant_comp(self.tmp, ["script_run"], script_run={"script_id": "p", "version": "1.0.0",
                                                                 "timeout_seconds": 30})
        _, rows = self.cycle(comp, transport=self.with_server(ctl))
        complete = [r for r in rows if r["step"] == "complete"][0]
        self.assertFalse(complete["ok"])
        self.assertIn("not finished after 30s (last status running)", complete["detail"])

    def test_script_run_without_targets_sends_nothing(self):
        ctl = FakeController()
        _, rows = self.cycle(grant_comp(self.tmp, ["script_run"]), rows=[], transport=self.with_server(ctl))
        self.assertEqual(ctl.requests, [])
        self.assertEqual(steps(rows), ["cell/no_targets"])

    def test_script_run_is_not_a_default_scenario(self):
        self.assertNotIn("script_run", driver.DEFAULTS["scenarios"])
        comp = composition(self.tmp)
        del comp["load"]["scenarios"]
        self.assertNotIn("script_run", driver.load_settings(comp)["scenarios"])
        readme = (Path(__file__).resolve().parents[1] / "load" / "README.md").read_text()
        self.assertIn("cfg-is/cfgms#6537", readme)

    def test_web_session_logs_in_with_the_second_authenticator(self):
        cli, rows = self.cycle(grant_comp(self.tmp, ["web_session"]))
        self.assertEqual(cli.calls[-1], ["cfg", "--authenticator", "load-operator", "steward", "status",
                                         f"id:{SID1},{SID2}", "--json"])
        self.assertEqual([(r["scenario"], r["step"], r["ok"]) for r in rows], [("web_session", "session", True)])
        self.assertEqual(driver.scenarios.web_session_cli(["cfg", "--authenticator=a", "--api-url", "u"], "b"),
                         ["cfg", "--authenticator=b", "--api-url", "u"])

    def test_settings_are_validated_strictly(self):
        bad = [
            {"scenarios": ["api_read"], "grant": None},
            {"grant": {"api_url": PUBLIC, "credential": {"systemd_credential": "g"}, "token": "inline"}},
            {"grant": {"api_url": PUBLIC, "credential": {"systemd_credential": "g"}, "ca_file": "relative"}},
            {"script_run": {"script_id": "p", "version": "latest"}},
            {"script_run": {"script_id": "p", "version": "v1.0.0"}},
            {"script_run": {"script_id": "../p", "version": "1.0.0"}},
            {"script_run": {"script_id": "p", "version": "1.0.0", "params": {"a": 1}}},
            {"script_run": {"script_id": "p", "version": "1.0.0", "timeout_seconds": 7200}},
            {"script_run": {"script_id": "p", "version": "1.0.0", "extra": True}},
            {"api_read": {"operations": ["stewards", "stewards"]}},
            {"api_read": {"operations": ["live_query"]}},
            {"web_session": {"authenticator": "bad name"}},
            {"scenarios": ["api_reads", "api_reads"]},
            {"scenarios": ["live_query"]},
        ]
        for over in bad:
            with self.subTest(over=over), self.assertRaises(cell.CompositionError):
                driver.load_settings(grant_comp(self.tmp, ["api_read"], **over))
        comp = grant_comp(self.tmp, ["web_session"])
        comp["controller_cli"] = ["cfg"]
        with self.assertRaises(cell.CompositionError):
            driver.load_settings(comp)

    def test_script_run_timeout_range_ends_where_the_cycle_budget_does(self):
        # The per-field maximum is the most the budget passes with script_run alone,
        # so a value in the documented range is never refused by the budget alone.
        self.assertEqual(driver.scenarios.SCRIPT_RUN_TIMEOUT_MAX,
                         driver.UNIT_TIMEOUT_SECONDS - driver.CYCLE_MARGIN_SECONDS - 1)
        sr = {"script_id": "p", "version": "1.0.0"}
        top = driver.load_settings(grant_comp(self.tmp, ["script_run"],
                                              script_run={**sr, "timeout_seconds": 899}))
        self.assertEqual(top["script_run"]["timeout_seconds"], 899)
        with self.assertRaises(cell.CompositionError) as cm:
            driver.load_settings(grant_comp(self.tmp, ["script_run"], script_run={**sr, "timeout_seconds": 900}))
        self.assertIn("load.script_run.timeout_seconds must be an integer from 30 to 899", str(cm.exception))

    def test_steps_recorded_only_on_failure_are_exempt_from_the_missing_step_rule(self):
        for step in ("cell/targets", "cell/kill_switch", "cell/no_targets"):
            self.assertIn(step, driver.FAILURE_ONLY_STEPS)
        rows = [{"revision": "a", "scenario": "api_reads", "step": "steward_list", "ok": True, "ms": 500,
                 "ts": "2026-11-28T00:00:00Z"}] * 10 + \
               [{"revision": "a", "scenario": "cell", "step": "kill_switch", "ok": False, "ms": 0,
                 "ts": "2026-11-28T00:00:00Z"}] * 6 + \
               [{"revision": "b", "scenario": "api_reads", "step": "steward_list", "ok": True, "ms": 500,
                 "ts": "2026-11-29T00:00:00Z"}] * 10
        s, last = driver.summarize(rows)
        verdict, _, _, regs, _ = driver.compare(s, last, {"min_samples": 5, "max_p95_ratio": 1.5,
                                                          "max_error_rate_increase": 0.05})
        self.assertEqual((verdict, regs), (driver.OK, []))


# -- workflow_run ---------------------------------------------------------------------

EXEC = "exec_1700000000000000000_7"


class WorkflowController(FakeController):
    """FakeController plus the grant workflow routes. statuses is the sequence of
    execution statuses the reads answer; echo=False answers a completed execution
    without this start's nonce (an earlier execution)."""

    def __init__(self, statuses=("running", "completed"), start_status=202, echo=True, **kw):
        super().__init__(**kw)
        self.statuses, self.start_status, self.echo = list(statuses), start_status, echo
        self.nonce, self.start_tenant, self.start_version = None, TENANT, None

    def handle(self, method, path, headers, body):
        base = f"/api/v1/automation/runs/{RUN}"
        if method == "POST" and path.startswith(base + "/workflows/"):
            self.requests.append({"method": method, "path": path, "auth": headers.get("Authorization"),
                                  "body": body})
            if self.start_status != 202:
                return self.start_status, {"error": {"code": "CONTENT_NOT_APPROVED", "message": f"no {CRED}"}}
            self.nonce = (body.get("inputs") or {}).get("load_nonce")
            return 202, {"data": {"execution_id": EXEC, "tenant_id": self.start_tenant, "owner_tenant": "msp",
                                  "workflow_name": path.rsplit("/", 1)[1],
                                  "version": self.start_version or body["version"],
                                  "approval_hash": "h", "status": "running"}}
        if method == "GET" and path == f"{base}/executions/{EXEC}":
            self.requests.append({"method": method, "path": path, "auth": headers.get("Authorization"),
                                  "body": body})
            st = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            nonce = self.nonce if self.echo else "c0-0000000000000000"
            return 200, {"data": {"id": EXEC, "workflow_name": "load-probe-workflow", "status": st,
                                  "variables": {"load_nonce": nonce, "planted": "\x1b[31m" + CRED}}}
        return super().handle(method, path, headers, body)


class WorkflowRunTests(Base):
    """These run on Windows too: the grant credential comes from a stand-in Windows
    credential store."""

    def setUp(self):
        super().setUp()
        self.use_windows_store(lambda target: CRED)

    def comp(self, **wr):
        over = {"grant": {"api_url": PUBLIC, "credential": {"windows_target": "cfgms-load-grant"}}}
        if wr:
            over["workflow_run"] = {"workflow": "load-probe-workflow", "version": "1.0.0", **wr}
        return grant_comp(self.tmp, ["workflow_run"], **over)

    def run_wf(self, ctl, comp=None, rows=ROWS, cycle_no=0):
        return self.cycle(comp or self.comp(), rows=rows, transport=self.with_server(ctl), cycle_no=cycle_no)[1]

    def clear_results(self):
        os.remove(os.path.join(self.tmp, "results", os.listdir(os.path.join(self.tmp, "results"))[0]))

    def test_starts_the_pinned_version_with_a_fresh_nonce_and_waits_for_completion(self):
        ctl = WorkflowController(statuses=("pending", "running", "completed"))
        rows = self.run_wf(ctl)
        self.assertEqual(steps(rows), ["workflow_run/run_begin", "workflow_run/start", "workflow_run/completed",
                                       "workflow_run/run_end"])
        self.assertTrue(all(r["ok"] for r in rows), rows)
        self.assertEqual(rows[1]["detail"], f"execution {EXEC}")
        self.assertGreaterEqual(rows[2]["ms"], 15000)     # three 5 s reads
        start = [r for r in ctl.requests if "/workflows/" in r["path"]][0]
        self.assertEqual(start["path"], f"/api/v1/automation/runs/{RUN}/workflows/load-probe-workflow")
        self.assertEqual(set(start["body"]), {"version", "inputs"})
        self.assertEqual(start["body"]["version"], "1.0.0")
        self.assertRegex(start["body"]["inputs"]["load_nonce"], r"^c0-[0-9a-f]{16}$")
        self.assertTrue(all(r["auth"] == f"Bearer {CRED}" for r in ctl.requests))

    def test_each_cycle_sends_a_different_nonce(self):
        seen = []
        for n in range(3):
            ctl = WorkflowController()
            self.run_wf(ctl, cycle_no=n)
            seen.append(ctl.nonce)
            self.clear_results()
        self.assertEqual(len(set(seen)), 3)

    def test_a_completed_execution_without_this_nonce_is_a_failure(self):
        rows = self.run_wf(WorkflowController(echo=False))
        done_row = [r for r in rows if r["step"] == "completed"][0]
        self.assertFalse(done_row["ok"])
        self.assertTrue(done_row["detail"].startswith("nonce-mismatch"))
        self.assertNotIn("c0-0000000000000000", done_row["detail"])

    def test_a_failed_execution_names_only_its_status(self):
        rows = self.run_wf(WorkflowController(statuses=("running", "failed")))
        done_row = [r for r in rows if r["step"] == "completed"][0]
        self.assertEqual((done_row["ok"], done_row["detail"]), (False, "execution failed"))
        self.assertEqual(steps(rows)[-1], "workflow_run/run_end")

    def test_an_unfinished_execution_times_out(self):
        rows = self.run_wf(WorkflowController(statuses=("running",)), comp=self.comp(timeout_seconds=30))
        done_row = [r for r in rows if r["step"] == "completed"][0]
        self.assertFalse(done_row["ok"])
        self.assertIn("not finished after 30s (last status running)", done_row["detail"])

    def test_an_unknown_status_is_never_quoted(self):
        rows = self.run_wf(WorkflowController(statuses=("\x1b]0;" + CRED,)), comp=self.comp(timeout_seconds=30))
        done_row = [r for r in rows if r["step"] == "completed"][0]
        self.assertFalse(done_row["ok"])
        self.assertIn("last status unknown", done_row["detail"])
        self.assertIn("unknown-status", done_row["detail"])
        self.assertNotIn(CRED, json.dumps(rows))

    def test_a_read_of_another_execution_is_not_its_result(self):
        ctl = WorkflowController()
        orig = ctl.handle

        def handle(method, path, headers, body):
            status, doc = orig(method, path, headers, body)
            if method == "GET" and "/executions/" in path:
                doc["data"]["id"] = "exec_other"
            return status, doc
        ctl.handle = handle
        rows = self.run_wf(ctl, comp=self.comp(timeout_seconds=30))
        done_row = [r for r in rows if r["step"] == "completed"][0]
        self.assertFalse(done_row["ok"])
        self.assertIn("malformed-response", done_row["detail"])

    def test_a_refused_start_records_the_error_code_and_ends_the_run(self):
        ctl = WorkflowController(start_status=403)
        rows = self.run_wf(ctl)
        self.assertEqual([(r["step"], r["ok"], r["detail"]) for r in rows][1],
                         ("start", False, "CONTENT_NOT_APPROVED"))
        self.assertEqual(steps(rows), ["workflow_run/run_begin", "workflow_run/start", "workflow_run/run_end"])
        self.assertFalse(any("/executions/" in p for p in ctl.paths()))

    def test_a_start_in_another_tenant_or_version_is_a_failure(self):
        for attr, value, why in (("start_tenant", "other", "tenant-mismatch"),
                                 ("start_version", "2.0.0", "unexpected-execution")):
            with self.subTest(attr=attr):
                ctl = WorkflowController()
                setattr(ctl, attr, value)
                rows = self.run_wf(ctl)
                start = [r for r in rows if r["step"] == "start"][0]
                self.assertFalse(start["ok"])
                self.assertTrue(start["detail"].startswith(why))
                self.assertFalse(any("/executions/" in p for p in ctl.paths()))
                self.clear_results()

    # -- follow-ups from the review of PR 121 --------------------------------------

    @staticmethod
    def deliver_sigterm():
        """Run the SIGTERM handler installed right now, as the signal would."""
        handler = signal.getsignal(signal.SIGTERM)
        if not callable(handler):
            raise AssertionError(f"SIGTERM handler is {handler!r}, not a Python handler")
        handler(signal.SIGTERM, None)

    def test_sigterm_during_the_poll_still_ends_the_run(self):
        ctl = WorkflowController(statuses=("running",))
        sleeps = {"n": 0}
        real_sleep = self.clock.sleep

        def sleep(s):
            sleeps["n"] += 1
            real_sleep(s)
            if sleeps["n"] == 2:
                self.deliver_sigterm()   # the unit's stop, between two reads
        self.clock.sleep = sleep
        with self.assertRaises(driver.Terminated):
            self.run_wf(ctl, comp=self.comp(timeout_seconds=60))
        rows = results(self.tmp)
        self.assertEqual(steps(rows), ["workflow_run/run_begin", "workflow_run/start", "workflow_run/run_end"])
        self.assertTrue(rows[-1]["ok"])
        self.assertIn(f"/api/v1/automation/runs/{RUN}/end", ctl.paths("POST"))

    def test_sigterm_during_the_run_end_does_not_abort_it(self):
        ctl = WorkflowController()
        transport = self.with_server(ctl)

        def wrapped(method, url, headers, body, timeout):
            if url.endswith("/end"):
                self.deliver_sigterm()   # noted: the end call still goes out
            return transport(method, url, headers, body, timeout)
        with self.assertRaises(driver.Terminated):
            self.cycle(self.comp(), transport=wrapped)
        rows = results(self.tmp)
        self.assertEqual(steps(rows)[-1], "workflow_run/run_end")
        self.assertTrue(rows[-1]["ok"])
        self.assertIn(f"/api/v1/automation/runs/{RUN}/end", ctl.paths("POST"))

    # -- follow-ups from the review of PR 122 --------------------------------------

    def begin_hook(self, on_clock):
        """A transport that notes the run begin, and a clock that calls on_clock() the
        first time it is read after the begin request went out (the run_begin timing)."""
        ctl = WorkflowController()
        transport = self.with_server(ctl)
        seen = {"begin": False, "fired": False}

        def wrapped(method, url, headers, body, timeout):
            out = transport(method, url, headers, body, timeout)
            if method == "POST" and url.endswith("/api/v1/automation/runs"):
                seen["begin"] = True
            return out

        class HookClock(type(self.clock)):
            def __call__(clk):
                if seen["begin"] and not seen["fired"]:
                    seen["fired"] = True
                    on_clock()
                return super().__call__()
        self.clock = HookClock()
        return ctl, wrapped, seen

    def test_sigterm_while_run_begin_is_recorded_still_ends_the_run(self):
        ctl, transport, seen = self.begin_hook(self.deliver_sigterm)
        with self.assertRaises(driver.Terminated):
            self.cycle(self.comp(), transport=transport)
        self.assertTrue(seen["fired"])
        self.assertIn(f"/api/v1/automation/runs/{RUN}/end", ctl.paths("POST"))
        rows = results(self.tmp)
        self.assertEqual(steps(rows), ["workflow_run/run_end"])
        self.assertTrue(rows[-1]["ok"])

    def test_an_error_while_run_begin_is_recorded_still_ends_the_run(self):
        def fail():
            raise OSError("results disk full")
        ctl, transport, seen = self.begin_hook(fail)
        self.cycle(self.comp(), transport=transport)   # the driver records it as workflow_run/error
        self.assertTrue(seen["fired"])
        self.assertIn(f"/api/v1/automation/runs/{RUN}/end", ctl.paths("POST"))
        self.assertIn("workflow_run/run_end", steps(results(self.tmp)))

    def test_a_refused_begin_ends_no_run(self):
        ctl = WorkflowController()
        orig = ctl.handle

        def handle(method, path, headers, body):
            if method == "POST" and path == "/api/v1/automation/runs":
                return 403, {"error": {"code": "FORBIDDEN"}}
            return orig(method, path, headers, body)
        ctl.handle = handle
        rows = self.run_wf(ctl)
        self.assertEqual([(r["step"], r["ok"]) for r in rows], [("run_begin", False)])
        self.assertFalse(any(p.endswith("/end") for p in ctl.paths("POST")))

    def test_sigterm_inside_begin_ends_no_run(self):
        # No run ID came back, so there is nothing to end and no run_end row.
        ctl = WorkflowController()
        transport = self.with_server(ctl)

        def wrapped(method, url, headers, body, timeout):
            if method == "POST" and url.endswith("/api/v1/automation/runs"):
                self.deliver_sigterm()
            return transport(method, url, headers, body, timeout)
        with self.assertRaises(driver.Terminated):
            self.cycle(self.comp(), transport=wrapped)
        self.assertFalse(any(p.endswith("/end") for p in ctl.paths("POST")))
        self.assertEqual(steps(results(self.tmp)), [])

    def test_an_interrupt_during_the_poll_is_the_exception_that_leaves(self):
        # KeyboardInterrupt is already ending the cycle: a SIGTERM during the run end
        # must not replace it, and the run still ends.
        ctl = WorkflowController(statuses=("running",))
        transport = self.with_server(ctl)

        def wrapped(method, url, headers, body, timeout):
            if url.endswith("/end"):
                self.deliver_sigterm()
            return transport(method, url, headers, body, timeout)

        def sleep(s):
            raise KeyboardInterrupt
        self.clock.sleep = sleep
        with self.assertRaises(KeyboardInterrupt):
            self.cycle(self.comp(timeout_seconds=60), transport=wrapped)
        self.assertEqual(steps(results(self.tmp))[-1], "workflow_run/run_end")

    def test_the_cycle_budget_counts_the_workflow_timeout(self):
        # config_push 300 + 120, workflow_run 600, margin 300: 1320 s >= the unit's 1200 s.
        over = {"grant": {"api_url": PUBLIC, "credential": {"windows_target": "cfgms-load-grant"}},
                "workflow_run": {"workflow": "load-probe-workflow", "version": "1.0.0", "timeout_seconds": 600}}
        with self.assertRaises(cell.CompositionError) as cm:
            driver.load_settings(grant_comp(self.tmp, ["config_push", "workflow_run"], **over))
        self.assertIn("load.workflow_run.timeout_seconds 600 s", str(cm.exception))
        over["workflow_run"]["timeout_seconds"] = 470     # 300 + 120 + 470 + 300 = 1190
        driver.load_settings(grant_comp(self.tmp, ["config_push", "workflow_run"], **over))

    def test_the_cycle_budget_counts_the_script_timeout(self):
        over = {"grant": {"api_url": PUBLIC, "credential": {"windows_target": "cfgms-load-grant"}},
                "script_run": {"script_id": "load-probe", "version": "1.0.0", "timeout_seconds": 899}}
        driver.load_settings(grant_comp(self.tmp, ["script_run"], **over))   # 899 + 300 = 1199
        # With config_push (300 + 120) also enabled, the same 899 s is over the budget.
        with self.assertRaises(cell.CompositionError) as cm:
            driver.load_settings(grant_comp(self.tmp, ["config_push", "script_run"], **over))
        self.assertIn("load.script_run.timeout_seconds 899 s", str(cm.exception))
        self.assertIn("TimeoutStartSec", str(cm.exception))

    def start_answer(self, **data):
        """A controller whose start answer has these data fields replaced."""
        ctl = WorkflowController()
        orig = ctl.handle

        def handle(method, path, headers, body):
            status, doc = orig(method, path, headers, body)
            if method == "POST" and "/workflows/" in path:
                doc["data"].update(data)
            return status, doc
        ctl.handle = handle
        return ctl

    def start_row(self, ctl):
        rows = self.run_wf(ctl)
        self.assertFalse(any("/executions/" in p for p in ctl.paths()), "no read after a refused start")
        return [r for r in rows if r["step"] == "start"][0]

    def test_a_start_answer_with_a_bad_execution_id_is_malformed(self):
        for bad in ("../x", "a/b", "", "x" * 129, 7, True, None):
            with self.subTest(bad=bad):
                row = self.start_row(self.start_answer(execution_id=bad))
                self.assertEqual((row["ok"], row["detail"]), (False, "malformed-response"))
                self.clear_results()

    def test_a_start_answer_for_another_workflow_is_a_failure(self):
        row = self.start_row(self.start_answer(workflow_name="other-workflow"))
        self.assertFalse(row["ok"])
        self.assertTrue(row["detail"].startswith("unexpected-execution"))

    def test_a_start_answered_with_another_success_status_is_a_failure(self):
        ctl = WorkflowController()
        orig = ctl.handle

        def handle(method, path, headers, body):
            status, doc = orig(method, path, headers, body)
            return (200 if status == 202 else status), doc
        ctl.handle = handle
        row = self.start_row(ctl)
        self.assertEqual((row["ok"], row["detail"]), (False, "HTTP_200"))

    def test_reads_stop_at_the_first_terminal_status(self):
        ctl = WorkflowController(statuses=("running", "completed", "completed", "completed"))
        self.run_wf(ctl)
        self.assertEqual(len([p for p in ctl.paths("GET") if "/executions/" in p]), 2)

    def test_an_earlier_read_error_is_not_reported_after_a_valid_read(self):
        ctl = WorkflowController(statuses=("running",))
        orig, n = ctl.handle, {"reads": 0}

        def handle(method, path, headers, body):
            if method == "GET" and "/executions/" in path:
                n["reads"] += 1
                if n["reads"] == 1:
                    return 503, {"error": {"code": "UNAVAILABLE", "message": "x"}}
            return orig(method, path, headers, body)
        ctl.handle = handle
        rows = self.run_wf(ctl, comp=self.comp(timeout_seconds=30))
        done_row = [r for r in rows if r["step"] == "completed"][0]
        self.assertIn("last status running", done_row["detail"])
        self.assertNotIn("UNAVAILABLE", done_row["detail"])

    def test_each_read_ends_by_the_deadline(self):
        ctl = WorkflowController(statuses=("running",))
        transport, timeouts = self.with_server(ctl), []

        def wrapped(method, url, headers, body, timeout):
            if "/executions/" in url:
                timeouts.append(timeout)
            return transport(method, url, headers, body, timeout)
        self.cycle(self.comp(timeout_seconds=30), transport=wrapped)
        self.assertTrue(timeouts)
        # The last read starts 25 s into a 30 s budget: its HTTP timeout is what is left.
        self.assertLess(min(timeouts), grant.HTTP_TIMEOUT_S)
        self.assertTrue(all(1 <= t <= grant.HTTP_TIMEOUT_S for t in timeouts), timeouts)

    def test_a_script_run_answer_with_a_non_string_run_id_is_malformed(self):
        ctl = FakeController()
        orig = ctl.handle

        def handle(method, path, headers, body):
            status, doc = orig(method, path, headers, body)
            if method == "POST" and path.endswith("/scripts"):
                doc["data"]["run_id"] = 12345
            return status, doc
        ctl.handle = handle
        over = {"grant": {"api_url": PUBLIC, "credential": {"windows_target": "cfgms-load-grant"}}}
        rows = self.cycle(grant_comp(self.tmp, ["script_run"], **over), transport=self.with_server(ctl))[1]
        submit = [r for r in rows if r["step"] == "submit"][0]
        self.assertEqual((submit["ok"], submit["detail"]), (False, "malformed-response"))
        self.assertFalse(any("/results/" in p for p in ctl.paths()))

    def test_versions_with_leading_zeros_are_refused(self):
        grant_sec = {"api_url": PUBLIC, "credential": {"windows_target": "cfgms-load-grant"}}
        for bad in ("01.0.0", "1.00.0", "1.0.01"):
            with self.subTest(bad=bad), self.assertRaises(cell.CompositionError):
                driver.load_settings(composition(self.tmp, scenarios=["workflow_run"], grant=grant_sec,
                                                 workflow_run={"workflow": "w", "version": bad}))
        for good in ("0.0.0", "1.0.0", "10.20.30"):
            driver.load_settings(composition(self.tmp, scenarios=["workflow_run"], grant=grant_sec,
                                             workflow_run={"workflow": "w", "version": good}))

    def test_a_workflow_name_with_dot_dot_is_refused(self):
        grant_sec = {"api_url": PUBLIC, "credential": {"windows_target": "cfgms-load-grant"}}
        for bad in ("..", "a..b"):
            with self.subTest(bad=bad), self.assertRaises(cell.CompositionError):
                driver.load_settings(composition(self.tmp, scenarios=["workflow_run"], grant=grant_sec,
                                                 workflow_run={"workflow": bad, "version": "1.0.0"}))
        driver.load_settings(composition(self.tmp, scenarios=["workflow_run"], grant=grant_sec,
                                         workflow_run={"workflow": "a.b", "version": "1.0.0"}))

    def test_without_targets_nothing_is_sent(self):
        ctl = WorkflowController()
        rows = self.run_wf(ctl, rows=[])
        self.assertEqual(ctl.requests, [])
        self.assertEqual(steps(rows), ["cell/no_targets"])
        # The scenario itself does nothing on an empty target list, not only the fence.
        comp = self.comp()
        recorder = driver.Recorder(os.path.join(self.tmp, "direct"))
        ctx = driver.Context(comp, driver.load_settings(comp), FakeCLI(self.clock), self.clock, self.clock.sleep,
                             recorder, "abc1234", kill=fence.KillGuard(os.path.join(self.tmp, "KILL")),
                             transport=self.with_server(ctl))
        driver.RUNNERS["workflow_run"](ctx, [], 0)
        self.assertEqual(ctl.requests, [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "direct")) and
                         os.listdir(os.path.join(self.tmp, "direct")))

    def test_failures_are_findings_and_it_is_not_a_default(self):
        self.assertIn(("workflow_run", "start"), driver.FINDING_STEPS)
        self.assertIn(("workflow_run", "completed"), driver.FINDING_STEPS)
        self.assertNotIn("workflow_run", driver.DEFAULTS["scenarios"])
        readme = (Path(__file__).resolve().parents[1] / "load" / "README.md").read_text(encoding="utf-8")
        self.assertIn("load_nonce", readme)

    def test_settings_are_validated(self):
        grant_sec = {"api_url": PUBLIC, "credential": {"windows_target": "cfgms-load-grant"}}
        for bad in ({"workflow": "w", "version": "latest"},
                    {"workflow": "w", "version": "v1.0.0"},
                    {"workflow": "w", "version": "1.0"},
                    {"workflow": "../w", "version": "1.0.0"},
                    {"workflow": "a/b", "version": "1.0.0"},
                    {"workflow": "w", "version": "1.0.0", "timeout_seconds": 29},
                    {"workflow": "w", "version": "1.0.0", "timeout_seconds": 601},
                    {"workflow": "w", "version": "1.0.0", "timeout_seconds": True},
                    {"workflow": "w", "version": "1.0.0", "extra": 1},
                    {"workflow": "w"},
                    "not-an-object"):
            with self.subTest(bad=bad):
                comp = composition(self.tmp, scenarios=["workflow_run"], grant=grant_sec, workflow_run=bad)
                with self.assertRaises(cell.CompositionError):
                    driver.load_settings(comp)
        missing = composition(self.tmp, scenarios=["workflow_run"], grant=grant_sec)
        with self.assertRaises(cell.CompositionError):     # the section is required when enabled
            driver.load_settings(missing)
        no_grant = composition(self.tmp, scenarios=["workflow_run"],
                               workflow_run={"workflow": "load-probe-workflow", "version": "1.0.0"})
        with self.assertRaises(cell.CompositionError):     # grant is required
            driver.load_settings(no_grant)
        ok = driver.load_settings(self.comp(timeout_seconds=600))
        self.assertEqual(ok["workflow_run"], {"workflow": "load-probe-workflow", "version": "1.0.0",
                                              "timeout_seconds": 600})


# -- review findings on PR 60 ---------------------------------------------------------

class RedirectingController:
    """FakeController behind a raw loopback server that answers one route, chosen per
    case, with a redirect instead."""

    def __init__(self):
        self.ctl, self.rule = FakeController(), None
        self.srv = Loopback(raw=self.raw)

    def raw(self, h, body):
        rule = self.rule
        if rule and h.command == rule[0] and h.path.endswith(rule[1]):
            h.send_response(rule[2])
            h.send_header("Location", rule[3] + h.path)
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        status, doc = self.ctl.handle(h.command, h.path, dict(h.headers), body)
        data = json.dumps(doc).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)


class ReviewFindingTests(Base):
    def test_every_redirect_code_on_every_call_path_is_refused(self):
        sink = RawServer(lambda h, b: (h.send_response(200), h.send_header("Content-Length", "2"),
                                       h.end_headers(), h.wfile.write(b"{}")))
        self.addCleanup(sink.close)
        port = sink.url.rsplit(":", 1)[1]
        rc = RedirectingController()
        self.addCleanup(rc.srv.close)
        transport = rc.srv.transport()
        locations = {"cross-host https": f"https://localhost:{port}",
                     "http downgrade": f"http://127.0.0.1:{port}"}
        paths = [  # (method, path suffix, scenario, step that records it)
            ("POST", "/api/v1/automation/runs", "api_read", "run_begin"),
            ("GET", f"/runs/{RUN}/stewards", "api_read", "stewards"),
            ("POST", f"/runs/{RUN}/end", "api_read", "run_end"),
            ("POST", f"/runs/{RUN}/scripts", "script_run", "submit"),
            ("GET", f"/results/{RESULT}", "script_run", "complete"),
        ]
        for code in (301, 302, 303, 307, 308):
            for where, loc in locations.items():
                for method, suffix, scenario, step in paths:
                    with self.subTest(code=code, location=where, path=suffix):
                        rc.ctl, rc.rule = FakeController(), (method, suffix, code, loc)
                        comp = grant_comp(self.tmp, [scenario], api_read={"operations": ["stewards"]},
                                          script_run={"script_id": "p", "version": "1.0.0", "timeout_seconds": 30})
                        _, rows = self.cycle(comp, transport=transport)
                        [row] = [r for r in rows if (r["scenario"], r["step"]) == (scenario, step)]
                        self.assertFalse(row["ok"])
                        self.assertIn(f"HTTP_{code}", row["detail"])
                        self.assertEqual(sink.seen, [])
                        for f in os.listdir(os.path.join(self.tmp, "results")):
                            os.remove(os.path.join(self.tmp, "results", f))

    def test_the_default_transport_verifies_the_controller(self):
        g = grant.GrantClient(PUBLIC, CRED, TENANT, fence.KillGuard(os.path.join(self.tmp, "KILL")))
        ctx = g.transport.ssl_context
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        with self.assertRaises(grant.GrantError):
            grant.GrantClient(PUBLIC, CRED, TENANT, fence.KillGuard(os.path.join(self.tmp, "KILL")),
                              ca_file=os.path.join(self.tmp, "missing-ca.crt"))

    def test_the_cell_helper_runner_checks_the_kill_switch(self):
        Path(self.tmp, "KILL").write_text("{}")
        comp = composition(self.tmp)
        cli = FakeCLI(self.clock)
        ctx = driver.Context(comp, driver.load_settings(comp), cli, self.clock, self.clock.sleep,
                             driver.Recorder(os.path.join(self.tmp, "results")), "abc1234",
                             kill=fence.KillGuard(os.path.join(self.tmp, "KILL")))
        with self.assertRaises(fence.Stopped):
            ctx.guarded_runner("cell/targets")(["cfg", "steward", "status", "id:x", "--json"])
        with self.assertRaises(fence.Stopped):
            driver.fenced_targets(ctx, ROWS)
        self.assertEqual(cli.calls, [])

    def test_a_script_run_on_more_than_one_device_is_a_failed_submit(self):
        ctl = FakeController(device_count=2)
        _, rows = self.cycle(grant_comp(self.tmp, ["script_run"]), transport=self.with_server(ctl))
        submit = [r for r in rows if r["step"] == "submit"][0]
        self.assertFalse(submit["ok"])
        self.assertIn("unexpected-run", submit["detail"])
        self.assertFalse(any("/results/" in p for p in ctl.paths()))

    def test_a_completed_run_with_failed_jobs_is_a_failed_completion(self):
        ctl = FakeController(result_statuses=("completed",), failed_jobs=1)
        _, rows = self.cycle(grant_comp(self.tmp, ["script_run"]), transport=self.with_server(ctl))
        complete = [r for r in rows if r["step"] == "complete"][0]
        self.assertEqual((complete["ok"], complete["detail"]), (False, "run completed; failed jobs: 1"))

    def test_controller_cli_may_not_turn_off_tls_verification(self):
        for flag in (["--tls-insecure"], ["--tls-insecure=true"], ["--TLS-Insecure"]):
            with self.subTest(flag=flag):
                comp = composition(self.tmp)
                comp["controller_cli"] = ["cfg", "--authenticator", "load-admin"] + flag
                with self.assertRaises(cell.CompositionError):
                    cell.validate(comp)

    def test_cookies_and_csrf_tokens_are_redacted(self):
        ctx = driver.Context({"controller_cli": ["cfg"]}, {}, None, None, None,
                             driver.Recorder(os.path.join(self.tmp, "results")), "abc1234")
        ctx.record("s", "x", False, 1, "Error: 403\nSet-Cookie: __Host-cfgms_session=sess111; Path=/\n"
                                       "sent __Host-cfgms_csrf=csrf222; X-CSRF-Token: hdr333 "
                                       '{"csrf_token": "body444"} Cookie: a=cookie555')
        [row] = results(self.tmp)
        for secret in ("sess111", "csrf222", "hdr333", "body444", "cookie555"):
            self.assertNotIn(secret, row["detail"])


class SecondReviewTests(Base):
    SECRETS = {"GH_TOKEN": "gh1", "GITHUB_TOKEN": "gh2", "ANTHROPIC_API_KEY": "an1",
               "ANTHROPIC_BASE_URL": "an2", "CLAUDE_CODE_OAUTH_TOKEN": "cl1", "CLAUDE_X": "cl2",
               "AWS_SECRET_ACCESS_KEY": "aw1", "CFGMS_TLS_INSECURE": "1", "CFGMS_TLS_INSECURE_CONFIRM": "1",
               "CFGMS_ADMIN_BUNDLE": "/x", "CFGMS_AUTHENTICATOR": "someone-else", "SOME_TOOL_PASSWORD": "pw"}
    NEEDED = {"PATH": "/usr/bin", "HOME": "/home/load", "USERPROFILE": "C:\\Users\\load",
              "APPDATA": "C:\\Users\\load\\AppData\\Roaming", "LOCALAPPDATA": "C:\\Users\\load\\AppData\\Local",
              "SYSTEMROOT": "C:\\Windows", "TEMP": "/tmp/x", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
              "XDG_RUNTIME_DIR": "/run/user/1000", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
              "CFGMS_API_URL": "https://controller-api.example:8443",
              "CONTAINER_HOST": "unix:///run/podman/podman.sock"}

    def with_env(self):
        saved = {k: os.environ.get(k) for k in {**self.SECRETS, **self.NEEDED}}
        os.environ.update(self.SECRETS)
        os.environ.update(self.NEEDED)

        def restore():
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)

    def test_children_get_an_allowlisted_environment_only(self):
        self.with_env()
        env = cell.cli_env()
        for k in self.SECRETS:
            self.assertNotIn(k, env)
        for k, v in self.NEEDED.items():
            self.assertEqual(env.get(k), v, k)
        self.assertTrue(all(k in cell.CHILD_ENV_NAMES or k.startswith(cell.CHILD_ENV_PREFIXES) for k in env))

    def test_cli_and_podman_children_both_get_it(self):
        self.with_env()
        cli, _ = self.cycle(composition(self.tmp))
        seen = []

        def runner(args, **kw):
            seen.append(kw)
            return done(0, "[]")
        cell.Podman(runner=runner).observed("vsteward-")
        for env in [kw["env"] for kw in cli.kwargs] + [seen[0]["env"]]:
            for k in self.SECRETS:
                self.assertNotIn(k, env)
            self.assertEqual(env.get("CFGMS_API_URL"), self.NEEDED["CFGMS_API_URL"])

    def test_paths_are_checked_with_the_platform_rule(self):
        # The harness host may be Windows: paths are checked with os.path.isabs. On this
        # platform the test uses the platform's own form; the Windows rule is checked
        # with ntpath, which is what os.path is on Windows.
        import ntpath
        import posixpath
        good = os.path.join(self.tmp, "state dir", "KILL")       # spaces are allowed
        self.assertEqual(driver.load_settings(composition(self.tmp, kill_switch=good))["kill_switch"], good)
        orig = driver.scenarios.os.path
        try:
            driver.scenarios.os.path = ntpath
            for p in ("C:\\ProgramData\\cfgms-testcell\\KILL", "\\\\server\\share\\KILL", "C:/state/KILL"):
                with self.subTest(windows=p):
                    self.assertEqual(driver.scenarios.abs_path(p, "x"), p)
            for p in ("state\\KILL", "C:state\\KILL", ""):
                with self.subTest(windows_bad=p), self.assertRaises(cell.CompositionError):
                    driver.scenarios.abs_path(p, "x")
            driver.scenarios.os.path = posixpath
            with self.assertRaises(cell.CompositionError):
                driver.scenarios.abs_path("C:\\ProgramData\\KILL", "x")
        finally:
            driver.scenarios.os.path = orig
        for bad in ("relative/KILL", "/x\nKILL", "/x\x00"):
            with self.subTest(bad=bad), self.assertRaises(cell.CompositionError):
                driver.load_settings(composition(self.tmp, kill_switch=bad))

    def test_a_successful_submit_names_the_result_run(self):
        ctl = FakeController(result_statuses=("completed",))
        _, rows = self.cycle(grant_comp(self.tmp, ["script_run"]), transport=self.with_server(ctl))
        submit = [r for r in rows if r["step"] == "submit"][0]
        self.assertEqual((submit["ok"], submit["detail"]), (True, f"result run {RESULT}"))


class TargetCountTests(Base):
    JOB_LINE = "Job ID:       b13b0aa9-2561-46f2-acd5-d1787acca0a8\nStatus:       pending\n"

    def test_the_job_is_followed_only_with_exactly_one_matching_count(self):
        bad = {
            "missing line": "",
            "many": "Target count: many\n",
            "negative": "Target count: -2\n",
            "trailing text": "Target count: 2abc\n",
            "two lines": "Target count: 2\nTarget count: 2\n",
            "other number": "Target count: 3\n",
            "empty value": "Target count:\n",
        }
        for name, tail in bad.items():
            with self.subTest(case=name):
                handlers = {("job", "submit"): done(0, self.JOB_LINE + tail),
                            ("job", "status"): done(0, "Status:  completed\n")}
                cli, rows = self.cycle(composition(self.tmp, scenarios=["config_push"]),
                                       cli=FakeCLI(self.clock, handlers))
                self.assertFalse(any(c[3:5] == ["job", "status"] for c in cli.calls))
                job = rows[-1]
                self.assertEqual((job["step"], job["ok"]), ("job", False))
                self.assertIn("the fence confirmed 2", job["detail"])
                for f in os.listdir(os.path.join(self.tmp, "results")):
                    os.remove(os.path.join(self.tmp, "results", f))
        for good in ("Target count: 2\n", "Target count:   2  \r\n"):
            with self.subTest(good=good):
                handlers = {("job", "submit"): done(0, self.JOB_LINE + good),
                            ("job", "status"): done(0, "Status:  completed\n")}
                _, rows = self.cycle(composition(self.tmp, scenarios=["config_push"]),
                                     cli=FakeCLI(self.clock, handlers))
                job = [r for r in rows if r["step"] == "job"][-1]
                self.assertEqual((job["step"], job["ok"]), ("job", True))
                for f in os.listdir(os.path.join(self.tmp, "results")):
                    os.remove(os.path.join(self.tmp, "results", f))

    def test_job_target_count_parser(self):
        self.assertEqual(driver.job_target_count("Job ID: x\nTarget count: 12\n"), 12)
        for out in ("", "Target count: 1e3", "Target count: 0x2", "Target count: 2 3",
                    "Target count: 2\nTarget count: 3", " Target count: 2", None):
            with self.subTest(out=out):
                self.assertIsNone(driver.job_target_count(out))

    def test_ids_that_are_not_steward_ids_never_reach_a_selector(self):
        for bad in ("steward-a,steward-b", "steward-a tag:prod", "all", "steward-a\n", "", "name:web*"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fence.target_selector([SID1, bad])
        rows = [dict(r) for r in ROWS]
        rows[1]["steward_id"] = f"{SID1},steward-other"      # would widen an id: selector
        rows[0]["steward_id"] = SID2 + "\n"
        comp = composition(self.tmp, scenarios=["config_push"])
        seen = []
        targets, err = fence.confirmed_targets(comp, rows, lambda ids: seen.append(ids) or {})
        self.assertEqual((targets, err, seen), ([], None, []))


class ExplicitIdentityTests(Base):
    """controller_cli must name the CLI's identity itself, never leave it to
    CFGMS_AUTHENTICATOR, CFGMS_ADMIN_BUNDLE, a stored session or default bundle paths."""

    def bundle(self, name="admin.bundle.yaml"):
        path = os.path.join(self.tmp, name)
        Path(path).write_text("bundle placeholder: never read by the tooling\n")
        return path

    def refused(self, cli):
        comp = composition(self.tmp)
        comp["controller_cli"] = cli
        with self.assertRaises(cell.CompositionError) as cm:
            cell.validate(comp)
        return str(cm.exception)

    def test_controller_cli_without_an_explicit_identity_is_refused(self):
        for cli in (["cfg"], ["cfg", "--authenticator"], ["cfg", "--authenticator="], ["cfg", "--bundle"],
                    ["cfg", "--bundle="], ["cfg", "--bundle", "--json"], ["cfg", "--authenticator", "--bundle"],
                    ["cfg", "--url", "https://controller.example:9080"], ["cfg", "--authenticatorx", "a"],
                    # the value of a value-taking flag is never an identity flag
                    ["cfg", "--output", "--authenticator", "x"], ["cfg", "-o", "--bundle", "x"],
                    ["cfg", "--url", "--authenticator", "x"]):
            with self.subTest(cli=cli):
                self.assertIn("--authenticator", self.refused(cli))

    def test_cfg_uses_the_last_value_so_only_one_identity_flag_is_allowed(self):
        b = self.bundle()
        for cli in (["cfg", "--authenticator", "x", "--authenticator="],
                    ["cfg", "--authenticator", "x", "--authenticator", "y"],
                    ["cfg", "--authenticator=x", "--authenticator=y"],
                    ["cfg", "--authenticator", "x", "--bundle", b],
                    ["cfg", "--bundle", b, "--authenticator=x"]):
            with self.subTest(cli=cli):
                self.refused(cli)

    def test_no_bundle_is_refused(self):
        for cli in (["cfg", "--authenticator", "x", "--no-bundle"], ["cfg", "--no-bundle=true", "--authenticator=x"]):
            with self.subTest(cli=cli):
                self.assertIn("--no-bundle", self.refused(cli))

    def test_a_bundle_path_must_be_an_existing_regular_file(self):
        self.assertIn("existing regular file", self.refused(["cfg", "--bundle", os.path.join(self.tmp, "missing.yaml")]))
        self.assertIn("existing regular file", self.refused(["cfg", "--bundle=" + self.tmp]))   # a directory

    def test_either_identity_flag_in_either_form_is_accepted(self):
        b = self.bundle()
        for cli in (["cfg", "--authenticator", "load-admin"], ["cfg", "--authenticator=load-admin"],
                    ["cfg", "--bundle", b], ["cfg", "--url", "https://controller.example:9080", "--bundle=" + b],
                    ["cfg", "-o", "json", "--authenticator", "load-admin"],
                    ["cfg", "--output=json", "--server-name", "ctrl", "--authenticator", "load-admin"]):
            with self.subTest(cli=cli):
                comp = composition(self.tmp)
                comp["controller_cli"] = cli
                self.assertEqual(cell.validate(comp)["controller_cli"], cli)
        self.assertEqual(cell.controller_identity(["cfg", "-o", "json", "--bundle", b]), ("bundle", b))
        comp = composition(self.tmp)
        comp["controller_cli"] = []          # no controller CLI at all stays allowed (cell.py up/down)
        self.assertEqual(cell.validate(comp)["controller_cli"], [])

    def test_identity_never_comes_from_the_environment(self):
        for name in ("CFGMS_AUTHENTICATOR", "CFGMS_ADMIN_BUNDLE"):
            self.assertNotIn(name, cell.CHILD_ENV_NAMES)
        saved = {k: os.environ.get(k) for k in ("CFGMS_AUTHENTICATOR", "CFGMS_ADMIN_BUNDLE")}
        os.environ.update({"CFGMS_AUTHENTICATOR": "someone-else", "CFGMS_ADMIN_BUNDLE": "/elsewhere"})
        try:
            env = cell.cli_env()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertNotIn("CFGMS_AUTHENTICATOR", env)
        self.assertNotIn("CFGMS_ADMIN_BUNDLE", env)

    def test_the_web_session_copy_names_its_identity(self):
        out = driver.scenarios.web_session_cli(["cfg", "--authenticator", "load-admin", "--url", "u"], "load-operator")
        self.assertTrue(cell.explicit_identity(out))
        self.assertEqual(out, ["cfg", "--authenticator", "load-operator", "--url", "u"])
        with self.assertRaises(cell.CompositionError):
            driver.scenarios.web_session_cli(["cfg", "--bundle", "/b"], "load-operator")


class IdentityEachCycleTests(Base):
    def test_arguments_after_double_dash_are_positional(self):
        # pflag stops parsing flags at "--": what follows is not a second identity flag.
        cli = ["cfg", "--authenticator", "load-admin", "--", "--authenticator=other"]
        self.assertEqual(cell.controller_identity(cli), ("authenticator", "load-admin"))
        with self.assertRaises(cell.IdentityError):
            cell.controller_identity(["cfg", "--", "--authenticator", "x"])

    def test_a_bundle_that_disappears_fails_the_cycle_closed(self):
        bundle = os.path.join(self.tmp, "admin.bundle.yaml")
        Path(bundle).write_text("bundle placeholder: never read by the tooling\n")
        comp = composition(self.tmp)
        comp["controller_cli"] = ["cfg", "--bundle", bundle]
        comp = cell.validate(comp)
        settings = driver.load_settings(comp)
        os.remove(bundle)
        cli = FakeCLI(self.clock)
        driver.run_cycle(comp, settings, 0, runner=cli, clock=self.clock, sleep=self.clock.sleep, rows=ROWS)
        rows = results(self.tmp)
        self.assertEqual(cli.calls, [])
        self.assertEqual(steps(rows), ["cell/identity"])
        self.assertIn("existing regular file", rows[0]["detail"])
        self.assertIn("cell/identity", driver.FAILURE_ONLY_STEPS)
        # With the file back, the cycle runs again.
        Path(bundle).write_text("bundle placeholder\n")
        driver.run_cycle(comp, settings, 1, runner=cli, clock=self.clock, sleep=self.clock.sleep, rows=ROWS)
        self.assertTrue(cli.calls)


if __name__ == "__main__":
    unittest.main()
