#!/usr/bin/env python3
"""
Tests: orc wakes a live epic owner with a note (`po-act.sh wake`,
scripts/fsm/wake.py, epic.py handle_wakes; cfgms-tooling #170).

  * a slice in NEEDS_OWNER with no wake left and no event waiting: a wake
    request makes the next loop pass queue one owner event that names the note
    below /memory, and one `events` turn follows. The slice's state, round,
    round budget and wakes do not change;
  * at most epic.ORC_WAKE_LIMIT wakes per slice and round, counted from the
    run's records, so a supervisor restart does not reset it; a new round of
    the slice has its own count;
  * a request for a slice that does not wait for the owner, a note that
    changed after the request and a note that holds a credential value are
    dropped and queue nothing;
  * wake.py's own path checks.

Same harness as test-fsm-epic.py (fsm_epiclib.py).

Run: python3 .claude/tooling/scripts/tests/test-fsm-wake.py
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_testlib import FSM, CLAUDE_TOKEN  # noqa: E402
from fsm_epiclib import EpicCase, submit, write  # noqa: E402

import epic  # noqa: E402
import retry_rule  # noqa: E402
import wake  # noqa: E402

WAKE = FSM / "wake.py"
# the external scanner is not under test here; the credential-value detector
# of secrets_scan.Scanner still runs
ENV = {"CFGMS_FSM_TRUFFLEHOG": "off"}
NOTE_REL = "areas/shared/epics/900/orc-ci-100-abc1234.md"
NOTE = "# CI log of slice 1\n\nThe test TestHello failed: want 1, got 2.\n"


class WakeCase(EpicCase):
    def set_pr(self, number, **fields):
        st = self.f.gh()
        for p in st["prs"]:
            if p["number"] == number:
                p.update(fields)
        self.f.gh(st)

    def flag(self, name):
        self.f.docker_state.mkdir(parents=True, exist_ok=True)
        (self.f.docker_state / f"flag-{name}").write_text("1")

    def needs_owner(self, n=1):
        return [r for r in self.recs("slice_transition") if r["slice"] == n and r["to"] == "NEEDS_OWNER"]

    def orc_events(self):
        return [r for r in self.recs("owner_event") if "orc wrote a note" in r["text"]]

    def quiet(self):
        """Every started turn has ended, and no turn starts for a while: the
        run waits (owner.next_step WAIT)."""
        def settled():
            if len(self.recs("owner_turn_end")) != len(self.recs("owner_turn_start")):
                return False
            starts = len(self.recs("owner_turn_start"))
            time.sleep(1.0)
            return (len(self.recs("owner_turn_start")) == starts
                    and len(self.recs("owner_turn_end")) == starts)
        self.wait_for("the run to wait", settled)

    def note(self, rel=NOTE_REL, text=NOTE):
        p = self.memory / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def request(self, path, n=1):
        p = subprocess.run([sys.executable, str(WAKE), "request", "--run-id", self.run_dir.name,
                            "--run-dir", str(self.run_dir), "--slice", str(n), "--note-file", str(path)],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()),
                         (0, f"FSM_WAKE_QUEUED:{self.run_dir.name}:{n}"), p.stderr)

    def dropped(self):
        return [r["orc_wake_dropped"] for r in self.recs("note") if "orc_wake_dropped" in r]

    def slice_facts(self, n=1):
        st = self.status(n)
        return (st.get("state"), st.get("round"), st.get("rounds_left"), st.get("wakes_left"))

    def to_needs_owner(self):
        """Slice 1 published and in NEEDS_OWNER(checks_failed); its event turn ended."""
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)]]})
        self.launch(env=ENV)
        pr = self.wait_pr(1)
        self.set_pr(pr["number"], rollup="FAILURE", rollupOid=self.f.remote_head("feature/epic-900-slice-1"))
        self.wait_for("NEEDS_OWNER", lambda: len(self.needs_owner()) == 1)
        self.quiet()
        return pr

    def no_wake_left(self):
        """Slice 1 in NEEDS_OWNER with every wake of round 1 spent, no event
        waiting: the run waits."""
        pr = self.to_needs_owner()
        # the signal changes four more times: each change wakes the owner once
        for i, m in enumerate(["CONFLICTING", "MERGEABLE", "CONFLICTING", "MERGEABLE"], 2):
            self.set_pr(pr["number"], mergeable=m)
            self.wait_for(f"wake {i}", lambda i=i: len(self.needs_owner()) == i)
        self.quiet()
        self.assertEqual(self.slice_facts(), ("NEEDS_OWNER", 1, 2, 0), self.debug())
        return pr

    def owner_text(self):
        return "".join(t["text"] for t in self.turns())


class TestDeliver(WakeCase):
    def test_a_wake_starts_one_events_turn_and_changes_nothing_of_the_slice(self):
        pr = self.no_wake_left()
        before = self.slice_facts()
        events, starts = len(self.recs("owner_event")), len(self.recs("owner_turn_start"))
        self.request(self.note())
        self.wait_for("the woken turn", lambda: len(self.recs("owner_turn_start")) == starts + 1)
        new = self.recs("owner_event")[events:]
        self.assertEqual(len(new), 1, f"{new}{self.debug()}")
        self.assertIn(f"/memory/{NOTE_REL}", new[0]["text"])
        self.assertEqual(new[0]["text"], f"slice 1 round 1 (pull request #{pr['number']}): orc wrote a "
                                         f"note for you. Read /memory/{NOTE_REL}.")
        self.assertNotIn("TestHello", new[0]["text"])            # never the note's text
        self.assertEqual(self.recs("owner_turn_start")[-1]["kind"], "events")
        self.quiet()
        self.assertEqual(len(self.recs("owner_turn_start")), starts + 1, self.debug())
        self.assertIn(f"Read /memory/{NOTE_REL}.", self.turns()[-1]["text"])
        self.assertEqual(self.slice_facts(), before, self.debug())
        self.assertEqual([r["orc_wake"] for r in self.recs("note") if "orc_wake" in r],
                         [{"slice": 1, "round": 1, "path": NOTE_REL}])
        self.assertIn(f"FSM_WAKE_DELIVERED:{self.run_dir.name}:1",
                      (self.run_dir / "logs" / "supervisor.log").read_text())
        self.assertFalse(list((self.run_dir / "wake-requests").iterdir()))   # taken

        # the second is delivered too; the third in the same round is dropped
        self.request(self.note())
        self.wait_for("the second wake", lambda: len(self.orc_events()) == 2)
        self.quiet()
        self.request(self.note())
        self.wait_for("the third request", lambda: self.dropped())
        self.assertEqual(self.dropped(), [{"slice": 1, "reason": "orc_wake_limit", "path": NOTE_REL}])
        self.assertIn(f"FSM_WAKE_DROPPED:{self.run_dir.name}:1:orc_wake_limit",
                      (self.run_dir / "logs" / "supervisor.log").read_text())
        time.sleep(1)
        self.assertEqual(len(self.orc_events()), 2)
        self.assertEqual(len(self.recs("owner_turn_start")), starts + 2, self.debug())
        self.assertEqual(self.slice_facts(), before, self.debug())

    def test_the_limit_holds_across_a_restart_and_a_new_round_has_its_own(self):
        pr = self.no_wake_left()
        self.request(self.note())
        self.wait_for("the first wake", lambda: len(self.orc_events()) == 1)
        self.quiet()
        run_id = self.run_dir.name
        self.proc.send_signal(signal.SIGTERM)
        rc, out = self.finish()
        self.assertEqual(rc, 75, out)
        # the woken turn of the second wake waits, then sends round 2
        idx = len(self.turns())
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)]] + [[]] * (idx - 1)
                     + [[{"op": "wait_flag", "name": "round2"},
                         write("src/a.go", "package src\n// v2\n"), submit(1)]]})
        self.launch("resume", run_id, env=ENV)
        self.request(self.note())
        self.wait_for("the second wake", lambda: len(self.orc_events()) == 2)
        self.wait_for("its turn", lambda: len(self.turns()) == idx + 1)
        # a third one in round 1, after the restart: the count was read back
        self.request(self.note())
        self.wait_for("the third request", lambda: self.dropped())
        self.assertEqual(self.dropped(), [{"slice": 1, "reason": "orc_wake_limit", "path": NOTE_REL}])
        self.assertEqual(len(self.orc_events()), 2)
        # round 2: its checks fail, the owner is woken by the slice; then orc may wake it
        self.flag("round2")
        self.wait_for("round 2 published", lambda: len(self.recs("slice_published")) == 2)
        self.wait_state(1, "LANDING")
        self.set_pr(pr["number"], rollup="FAILURE", rollupOid=self.f.remote_head("feature/epic-900-slice-1"))
        self.wait_for("NEEDS_OWNER in round 2", lambda: self.slice_facts()[:2] == ("NEEDS_OWNER", 2))
        self.quiet()
        self.request(self.note())
        self.wait_for("the wake of round 2", lambda: len(self.orc_events()) == 3)
        self.assertTrue(self.orc_events()[-1]["text"].startswith("slice 1 round 2 "))
        self.assertEqual([r["orc_wake"]["round"] for r in self.recs("note") if "orc_wake" in r], [1, 1, 2])


class TestDrop(WakeCase):
    def test_requests_that_are_dropped_queue_nothing(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)]]})
        self.launch(env=ENV)
        pr = self.wait_pr(1)
        self.quiet()
        events = len(self.recs("owner_event"))
        # LANDING: the slice does not wait for the owner
        self.request(self.note())
        self.wait_for("the request", lambda: len(self.dropped()) == 1)
        self.assertEqual(self.dropped()[-1]["reason"], "slice_not_waiting")
        self.assertEqual(len(self.recs("owner_event")), events)

        self.set_pr(pr["number"], rollup="FAILURE", rollupOid=self.f.remote_head("feature/epic-900-slice-1"))
        self.wait_for("NEEDS_OWNER", lambda: len(self.needs_owner()) == 1)
        self.quiet()
        events = len(self.recs("owner_event"))
        before = self.slice_facts()

        # the note changed after the request was written
        p = self.note()
        sha = retry_rule.sha256_hex(p.read_bytes())
        p.write_text(NOTE + "a later line\n")
        wake.write_request(self.run_dir, 1, NOTE_REL, sha)
        self.wait_for("the changed note", lambda: len(self.dropped()) == 2)
        self.assertEqual(self.dropped()[-1]["reason"], "note_changed")

        # the note holds a credential value the run's containers get
        secret_rel = "areas/shared/epics/900/orc-ci-100-def5678.md"
        self.request(self.note(secret_rel, f"token in the log: {CLAUDE_TOKEN}\n"))
        self.wait_for("the note with a secret", lambda: len(self.dropped()) == 3)
        self.assertEqual(self.dropped()[-1], {"slice": 1, "reason": "note_secret_detected",
                                              "path": secret_rel})
        time.sleep(1)
        self.assertEqual(len(self.recs("owner_event")), events)
        self.assertEqual(self.slice_facts(), before, self.debug())
        self.proc.send_signal(signal.SIGTERM)
        rc, out = self.finish()
        log = "\n".join(p.read_text(errors="replace") for p in (self.run_dir / "logs").iterdir()
                        if p.is_file())
        self.assertIn(f"FSM_WAKE_DROPPED:{self.run_dir.name}:1:note_secret_detected", log)
        for where, text in (("state.jsonl", (self.run_dir / "state.jsonl").read_text()),
                            ("logs", log), ("stdout", out), ("turns", self.owner_text())):
            self.assertNotIn(CLAUDE_TOKEN, text, where)
            self.assertNotIn(CLAUDE_TOKEN[:24], text, where)
        self.assertEqual(list((self.run_dir / "scan").rglob("*.txt")), [])


class TestPaths(unittest.TestCase):
    """wake.py's own checks, without a run."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="fsm-wake-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)], check=False))
        self.mem = self.root / "memory"
        (self.mem / "areas" / "a").mkdir(parents=True)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        (self.run_dir / "run.json").write_text(json.dumps({"memory_dir": str(self.mem)}))

    def call(self, note, n="1"):
        return subprocess.run([sys.executable, str(WAKE), "request", "--run-id", "epic-900-x",
                               "--run-dir", str(self.run_dir), "--slice", n, "--note-file", str(note)],
                              capture_output=True, text=True, timeout=30)

    def requests(self):
        d = self.run_dir / "wake-requests"
        return sorted(d.iterdir()) if d.is_dir() else []

    def refused(self, note, reason, n="1"):
        p = self.call(note, n)
        self.assertEqual((p.returncode, p.stdout.strip()), (3, f"FSM_WAKE_REFUSED:epic-900-x:{reason}"),
                         p.stderr)
        self.assertEqual(self.requests(), [])

    def test_refusals(self):
        good = self.mem / "areas" / "a" / "n.md"
        good.write_text("a note\n")
        for bad in ("0", "-1", "x", "", "1.5"):
            self.refused(good, "invalid_slice", bad)
        self.refused(self.root / "outside.md", "note_not_in_memory")
        (self.root / "outside.md").write_text("x\n")
        self.refused(self.root / "outside.md", "note_not_in_memory")
        os.symlink(good, self.mem / "areas" / "link.md")
        self.refused(self.mem / "areas" / "link.md", "note_not_in_memory")
        os.symlink(self.mem / "areas" / "a", self.mem / "areas" / "dirlink")
        self.refused(self.mem / "areas" / "dirlink" / "n.md", "note_not_in_memory")
        self.refused(self.mem / "areas" / "a", "note_not_in_memory")            # a directory
        self.refused(self.mem / "areas" / "a" / "missing.md", "note_not_in_memory")
        self.refused(f"{self.mem}/areas/../areas/a/n.md", "note_path_invalid")
        sp = self.mem / "areas" / "a" / "with space.md"
        sp.write_text("x\n")
        self.refused(sp, "note_path_invalid")
        big = self.mem / "areas" / "a" / "big.md"
        big.write_text("x" * (retry_rule.NOTE_MAX_BYTES + 1))
        self.refused(big, "note_too_large")
        ctl = self.mem / "areas" / "a" / "ctl.md"
        ctl.write_text("a\x1b[31m\n")
        self.refused(ctl, "note_has_control_characters")
        bin_ = self.mem / "areas" / "a" / "bin.md"
        bin_.write_bytes(b"\xff\xfe")
        self.refused(bin_, "note_not_text")

    def test_a_request_is_written_whole_and_taken_once(self):
        good = self.mem / "areas" / "a" / "n.md"
        good.write_text("a note\n")
        p = self.call(good, "3")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "FSM_WAKE_QUEUED:epic-900-x:3"))
        files = self.requests()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(files[0].read_text())["sha256"],
                         retry_rule.sha256_hex(b"a note\n"))
        # a writer's temp file is not a request; a file that is not a request is dropped
        (self.run_dir / "wake-requests" / ".half.tmp").write_text("{")
        (self.run_dir / "wake-requests" / "junk.json").write_text("{}")
        got = wake.take_requests(self.run_dir)
        self.assertEqual([r for _, r in got if r], [{"slice": 3, "path": "areas/a/n.md",
                                                       "sha256": retry_rule.sha256_hex(b"a note\n")}])
        self.assertEqual([n for n, r in got if r is None], ["junk.json"])
        self.assertEqual(sorted(x.name for x in (self.run_dir / "wake-requests").iterdir()), [".half.tmp"])
        self.assertEqual(wake.take_requests(self.run_dir), [])

    def test_a_link_swapped_in_after_the_check_is_not_followed(self):
        good = self.mem / "areas" / "a" / "n.md"
        good.write_text("a note\n")
        self.assertEqual(wake.read_note(self.mem, "areas/a/n.md"), b"a note\n")
        (self.root / "elsewhere").mkdir()
        (self.root / "elsewhere" / "n.md").write_text("not the note\n")
        os.rename(self.mem / "areas" / "a", self.mem / "areas" / "old")
        os.symlink(self.root / "elsewhere", self.mem / "areas" / "a")
        with self.assertRaises(wake.Refused) as cm:
            wake.read_note(self.mem, "areas/a/n.md")
        self.assertEqual(str(cm.exception), "note_not_in_memory")

    def test_a_fifo_in_the_notes_place_does_not_block_the_read(self):
        # the owner can write the memory folder: a FIFO swapped in between the
        # check and the open must not hang the supervisor's loop
        fifo = self.mem / "areas" / "a" / "n.md"
        os.mkfifo(fifo)
        self.refused(fifo, "note_not_in_memory")
        p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                            "import retry_rule\ntry:\n retry_rule._read_bounded(sys.argv[2], 'note')\n"
                            "except retry_rule.NoteError as e:\n print(e)", str(FSM), str(fifo)],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(p.stdout.strip(), "note_not_a_file", p.stderr)

    def test_the_limit(self):
        self.assertEqual(epic.ORC_WAKE_LIMIT, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
