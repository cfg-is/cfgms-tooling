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
             "PrivateTmp": "yes", "UMask": "0077", "CapabilityBoundingSet": ""}


def parse(name):
    """{section: [(key, value)]}; repeated keys stay in order, comments dropped."""
    sections, cur = {}, None
    for line in (UNITS / name).read_text(encoding="utf-8").splitlines():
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
                self.assertEqual(one(u, "Service", key), want, f"{name}: {key}")
            self.assertTrue(values(u, "Service", "MemoryMax"), name)
            self.assertTrue(values(u, "Service", "CPUQuota"), name)
            families = set(one(u, "Service", "RestrictAddressFamilies").split())
            self.assertLessEqual(families, {"AF_UNIX", "AF_INET", "AF_INET6"}, name)
        for name in ("cfgms-testcell-load.service", "cfgms-testcell-retention.service"):
            self.assertEqual(one(parse(name), "Service", "ReadWritePaths"), "/var/lib/cfgms-testcell")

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
            r = subprocess.run([tool, "verify", *paths], capture_output=True, text=True, timeout=120,
                               stdin=subprocess.DEVNULL)
        # verify also reports problems in unrelated units installed on the host;
        # only lines about these units count.
        ours = [line for line in (r.stdout + r.stderr).splitlines()
                if any(name in line for name in UNIT_FILES)]
        self.assertEqual(ours, [], f"systemd-analyze verify (exit {r.returncode}):\n" + "\n".join(ours))


if __name__ == "__main__":
    unittest.main()
