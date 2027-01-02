#!/usr/bin/env python3
"""
Tests: orc wakes a live epic owner with a note (`po-act.sh wake`,
scripts/fsm/wake.py, epic.py handle_wakes; cfgms-tooling #170).

  * a slice that waits for the owner in any state (REJECTED, STALE,
    NEEDS_OWNER) gets the note; in every other state the request is dropped;
  * a slice in NEEDS_OWNER with no wake left and no event waiting: a wake
    request makes the next loop pass copy the note to the read-only
    context/orc-notes/<sha256>.md and queue one owner event that names that
    copy, and one `events` turn follows. The slice's state, round, round
    budget and wakes do not change;
  * at most epic.ORC_WAKE_LIMIT wakes per slice and round, counted from the
    run's records, so a supervisor restart does not reset it; a new round of
    the slice has its own count, and a request of the old round is dropped
    (round_changed);
  * a request for a slice that does not wait for the owner, a note that
    changed after the request, a note of another epic's folder and a note
    that holds a credential value are dropped and queue nothing;
  * requests left at a restart and at the end of the run are dropped; a
    request file that cannot be removed is recorded once;
  * wake.py's own path checks.

Same harness as test-fsm-epic.py (fsm_epiclib.py).

Run: python3 .claude/tooling/scripts/tests/test-fsm-wake.py
"""
import io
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

from fsm_testlib import FSM, CLAUDE_TOKEN, TOOLING  # noqa: E402
from fsm_epiclib import EpicCase, submit, write  # noqa: E402

import agent_session  # noqa: E402
import epic  # noqa: E402
import owner as O  # noqa: E402
import retry_rule  # noqa: E402
import slices as S  # noqa: E402
import state as statemod  # noqa: E402
import wake  # noqa: E402

WAKE = FSM / "wake.py"
# the external scanner is not under test here; the credential-value detector
# of secrets_scan.Scanner still runs
ENV = {"CFGMS_FSM_TRUFFLEHOG": "off"}
NOTE_REL = "areas/shared/epics/900/orc-ci-100-abc1234.md"
NOTE = "# CI log of slice 1\n\nThe test TestHello failed: want 1, got 2.\n"
NOTE_SHA = retry_rule.sha256_hex(NOTE.encode())
COPY = f"/fsm/context/orc-notes/{NOTE_SHA}.md"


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

    def raw_request(self, rnd, rel=NOTE_REL, sha=NOTE_SHA, n=1):
        """A request as po-act wrote it at an earlier moment."""
        return wake.write_request(self.run_dir, n, rnd, rel, sha)

    def copy_of(self, sha=NOTE_SHA):
        return self.run_dir / "context" / "orc-notes" / f"{sha}.md"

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
        # the event points at the supervisor's read-only copy, not at the memory file
        self.assertEqual(new[0]["text"], f"slice 1 round 1 (pull request #{pr['number']}): orc wrote a "
                                         f"note for you. Read {COPY}.")
        self.assertNotIn("TestHello", new[0]["text"])            # never the note's text
        self.assertEqual(self.recs("owner_turn_start")[-1]["kind"], "events")
        copy = self.copy_of()
        self.assertEqual(retry_rule.sha256_hex(copy.read_bytes()), NOTE_SHA)
        self.assertFalse(copy.is_symlink())
        self.assertEqual(copy.stat().st_mode & 0o777, 0o644)
        # the copy is below the context dir, which the owner container mounts read-only
        runs = [a for r in self.f.records("docker") for a in [r.get("argv", [])]
                if a[:1] == ["run"] and "cfg-owner-900" in a]
        self.assertTrue(runs)
        self.assertTrue(all(f"{self.run_dir / 'context'}:{agent_session.CONTEXT_MOUNT}:ro" in a
                            for a in runs), runs)
        self.assertEqual(O.ORC_NOTES_DIR, f"{agent_session.CONTEXT_MOUNT}/{wake.NOTES_DIR}")
        self.quiet()
        self.assertEqual(len(self.recs("owner_turn_start")), starts + 1, self.debug())
        self.assertIn(f"Read {COPY}.", self.turns()[-1]["text"])
        self.assertEqual(self.slice_facts(), before, self.debug())
        self.assertEqual([r["orc_wake"] for r in self.recs("note") if "orc_wake" in r],
                         [{"slice": 1, "round": 1, "path": NOTE_REL, "sha256": NOTE_SHA}])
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
        # a request left from before the restart is dropped when the loop starts
        self.note()
        self.raw_request(1)
        self.launch("resume", run_id, env=ENV)
        self.wait_for("the stale request", lambda: self.dropped())
        self.assertEqual(self.dropped(), [{"slice": 1, "reason": "stale_at_start", "path": NOTE_REL}])
        self.assertEqual(len(self.orc_events()), 1)
        self.request(self.note())
        self.wait_for("the second wake", lambda: len(self.orc_events()) == 2)
        self.wait_for("its turn", lambda: len(self.turns()) == idx + 1)
        # a third one in round 1, after the restart: the count was read back
        self.request(self.note())
        self.wait_for("the third request", lambda: len(self.dropped()) == 2)
        self.assertEqual(self.dropped()[-1], {"slice": 1, "reason": "orc_wake_limit", "path": NOTE_REL})
        self.assertEqual(len(self.orc_events()), 2)
        # round 2: its checks fail, the owner is woken by the slice; then orc may wake it
        self.flag("round2")
        self.wait_for("round 2 published", lambda: len(self.recs("slice_published")) == 2)
        self.wait_state(1, "LANDING")
        self.set_pr(pr["number"], rollup="FAILURE", rollupOid=self.f.remote_head("feature/epic-900-slice-1"))
        self.wait_for("NEEDS_OWNER in round 2", lambda: self.slice_facts()[:2] == ("NEEDS_OWNER", 2))
        self.quiet()
        # a request that po-act wrote while the slice was in round 1
        self.raw_request(1)
        self.wait_for("the round 1 request", lambda: len(self.dropped()) == 3)
        self.assertEqual(self.dropped()[-1], {"slice": 1, "reason": "round_changed", "path": NOTE_REL})
        self.assertEqual(len(self.orc_events()), 2)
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
        self.raw_request(1, sha=sha)
        self.wait_for("the changed note", lambda: len(self.dropped()) == 2)
        self.assertEqual(self.dropped()[-1]["reason"], "note_changed")

        # a note of another epic's folder (a request written by hand)
        other = "areas/shared/epics/901/orc-ci-1-x.md"
        self.raw_request(1, rel=other, sha=retry_rule.sha256_hex(self.note(other).read_bytes()))
        self.wait_for("another epic's note", lambda: len(self.dropped()) == 3)
        self.assertEqual(self.dropped()[-1], {"slice": 1, "reason": "note_not_in_epic_folder",
                                              "path": other})

        # the note holds a credential value the run's containers get
        secret_rel = "areas/shared/epics/900/orc-ci-100-def5678.md"
        self.request(self.note(secret_rel, f"token in the log: {CLAUDE_TOKEN}\n"))
        self.wait_for("the note with a secret", lambda: len(self.dropped()) == 4)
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
        self.assertFalse((self.run_dir / "context" / "orc-notes").exists())   # nothing copied

    def test_a_failure_while_delivering_drops_with_internal_error_and_spends_no_wake(self):
        pr = self.to_needs_owner()
        events = len(self.recs("owner_event"))
        # the copy cannot be written: context/orc-notes is a file
        blocker = self.run_dir / "context" / "orc-notes"
        blocker.write_text("not a folder\n")
        self.request(self.note())
        self.wait_for("the failed request", lambda: self.dropped())
        self.assertEqual(self.dropped(), [{"slice": 1, "reason": "internal_error", "path": NOTE_REL}])
        self.assertIn(f"FSM_WAKE_DROPPED:{self.run_dir.name}:1:internal_error",
                      (self.run_dir / "logs" / "supervisor.log").read_text())
        self.assertEqual(len(self.recs("owner_event")), events)
        self.assertEqual([r for r in self.recs("note") if "orc_wake" in r], [])
        self.assertIsNone(self.proc.poll())
        # no wake was spent: two more are delivered
        blocker.unlink()
        self.request(self.note())
        self.wait_for("the first delivered wake", lambda: len(self.orc_events()) == 1)
        self.quiet()
        self.request(self.note())
        self.wait_for("the second delivered wake", lambda: len(self.orc_events()) == 2)
        self.assertTrue(self.orc_events()[-1]["text"].startswith(
            f"slice 1 round 1 (pull request #{pr['number']}): "))

    def test_a_request_file_that_cannot_be_removed_is_recorded_once(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)]]})
        self.launch(env=ENV)
        self.wait_pr(1)
        self.quiet()
        stuck = self.run_dir / "wake-requests" / "1-1-0123456789abcdef.json"
        stuck.mkdir(parents=True)                 # unlink(2) fails on a directory
        (stuck / "x").write_text("x")
        self.wait_for("the record", lambda: self.dropped())
        time.sleep(1)                             # many more loop passes
        self.assertEqual(self.dropped(), [{"slice": 0, "reason": "not_removable", "path": ""}])
        self.assertIsNone(self.proc.poll())       # the loop goes on
        self.assertEqual((self.run_dir / "logs" / "supervisor.log").read_text().count(
            "FSM_WAKE_DROPPED:" + self.run_dir.name + ":0:not_removable"), 1)


class TestRunEnd(EpicCase):
    """The end of a run drops what is left (shutdown), with a real run dir and
    the fakes of fsm_testlib on PATH."""

    def supervisor(self, waiting=False):
        """A supervisor in this process. waiting: slice 1 (pull request #5)
        is in NEEDS_OWNER in round 1, as state.jsonl tells it."""
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(self.f.env(**ENV))
        run = statemod.RunDir("epic-900-end", base=self.f.runs)
        run.create({"mode": "epic", "epic": 900, "memory_dir": str(self.memory),
                    "tooling_root": str(TOOLING), "remote_url": str(self.f.remote), "key": "epic-900"})
        (run.path / "logs").mkdir(exist_ok=True)
        if waiting:
            run.append("slice_pr", slice=1, pr=5, branch="fsm/epic-900/slice-1")
            run.append("slice_transition", slice=1, to="NEEDS_OWNER", reason="test",
                       ctx={"slice": 1, "round": 1, "published": True})
        p = self.memory / NOTE_REL
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(NOTE)
        self.out = io.StringIO()
        return run, epic.EpicSupervisor(run, out=self.out)

    @staticmethod
    def drops(run):
        return [r["orc_wake_dropped"] for r in run.records() if "orc_wake_dropped" in r]

    def result_lines(self):
        return [ln.split("] ", 1)[1] for ln in self.out.getvalue().splitlines()
                if "FSM_WAKE_DELIVERED:" in ln or "FSM_WAKE_DROPPED:" in ln]

    def test_every_state_that_waits_for_the_owner_takes_a_wake_and_no_other(self):
        run, _sv = self.supervisor()
        waits = {"REJECTED", "STALE", "NEEDS_OWNER"}
        for n, state in enumerate(S.STATES, 1):
            run.append("slice_transition", slice=n, to=state, reason="test",
                       ctx={"slice": n, "round": 1, "published": state != "NEW"})
        sv = epic.EpicSupervisor(run, out=self.out)
        for n, state in enumerate(S.STATES, 1):
            self.assertEqual(sv.book.get(n).state, state)
            wake.write_request(run.path, n, 1, NOTE_REL, NOTE_SHA)
            sv.handle_wakes()
        self.assertEqual(self.result_lines(), [
            f"FSM_WAKE_DELIVERED:{run.run_id}:{n}" if state in waits
            else f"FSM_WAKE_DROPPED:{run.run_id}:{n}:slice_not_waiting"
            for n, state in enumerate(S.STATES, 1)])
        self.assertEqual(sorted(sv.orc_wakes),
                         [(n, 1) for n, state in enumerate(S.STATES, 1) if state in waits])

    def test_a_failure_in_the_event_push_spends_no_wake(self):
        run, sv = self.supervisor(waiting=True)
        real_push = sv.olog.push

        def full_disk(_text):
            raise OSError(28, "No space left on device")
        sv.olog.push = full_disk
        wake.write_request(run.path, 1, 1, NOTE_REL, NOTE_SHA)
        sv.handle_wakes()
        self.assertEqual(self.drops(run), [{"slice": 1, "reason": "internal_error", "path": NOTE_REL}])
        self.assertEqual(sv.orc_wakes, {})
        sv.olog.push = real_push
        for _ in range(3):
            wake.write_request(run.path, 1, 1, NOTE_REL, NOTE_SHA)
            time.sleep(0.002)
        sv.handle_wakes()
        self.assertEqual(sv.orc_wakes, {(1, 1): 2})
        self.assertEqual(self.result_lines(), [
            f"FSM_WAKE_DROPPED:{run.run_id}:1:internal_error",
            f"FSM_WAKE_DELIVERED:{run.run_id}:1", f"FSM_WAKE_DELIVERED:{run.run_id}:1",
            f"FSM_WAKE_DROPPED:{run.run_id}:1:orc_wake_limit"])

    def test_a_log_file_that_cannot_be_written_loses_no_request(self):
        run, sv = self.supervisor(waiting=True)
        # supervisor.log cannot be opened for append, and the copy cannot be written
        (run.path / "logs" / "supervisor.log").mkdir()
        run.context_dir.mkdir(parents=True, exist_ok=True)
        (run.context_dir / "orc-notes").write_text("not a folder\n")
        wake.write_request(run.path, 1, 1, NOTE_REL, NOTE_SHA)
        time.sleep(0.002)
        wake.write_request(run.path, 2, 1, NOTE_REL, NOTE_SHA)
        sv.handle_wakes()
        self.assertEqual(self.drops(run), [{"slice": 1, "reason": "internal_error", "path": NOTE_REL},
                                           {"slice": 2, "reason": "slice_not_waiting", "path": NOTE_REL}])
        self.assertEqual(self.result_lines(), [f"FSM_WAKE_DROPPED:{run.run_id}:1:internal_error",
                                               f"FSM_WAKE_DROPPED:{run.run_id}:2:slice_not_waiting"])
        self.assertEqual(list((run.path / "wake-requests").iterdir()), [])

    def drive_interrupted(self, run, sv):
        """drive() of a run in OWNER whose owner loop handles the wake
        requests once; a SIGTERM (Interrupted) ends it, as the signal
        handler of supervisor.py raises it."""
        run.append("transition", to=epic.OWNER, ctx={})

        def loop():
            sv.handle_wakes()
            raise epic.sup.Interrupted("SIGTERM")
        sv.loop = loop
        with self.assertRaises(epic.sup.Interrupted):
            sv.drive()
        self.assertEqual(list((run.path / "wake-requests").iterdir()), [])

    def interrupt_on_record(self, run, key, reason=None):
        """run.append raises Interrupted once, at the first record with `key`
        (and that drop reason): a signal after the result line is out."""
        real = run.append
        fired = []

        def append(kind, **fields):
            rec = fields.get(key)
            if rec is not None and not fired and (reason is None or rec.get("reason") == reason):
                fired.append(1)
                raise epic.sup.Interrupted("SIGTERM")
            return real(kind, **fields)
        run.append = append

    def test_an_interrupt_mid_batch_leaves_every_request_one_line(self):
        run, sv = self.supervisor(waiting=True)

        def interrupted(_text):
            raise epic.sup.Interrupted("SIGTERM")
        sv.olog.push = interrupted
        for n in (1, 2, 3):
            wake.write_request(run.path, n, 1, NOTE_REL, NOTE_SHA)
            time.sleep(0.002)
        self.drive_interrupted(run, sv)
        self.assertEqual(sorted(d["slice"] for d in self.drops(run)), [1, 2, 3])
        self.assertEqual({d["reason"] for d in self.drops(run)}, {"run_ended"})
        self.assertEqual(sorted(self.result_lines()),
                         [f"FSM_WAKE_DROPPED:{run.run_id}:{n}:run_ended" for n in (1, 2, 3)])
        self.assertEqual(sv.orc_wakes, {})

    def test_an_interrupt_after_the_delivered_line_adds_no_second_line(self):
        run, sv = self.supervisor(waiting=True)
        self.interrupt_on_record(run, "orc_wake")
        wake.write_request(run.path, 1, 1, NOTE_REL, NOTE_SHA)
        time.sleep(0.002)
        wake.write_request(run.path, 2, 1, NOTE_REL, NOTE_SHA)
        self.drive_interrupted(run, sv)
        self.assertEqual(self.result_lines(), [f"FSM_WAKE_DELIVERED:{run.run_id}:1",
                                               f"FSM_WAKE_DROPPED:{run.run_id}:2:run_ended"])

    def test_an_interrupt_after_a_drop_line_adds_no_second_line(self):
        run, sv = self.supervisor(waiting=True)
        self.interrupt_on_record(run, "orc_wake_dropped", reason="slice_not_waiting")
        wake.write_request(run.path, 3, 1, NOTE_REL, NOTE_SHA)
        time.sleep(0.002)
        wake.write_request(run.path, 2, 1, NOTE_REL, NOTE_SHA)
        self.drive_interrupted(run, sv)
        self.assertEqual(self.result_lines(), [f"FSM_WAKE_DROPPED:{run.run_id}:3:slice_not_waiting",
                                               f"FSM_WAKE_DROPPED:{run.run_id}:2:run_ended"])

    def test_abandon_drops_requests_left(self):
        run, _sv = self.supervisor()
        for n in (1, 2):
            wake.write_request(run.path, n, 1, NOTE_REL, NOTE_SHA)
            time.sleep(0.002)
        out = io.StringIO()
        self.assertEqual(epic.sup.cmd_abandon(run.run_id, "test", out=out), 0)
        lines = [ln for ln in out.getvalue().splitlines() if ln.startswith("FSM_WAKE_")]
        self.assertEqual(lines, [f"FSM_WAKE_DROPPED:{run.run_id}:{n}:run_ended" for n in (1, 2)])
        self.assertEqual(self.drops(run), [{"slice": n, "reason": "run_ended", "path": NOTE_REL}
                                           for n in (1, 2)])
        self.assertIn(f"FSM_WAKE_DROPPED:{run.run_id}:1:run_ended",
                      (run.path / "logs" / "supervisor.log").read_text())
        self.assertEqual(list((run.path / "wake-requests").iterdir()), [])

    def test_shutdown_drops_requests_left(self):
        run, sv = self.supervisor()
        wake.write_request(run.path, 1, 1, NOTE_REL, NOTE_SHA)
        sv.shutdown()
        self.assertEqual(self.drops(run), [{"slice": 1, "reason": "run_ended", "path": NOTE_REL}])
        self.assertEqual(list((run.path / "wake-requests").iterdir()), [])

    def test_at_loop_start_only_requests_from_before_the_lock_are_stale(self):
        # A request written to an earlier supervisor is dropped; one written
        # after this supervisor took the run lock (a wake sent while a resumed
        # run restores) is handled like any other request.
        run, sv = self.supervisor()
        wake.write_request(run.path, 1, 1, NOTE_REL, NOTE_SHA)
        time.sleep(0.05)
        run.acquire_lock()
        self.addCleanup(run.release_lock)
        time.sleep(0.05)
        wake.write_request(run.path, 1, 1, NOTE_REL, NOTE_SHA)
        sv.start_wakes()
        self.assertEqual(self.drops(run), [{"slice": 1, "reason": "stale_at_start", "path": NOTE_REL},
                                           {"slice": 1, "reason": "slice_not_waiting", "path": NOTE_REL}])
        log = (run.path / "logs" / "supervisor.log").read_text()
        self.assertIn(f"FSM_WAKE_DROPPED:{run.run_id}:1:slice_not_waiting", log)


class TestPaths(unittest.TestCase):
    """wake.py's own checks, without a supervisor."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="fsm-wake-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)], check=False))
        self.mem = self.root / "memory"
        self.ep = self.mem / "areas" / "a" / "epics" / "900"
        self.ep.mkdir(parents=True)
        self.run_dir = self.root / "run"
        (self.run_dir / "context" / "slices" / "3").mkdir(parents=True)
        (self.run_dir / "context" / "slices" / "1").mkdir(parents=True)
        for n, rnd in ((1, 1), (3, 2)):
            (self.run_dir / "context" / "slices" / str(n) / "status.json").write_text(
                json.dumps({"slice": n, "round": rnd, "state": "NEEDS_OWNER"}))
        (self.run_dir / "run.json").write_text(json.dumps({"memory_dir": str(self.mem), "epic": 900}))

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
        good = self.ep / "orc-n.md"
        good.write_text("a note\n")
        for bad in ("0", "-1", "x", "", "1.5"):
            self.refused(good, "invalid_slice", bad)
        self.refused(good, "unknown_slice", "2")                     # no status.json
        self.refused(self.root / "outside.md", "note_not_in_memory")
        (self.root / "outside.md").write_text("x\n")
        self.refused(self.root / "outside.md", "note_not_in_memory")
        os.symlink(good, self.ep / "orc-link.md")
        self.refused(self.ep / "orc-link.md", "note_not_in_memory")
        os.symlink(self.mem / "areas" / "a", self.mem / "areas" / "dirlink")
        self.refused(self.mem / "areas" / "dirlink" / "epics" / "900" / "orc-n.md", "note_not_in_memory")
        (self.ep / "orc-dir.md").mkdir()
        self.refused(self.ep / "orc-dir.md", "note_not_in_memory")          # a directory
        self.refused(self.ep / "orc-missing.md", "note_not_in_memory")
        self.refused(f"{self.mem}/areas/a/epics/../epics/900/orc-n.md", "note_path_invalid")
        for name in ("orc-with space.md", "n.md", "orc-n.txt"):
            (self.ep / name).write_text("x\n")
            self.refused(self.ep / name, "note_path_invalid")              # base name orc-*.md
        long = self.ep / ("orc-" + "x" * 200 + ".md")
        long.write_text("x\n")
        self.refused(long, "note_path_invalid")                            # over 200 characters
        # outside the epic's own areas/*/epics/<N>/ folder
        for rel in ("areas/a/epics/901/orc-n.md", "areas/a/orc-n.md", "orc-n.md",
                    "areas/a/epics/900/sub/orc-n.md", "x/a/epics/900/orc-n.md"):
            p = self.mem / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n")
            self.refused(p, "note_not_in_epic_folder")
        big = self.ep / "orc-big.md"
        big.write_text("x" * (retry_rule.NOTE_MAX_BYTES + 1))
        self.refused(big, "note_too_large")
        ctl = self.ep / "orc-ctl.md"
        ctl.write_text("a\x1b[31m\n")
        self.refused(ctl, "note_has_control_characters")
        bin_ = self.ep / "orc-bin.md"
        bin_.write_bytes(b"\xff\xfe")
        self.refused(bin_, "note_not_text")
        (self.run_dir / "run.json").write_text(json.dumps({"memory_dir": str(self.mem)}))
        self.refused(good, "no_memory_dir")                                # no epic in run.json

    def test_a_request_is_written_whole_and_taken_once(self):
        good = self.ep / "orc-n.md"
        good.write_text("a note\n")
        p = self.call(good, "3")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "FSM_WAKE_QUEUED:epic-900-x:3"))
        files = self.requests()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        want = {"slice": 3, "round": 2, "path": "areas/a/epics/900/orc-n.md",
                "sha256": retry_rule.sha256_hex(b"a note\n")}
        self.assertEqual({k: v for k, v in json.loads(files[0].read_text()).items() if k != "at"}, want)
        # a writer's temp file is not a request; a file that is not a request is dropped
        (self.run_dir / "wake-requests" / ".half.tmp").write_text("{")
        (self.run_dir / "wake-requests" / "junk.json").write_text("{}")
        got = list(wake.take_requests(self.run_dir))
        self.assertEqual([r for _, r, _ in got if r], [want])
        self.assertEqual([n for n, r, _ in got if r is None], ["junk.json"])
        self.assertTrue(all(removed for _, _, removed in got))
        self.assertEqual(sorted(x.name for x in (self.run_dir / "wake-requests").iterdir()), [".half.tmp"])
        self.assertEqual(list(wake.take_requests(self.run_dir)), [])

    def test_an_orc_held_note_is_taken_and_a_held_note_is_not(self):
        # orc writes Reeve's answer to a held question as orc-held-<slug>.md
        good = self.ep / "orc-held-x.md"
        good.write_text("Settled held question: x\n")
        p = self.call(good, "3")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "FSM_WAKE_QUEUED:epic-900-x:3"))
        self.assertEqual(json.loads(self.requests()[0].read_text())["path"], "areas/a/epics/900/orc-held-x.md")
        for name in self.requests():
            name.unlink()
        bare = self.ep / "held-x.md"
        bare.write_text("Settled held question: x\n")
        self.refused(bare, "note_path_invalid")

    def test_a_file_that_cannot_be_removed_is_reported_and_skipped(self):
        d = self.run_dir / "wake-requests" / "1-1-0123456789abcdef.json"
        d.mkdir(parents=True)
        got = list(wake.take_requests(self.run_dir))
        self.assertEqual(got, [(d.name, None, False)])
        self.assertEqual(list(wake.take_requests(self.run_dir, skip={d.name})), [])

    def test_a_link_swapped_in_after_the_check_is_not_followed(self):
        good = self.ep / "orc-n.md"
        good.write_text("a note\n")
        rel = "areas/a/epics/900/orc-n.md"
        self.assertEqual(wake.read_note(self.mem, rel), b"a note\n")
        (self.root / "elsewhere").mkdir()
        (self.root / "elsewhere" / "orc-n.md").write_text("not the note\n")
        os.rename(self.ep, self.mem / "areas" / "a" / "epics" / "old")
        os.symlink(self.root / "elsewhere", self.ep)
        with self.assertRaises(wake.Refused) as cm:
            wake.read_note(self.mem, rel)
        self.assertEqual(str(cm.exception), "note_not_in_memory")

    def test_a_fifo_in_the_notes_place_does_not_block_the_read(self):
        # every owner can write the memory folder: a FIFO swapped in between
        # the check and the open must not hang the supervisor's loop
        fifo = self.ep / "orc-n.md"
        os.mkfifo(fifo)
        self.refused(fifo, "note_not_in_memory")
        p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                            "import retry_rule\ntry:\n retry_rule._read_bounded(sys.argv[2], 'note')\n"
                            "except retry_rule.NoteError as e:\n print(e)", str(FSM), str(fifo)],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(p.stdout.strip(), "note_not_a_file", p.stderr)

    def test_the_event_text(self):
        sha = "a" * 64
        self.assertEqual(O.orc_note_text(3, 2, 123, sha), "slice 3 round 2 (pull request #123): orc wrote "
                         f"a note for you. Read /fsm/context/orc-notes/{sha}.md.")
        with self.assertRaises(ValueError):
            O.orc_note_text(3, 2, 123, "../x")
        self.assertEqual(epic.ORC_WAKE_LIMIT, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
