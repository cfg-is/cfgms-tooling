#!/usr/bin/env python3
"""Tests for metrics/slice_models.py. Run: python3 metrics/tests/test_slice_models.py"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

METRICS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(METRICS))
from slice_models import files_written, slice_rounds, summary  # noqa: E402

RUN = "epic-7-20270101T000000Z-abcdef"


def at(minute: int) -> str:
    return f"2027-01-01T00:{minute:02d}:00Z"


class FilesWritten(unittest.TestCase):
    def check(self, command, *files):
        self.assertEqual(files_written(command), set(files), command)

    def test_the_ways_agents_write(self):
        self.check("cat > pkg/a.go <<'E'\npackage a\nE", "pkg/a.go")
        self.check("cd /workspace/web; echo x >> src/b.ts", "web/src/b.ts")
        self.check("cd /workspace; cd docs; sed -i 's/a/b.c/' x.md y.md", "docs/x.md", "docs/y.md")
        self.check("sed -i -E 's/a;b/c/' pkg/a.go && go test ./pkg", "pkg/a.go")
        self.check("python3 - <<'E'\np='pkg/a.go'\ns=open(p).read()\nopen(p,'w').write(s)\nE", "pkg/a.go")
        self.check("python3 - <<'E'\ndef sub(p): open(p,'w').write('')\nsub('pkg/a.go')\nE", "pkg/a.go")
        self.check("git apply <<'E'\n--- a/pkg/a.go\n+++ b/pkg/a.go\nE", "pkg/a.go")
        self.check("cd /tmp/wt-s6 && cat > pkg/a.go <<'E'\nE", "pkg/a.go")

    def test_reads_notes_and_temp_files_are_no_writing(self):
        for command in ("cat pkg/a.go", "sed -n 1,9p pkg/a.go", "sed -n 1p a/b.go; grep -n -i x docs/c.md",
                        "sed -n 1,9p pkg/a.go | grep -i foo", "go test ./pkg/... > /tmp/out.txt 2>&1",
                        "cat > /memory/areas/x/state.md <<'E'\nE", "cd /memory; cat >> state.md <<'E'\nE",
                        "cat > /fsm/out/claim.md <<'E'\nE", "python3 -c \"print(open('pkg/a.go').read())\"", ""):
            self.check(command)


class Report(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runs, self.sessions = Path(tmp.name) / "runs", Path(tmp.name) / "sessions"
        self.run_state([("submitted", 1, 1, 10), ("review_findings", 1, 1, 12),
                        ("submitted", 1, 2, 20), ("merged", 1, 2, 25), ("submitted", 2, 1, 40)])
        self.main = self.sessions / "box" / "-workspace" / "s.jsonl"
        self.main.parent.mkdir(parents=True)
        (self.sessions / "box" / "meta.json").write_text(json.dumps({"run_id": RUN}))

    def run_state(self, events):
        folder = self.runs / RUN
        folder.mkdir(parents=True)
        rows = [{"type": "slice_transition", "event": e, "slice": s, "round": r, "ts": at(m)}
                for e, s, r, m in events]
        (folder / "state.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "{broken\n")

    @staticmethod
    def bash(call, minute, model, command):
        return {"type": "assistant", "timestamp": at(minute), "message": {"role": "assistant", "model": model, "content": [
            {"type": "tool_use", "id": call, "name": "Bash", "input": {"command": command}}]}}

    @staticmethod
    def spawn(call, minute, role, model, agent):
        return [{"type": "assistant", "timestamp": at(minute), "message": {
                    "role": "assistant", "model": "claude-opus-5-6", "content": [
                        {"type": "tool_use", "id": call, "name": "Agent",
                         "input": {"description": agent, "prompt": "x", "subagent_type": role}}]}},
                {"type": "user", "timestamp": at(minute), "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": call, "content": "ok"}]},
                 "toolUseResult": {"agentId": agent, "resolvedModel": model, "status": "completed"}}]

    def write(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def rounds(self):
        return {(r["slice"], r["round"]): r for r in slice_rounds(self.runs, self.sessions, None)}

    def test_writer_helpers_and_outcome_per_round(self):
        opus, sonnet = "claude-opus-5-6", "claude-sonnet-5-6"
        failed = {"type": "user", "timestamp": at(15), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "o3", "is_error": True, "content": "no"}]}}
        again = self.bash("o2", 14, None, "cat > pkg/own.go <<'E'\nE")  # the same call, stored without its model
        self.write(self.main, [
            *self.spawn("t1", 2, "developer", sonnet, "aaa"), *self.spawn("t2", 6, "security-engineer", opus, "bbb"),
            self.bash("o1", 8, opus, "sed -i s/a/b/ pkg/one.go"),
            self.bash("o2", 14, opus, "cat > pkg/own.go <<'E'\nE"), again,
            self.bash("o3", 15, opus, "cat > pkg/failed.go <<'E'\nE"), failed])
        helpers = self.main.parent / "s" / "subagents"
        self.write(helpers / "agent-aaa.jsonl", [
            self.bash("h1", 3, sonnet, "cat > pkg/one.go <<'E'\nE"),
            self.bash("h2", 4, sonnet, "cat > pkg/two.go <<'E'\nE"),
            self.bash("h3", 5, sonnet, "cat > pkg/two.go <<'E'\nE")])
        self.write(helpers / "agent-bbb.jsonl", [
            self.bash("r1", 7, opus, "sed -i s/a/b/ pkg/x.go pkg/y.go pkg/z.go")])
        got = self.rounds()
        first, second, third = got[1, 1], got[1, 2], got[2, 1]
        self.assertEqual(first["files"], {"helper:sonnet": 2, "owner:opus": 1})  # no reviewer
        self.assertEqual(first["writer"], "helper:sonnet")
        self.assertEqual(first["helpers"], {"developer:sonnet": 1, "security-engineer:opus": 1})
        self.assertEqual(first["outcomes"], ["review_failed"])
        self.assertEqual((second["files"], second["outcomes"]), ({"owner:opus": 1}, ["merged"]))
        self.assertEqual((third["writer"], third["outcomes"]), ("unknown", []))
        per = summary(list(got.values()))
        self.assertEqual(per["helper:sonnet"]["review_failed"], 1)
        self.assertEqual((per["owner:opus"]["rework"], per["owner:opus"]["merged"]), (1, 1))

    def test_command_line(self):
        self.write(self.main, [self.bash("o1", 8, "claude-opus-5-6", "sed -i s/a/b/ pkg/one.go")])
        base = [sys.executable, str(METRICS / "slice_models.py"), "--sessions-dir", str(self.sessions)]
        out = subprocess.run([*base, "--runs-dir", str(self.runs), "--json"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["by_writer"]["owner:opus"]["rounds"], 1)
        text = subprocess.run([*base, "--runs-dir", str(self.runs)], capture_output=True, text=True)
        self.assertIn("owner:opus", text.stdout)
        gone = subprocess.run([*base, "--runs-dir", str(self.runs / "none")], capture_output=True, text=True)
        self.assertEqual(gone.returncode, 2)


if __name__ == "__main__":
    unittest.main()
