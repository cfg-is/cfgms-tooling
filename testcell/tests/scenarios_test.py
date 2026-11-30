#!/usr/bin/env python3
"""Tests for the load scenarios, the target fence, the kill switch check and the
grant client. Run: python3 testcell/tests/scenarios_test.py"""

from __future__ import annotations

import json
import os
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
import driver  # noqa: E402
import fence  # noqa: E402
import grant  # noqa: E402
from driver_test import CONTROLLER, ROWS, SID1, SID2, FakeClock, FakeCLI, composition, done, status_json  # noqa: E402

TENANT = "load-synthetic"
CRED = "cfgag_0123abcd_" + "s3cr3t-Value_" * 3
PUBLIC = "https://controller-api.example:8443"
RUN, RESULT = "run-0001", "result-0001"


def write_cred(tmp, value=CRED, mode=0o600):
    p = os.path.join(tmp, "grant.cred")
    with open(p, "w") as f:
        f.write(value + "\n")
    os.chmod(p, mode)
    return p


def grant_comp(tmp, enabled, **over):
    load = {"scenarios": enabled, "grant": {"api_url": PUBLIC, "credential_file": write_cred(tmp)},
            "script_run": {"script_id": "load-probe", "version": "1.0.0"},
            "web_session": {"authenticator": "load-operator"}}
    load.update(over)
    return composition(tmp, **load)


def results(tmp):
    return driver.read_results(os.path.join(tmp, "results"))[0]


def steps(rows):
    return [f"{r['scenario']}/{r['step']}" for r in rows]


class FakeController:
    """The automation grant routes the scenarios call, answered from tables."""

    def __init__(self, run_tenant=TENANT, result_statuses=("running", "completed"), script_status=201):
        self.requests, self.run_tenant = [], run_tenant
        self.result_statuses = list(result_statuses)
        self.script_status = script_status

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
            return 201, {"data": {"run_id": RESULT, "tenant_id": TENANT, "device_count": 1,
                                  "version": body["version"], "script_id": body["script_id"]}}
        if method == "GET" and path == f"{base}/results/{RESULT}":
            st = self.result_statuses.pop(0) if len(self.result_statuses) > 1 else self.result_statuses[0]
            return 200, {"data": {"run_id": RESULT, "status": st, "failed_jobs": 0}}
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
        cli, _ = self.cycle(comp, cli=FakeCLI(self.clock, controller={SID2: TENANT}))
        self.assertEqual(sorted(cli.uploaded), [SID2])
        self.assertIn(["cfg", "--authenticator", "load-admin", "steward", "dna", f"id:{SID2}", "--json"], cli.calls)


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
            return done(0, "Job ID: b13b0aa9-2561-46f2-acd5-d1787acca0a8\n")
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
                                                grant={"api_url": url, "credential_file": "/x/cred"}))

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
    def test_credential_file_must_be_private_regular_and_hold_a_credential(self):
        good = write_cred(self.tmp)
        self.assertEqual(grant.read_secret_file(good), CRED)
        os.chmod(good, 0o640)
        with self.assertRaises(grant.CredentialError) as cm:
            grant.read_secret_file(good)
        self.assertNotIn(CRED, str(cm.exception))
        os.chmod(good, 0o600)
        with self.assertRaises(grant.CredentialError) as cm:
            grant.read_secret_file(self.tmp)                     # a directory
        self.assertIn("not a regular file", str(cm.exception))
        bad = write_cred(self.tmp, value="not-a-grant-credential")
        with self.assertRaises(grant.CredentialError) as cm:
            grant.read_secret_file(bad)
        self.assertNotIn("not-a-grant-credential", str(cm.exception))

    def test_a_symlinked_credential_file_is_refused(self):
        real = write_cred(self.tmp)
        link = os.path.join(self.tmp, "link.cred")
        os.symlink(real, link)
        with self.assertRaises(grant.CredentialError) as cm:
            grant.read_secret_file(link)
        self.assertIn("symlink", str(cm.exception))

    @unittest.skipIf(os.geteuid() == 0, "root owns every file it creates; the owner check needs a non-root run")
    def test_ownership_is_checked_on_the_open_descriptor(self):
        real_euid = os.geteuid
        os.geteuid = lambda: real_euid() + 1
        try:
            with self.assertRaises(grant.CredentialError) as cm:
                grant.read_secret_file(write_cred(self.tmp))
        finally:
            os.geteuid = real_euid
        self.assertIn("not owned", str(cm.exception))

    def test_an_unsafe_credential_file_is_a_recorded_error_without_the_secret(self):
        comp = grant_comp(self.tmp, ["api_read"])
        os.chmod(comp["load"]["grant"]["credential_file"], 0o644)
        ctl = FakeController()
        _, rows = self.cycle(comp, transport=self.with_server(ctl))
        self.assertEqual(ctl.requests, [])
        self.assertEqual(steps(rows), ["api_read/error"])
        self.assertNotIn(CRED, json.dumps(rows))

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
        self.assertEqual([(r["step"], r["ok"]) for r in rows], [("submit", False)])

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
                                         "tag:vsteward", "--json"])
        self.assertEqual([(r["scenario"], r["step"], r["ok"]) for r in rows], [("web_session", "session", True)])
        self.assertEqual(driver.scenarios.web_session_cli(["cfg", "--authenticator=a", "--api-url", "u"], "b"),
                         ["cfg", "--authenticator=b", "--api-url", "u"])

    def test_settings_are_validated_strictly(self):
        bad = [
            {"scenarios": ["api_read"], "grant": None},
            {"grant": {"api_url": PUBLIC, "credential_file": "/x", "token": "inline"}},
            {"grant": {"api_url": PUBLIC, "credential_file": "relative"}},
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

    def test_steps_recorded_only_on_failure_are_exempt_from_the_missing_step_rule(self):
        for step in ("cell/targets", "cell/kill_switch"):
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


if __name__ == "__main__":
    unittest.main()
