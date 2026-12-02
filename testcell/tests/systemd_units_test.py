#!/usr/bin/env python3
"""Checks of the unattended runner's systemd units (testcell/deploy/systemd).
Run: python3 testcell/tests/systemd_units_test.py

The structural checks always run. systemd-analyze verify runs where systemd-analyze
is installed (the Linux CI runner); elsewhere that one test skips and says why."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

UNITS = Path(__file__).resolve().parents[1] / "deploy" / "systemd"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "load"))
sys.path.insert(1, str(Path(__file__).resolve().parents[1]))

import driver  # noqa: E402

UNIT_FILES = ("cfgms-testcell-load.service", "cfgms-testcell-load.timer",
              "cfgms-testcell-retention.service", "cfgms-testcell-retention.timer",
              "cfgms-testcell-relay.service")
HARDENING = {"NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes",
             "PrivateTmp": "yes", "UMask": "0077", "CapabilityBoundingSet": "",
             "ProtectProc": "invisible", "SystemCallErrorNumber": "EPERM", "LimitCORE": "0"}


README = UNITS.parents[1] / "load" / "README.md"
BACKSLASH = chr(92)


def render_drop_in(uid, shell=False):
    """The load service drop-in that the README's install printf writes, for uid.
    Emulated (each %s takes the next argument in order, a backslash-n is a newline)
    or, with shell=True, by running that printf in sh. Fails when the argument
    count differs from the %s count, or an argument is not "$uid"."""
    lines = README.read_text(encoding="utf-8").splitlines()
    [i] = [n for n, line in enumerate(lines) if "printf '" in line and "CONTAINER_HOST=" in line]
    cmd = lines[i].strip()
    while cmd.endswith(BACKSLASH):          # shell line continuation
        i += 1
        cmd = cmd[:-1].rstrip() + " " + lines[i].strip()
    m = re.fullmatch(r"printf '([^']*)'\s+(.*?)\s*>\s*(\S+)", cmd)
    if not m:
        raise AssertionError(f"unexpected drop-in command: {cmd}")
    fmt, args = m.group(1), m.group(2).split()
    if any(a != '"$uid"' for a in args):
        raise AssertionError(f"drop-in printf arguments are not all \"$uid\": {args}")
    if fmt.count("%s") != len(args):
        raise AssertionError(f"drop-in printf has {fmt.count('%s')} %s but {len(args)} arguments")
    if shell:
        script = 'uid="$1"; printf ' + "'" + fmt + "' " + " ".join(args)
        return subprocess.run(["sh", "-c", script, "sh", uid], capture_output=True, text=True,
                              check=True).stdout
    out = fmt
    for _ in args:
        out = out.replace("%s", uid, 1)
    return out.replace(BACKSLASH + "n", chr(10))


def parse(name):
    """{section: [(key, value)]}; repeated keys stay in order, comments dropped."""
    return parse_text((UNITS / name).read_text(encoding="utf-8"))


def parse_text(text):
    sections, cur = {}, None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.fullmatch(r"\[(\w+)\]", line)
        if m:
            cur = sections.setdefault(m.group(1), [])
            continue
        key, _, value = line.partition("=")
        cur.append((key.strip(), value.strip()))
    return sections


def values(unit, section, key):
    return [v for k, v in unit.get(section, []) if k == key]


def one(unit, section, key):
    v = values(unit, section, key)
    if len(v) != 1:
        raise AssertionError(f"{section}.{key}: expected one value, found {v}")
    return v[0]


class UnitStructureTests(unittest.TestCase):
    def test_every_unit_file_is_present(self):
        for name in UNIT_FILES:
            self.assertTrue((UNITS / name).is_file(), name)
        self.assertTrue((UNITS / "prometheus.service.d" / "cfgms-testcell.conf").is_file())

    def test_load_service_runs_one_cycle_as_its_account(self):
        u = parse("cfgms-testcell-load.service")
        self.assertEqual(one(u, "Service", "Type"), "oneshot")
        self.assertEqual(one(u, "Service", "User"), "cfgms-testcell")
        start = one(u, "Service", "ExecStart")
        self.assertIn("/usr/bin/python3 -I ", start)
        self.assertTrue(start.endswith("driver.py --composition /etc/cfgms-testcell/cell.json cycle"), start)

    def test_stop_timeout_leaves_room_for_the_cleanup(self):
        # driver.py: after SIGTERM the drift restore makes two podman calls of up to
        # RESTORE_TIMEOUT_SECONDS each, or a grant scenario makes its one run-end call
        # (grant.HTTP_TIMEOUT_S); then the cycle writes its rows.
        import grant
        u = parse("cfgms-testcell-load.service")
        value = one(u, "Service", "TimeoutStopSec")
        stop = re.fullmatch(r"([0-9]+)s", value)
        self.assertIsNotNone(stop, f"TimeoutStopSec={value}: this check reads only whole seconds such as 90s")
        self.assertLess(2 * driver.RESTORE_TIMEOUT_SECONDS + 30, int(stop.group(1)))
        self.assertLess(grant.HTTP_TIMEOUT_S + 30, int(stop.group(1)))
        value = one(u, "Service", "TimeoutStartSec")
        start = re.fullmatch(r"([0-9]+)min", value)
        self.assertIsNotNone(start, f"TimeoutStartSec={value}: this check reads only whole minutes such as 20min")
        self.assertEqual(driver.UNIT_TIMEOUT_SECONDS, int(start.group(1)) * 60)

    def test_verdicts_are_not_unit_failures(self):
        # driver.py compare: 3 regression, 4 insufficient; 1 and 2 must fail the unit.
        u = parse("cfgms-testcell-load.service")
        self.assertEqual(one(u, "Service", "SuccessExitStatus").split(), ["3", "4"])
        self.assertEqual(values(u, "Service", "Restart"), [])   # the timer is the retry

    def test_grant_credential_is_only_ever_encrypted(self):
        for name in UNIT_FILES:
            u = parse(name)
            self.assertEqual(values(u, "Service", "LoadCredential"), [], name)
            self.assertEqual(values(u, "Service", "SetCredential"), [], name)
        load = parse("cfgms-testcell-load.service")
        self.assertEqual(values(load, "Service", "LoadCredentialEncrypted"),
                         ["load-grant:/etc/credstore.encrypted/load-grant"])
        relay = parse("cfgms-testcell-relay.service")
        self.assertEqual(values(relay, "Service", "LoadCredentialEncrypted"),
                         ["observer-key:/etc/credstore.encrypted/observer-key"])

    def test_services_are_hardened(self):
        for name in ("cfgms-testcell-load.service", "cfgms-testcell-retention.service",
                     "cfgms-testcell-relay.service"):
            u = parse(name)
            for key, want in HARDENING.items():
                if name == "cfgms-testcell-load.service" and key == "ProtectHome":
                    # tmpfs hides every home and /run/user; the install drop-in binds
                    # back only the account's podman socket directory (next test).
                    want = "tmpfs"
                self.assertEqual(one(u, "Service", key), want, f"{name}: {key}")
            self.assertEqual(values(u, "Service", "SystemCallFilter"), ["@system-service", "~@privileged"], name)
            self.assertTrue(values(u, "Service", "MemoryMax"), name)
            self.assertTrue(values(u, "Service", "CPUQuota"), name)
            families = set(one(u, "Service", "RestrictAddressFamilies").split())
            self.assertLessEqual(families, {"AF_UNIX", "AF_INET", "AF_INET6"}, name)
        for name in ("cfgms-testcell-load.service", "cfgms-testcell-retention.service"):
            self.assertEqual(one(parse(name), "Service", "ReadWritePaths"), "/var/lib/cfgms-testcell")
        for name in ("cfgms-testcell-retention.service", "cfgms-testcell-relay.service"):
            self.assertEqual(one(parse(name), "Service", "ProcSubset"), "pid", name)

    def test_podman_is_reached_only_through_the_accounts_own_socket(self):
        load = parse("cfgms-testcell-load.service")
        host = [v for v in values(load, "Service", "Environment") if v.startswith("CONTAINER_HOST=")]
        self.assertEqual(len(host), 1)
        self.assertTrue(host[0].startswith("CONTAINER_HOST=unix:///run/user/"), host[0])
        self.assertTrue(host[0].endswith("/podman/podman.sock"), host[0])
        for path in UNITS.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                # No rootful podman socket, no root-owned engine access.
                self.assertNotIn("/run/podman/", text, path.name)
                self.assertNotIn("SocketGroup", text, path.name)

    def test_install_drop_in_binds_back_only_the_accounts_podman_directory(self):
        # ProtectHome=tmpfs empties /run/user; the README's install drop-in must bind
        # the account's podman directory back read-only, and the socket it names must
        # sit inside that directory, or every cycle's cell/status fails.
        # Render the README's printf with a sample UID the way printf does (each %s
        # takes the next argument, a backslash-n is a newline) and read the result
        # as a unit file. The argument count must match the %s count: with one
        # "$uid" short, printf would write an empty UID into a path.
        rendered = render_drop_in("1234")
        unit = parse_text(rendered)
        self.assertEqual(values(unit, "Unit", "Wants"), ["user@1234.service"])
        self.assertEqual(values(unit, "Unit", "After"), ["user@1234.service"])
        self.assertEqual(values(unit, "Service", "Environment"),
                         ["CONTAINER_HOST=unix:///run/user/1234/podman/podman.sock"])
        # Every BindReadOnlyPaths= path in the drop-in, over all its lines and the
        # space-separated paths on each: exactly the account's podman directory.
        binds = [p for v in values(unit, "Service", "BindReadOnlyPaths") for p in v.split()]
        self.assertEqual(binds, ["/run/user/1234/podman"])
        self.assertEqual(values(unit, "Service", "BindPaths"), [])
        socket = values(unit, "Service", "Environment")[0].removeprefix("CONTAINER_HOST=unix://")
        self.assertTrue(socket.startswith(values(unit, "Service", "BindReadOnlyPaths")[0] + "/"), socket)
        self.assertNotIn("//podman", rendered)
        if shutil.which("sh") and sys.platform != "win32":
            self.assertEqual(render_drop_in("1234", shell=True), rendered)
        load = parse("cfgms-testcell-load.service")
        self.assertEqual(values(load, "Service", "BindPaths"), [])
        self.assertEqual(values(load, "Service", "BindReadOnlyPaths"), [])   # UID only in the drop-in

    def test_load_timer_matches_the_default_interval(self):
        t = parse("cfgms-testcell-load.timer")
        self.assertEqual(one(t, "Timer", "OnUnitActiveSec"), f"{driver.DEFAULTS['interval_seconds']}s")
        self.assertEqual(one(t, "Timer", "Unit"), "cfgms-testcell-load.service")
        self.assertTrue(values(t, "Timer", "OnBootSec"))   # first run after boot
        self.assertTrue(values(t, "Timer", "RandomizedDelaySec"))
        self.assertEqual(one(t, "Install", "WantedBy"), "timers.target")

    def test_retention_prunes_results_and_baselines_daily(self):
        s = parse("cfgms-testcell-retention.service")
        starts = values(s, "Service", "ExecStart")
        self.assertEqual(len(starts), 2)
        self.assertIn("driver.py --composition /etc/cfgms-testcell/cell.json prune-results --keep-days 30",
                      starts[0])
        self.assertIn("testcell.py --config /etc/cfgms-testcell/testcell.json baseline prune --keep-days 30",
                      starts[1])
        # testcell exits 3 while the kill switch is engaged: not a failure.
        self.assertEqual(one(s, "Service", "SuccessExitStatus"), "3")
        t = parse("cfgms-testcell-retention.timer")
        self.assertEqual(one(t, "Timer", "OnCalendar"), "daily")
        self.assertEqual(one(t, "Timer", "Persistent"), "true")

    def test_long_lived_companions_restart_with_a_start_limit(self):
        relay = parse("cfgms-testcell-relay.service")
        self.assertEqual(one(relay, "Service", "Restart"), "on-failure")
        self.assertTrue(values(relay, "Service", "RestartSec"))
        self.assertEqual(one(relay, "Service", "RestartPreventExitStatus"), "2")
        self.assertTrue(values(relay, "Unit", "StartLimitIntervalSec"))
        self.assertTrue(values(relay, "Unit", "StartLimitBurst"))
        prom = (UNITS / "prometheus.service.d" / "cfgms-testcell.conf").read_text(encoding="utf-8")
        self.assertIn("Restart=on-failure", prom)
        self.assertIn("StartLimitBurst=", prom)

    def test_no_real_hosts_or_addresses(self):
        for path in UNITS.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
                    self.assertEqual(ip, "127.0.0.1", f"{path.name}: {ip}")


class SystemdAnalyzeTests(unittest.TestCase):
    def test_systemd_analyze_verify(self):
        tool = shutil.which("systemd-analyze")
        if not tool:
            # systemd-analyze exists only on systemd hosts; the Linux CI runner has
            # it, a Windows or container dev host does not. The structural checks
            # above still run there.
            self.skipTest("systemd-analyze is not installed on this host")
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name in UNIT_FILES:
                dst = Path(tmp, name)
                shutil.copyfile(UNITS / name, dst)
                paths.append(str(dst))
            # The prometheus drop-in is verified on a stand-in prometheus.service in
            # the same directory: verify adds the directories of the units it is
            # given to the unit path, so it loads the drop-in from there.
            Path(tmp, "prometheus.service").write_text(
                "[Unit]\nDescription=stand-in for the distribution unit\n\n"
                "[Service]\nExecStart=/bin/true\n", encoding="utf-8")
            Path(tmp, "prometheus.service.d").mkdir()
            shutil.copyfile(UNITS / "prometheus.service.d" / "cfgms-testcell.conf",
                            Path(tmp, "prometheus.service.d", "cfgms-testcell.conf"))
            paths.append(str(Path(tmp, "prometheus.service")))
            r = subprocess.run([tool, "verify", *paths], capture_output=True, text=True, timeout=120,
                               stdin=subprocess.DEVNULL)
        output = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, f"systemd-analyze verify exited {r.returncode}:\n{output}")
        # verify also reports problems in unrelated units installed on the host;
        # any line about these units counts, also with exit 0.
        names = UNIT_FILES + ("prometheus.service", "cfgms-testcell.conf")
        ours = [line for line in output.splitlines() if any(name in line for name in names)]
        self.assertEqual(ours, [], "systemd-analyze verify:\n" + "\n".join(ours))


if __name__ == "__main__":
    unittest.main()
