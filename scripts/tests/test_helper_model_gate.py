#!/usr/bin/env python3
"""Tests for scripts/helper_model_gate.py (PreToolUse(Agent) helper-model gate).

Run: python3 .claude/tooling/scripts/tests/test_helper_model_gate.py
Each case runs the real script as a hook process.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GATE = Path(__file__).resolve().parents[1] / "helper_model_gate.py"
BRIEF = "Build the parser and its tests.\nReturn a commit."
CLASS = "Build it.\nopus-class: crypto -- key wrap review\nReturn a commit."
AFTER = "Build it.\nopus-after: parser-helper -- Sonnet broke the grammar twice\nReturn a commit."


class GateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        agents = root / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "judge.md").write_text("---\nname: judge\nmodel: opus\n---\nbody\n")
        (agents / "pr-reviewer.md").write_text("---\nname: pr-reviewer\nmodel: sonnet\n---\n")
        (agents / "developer.md").write_text('---\nname: developer\nmodel: "Opus"\n---\n')
        (agents / "custom-opus.md").write_text("---\nname: custom-opus\nmodel: opus  # pinned\n---\n")
        (agents / "free.md").write_text("---\nname: free\n---\nmodel: opus\n")
        cls.project = str(root)
        cls.transcript = root / "session.jsonl"
        rows = []
        for tid, desc, model, aid, status in (
            ("t1", "parser-helper", "claude-sonnet-5-5", "a111", "completed"),
            ("t2", "opus-helper", "claude-opus-5-5", "a222", "completed"),
            ("t3", "Fix the parser grammar", "claude-sonnet-5-5", "a333", "completed"),
            ("t4", "slow background job", "claude-sonnet-5-5", "a444", "async_launched"),
            ("t5", "finished background job", "claude-sonnet-5-5", "a555", "async_launched"),
        ):
            rows.append({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": tid, "name": "Agent",
                 "input": {"description": desc, "prompt": "x"}}]}})
            rows.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "content": "ok"}]},
                "toolUseResult": {"agentId": aid, "resolvedModel": model,
                                  "status": status}})
        rows.append({"type": "queue-operation", "content":
                     "<task-notification>\n<task-id>a555</task-id>\n<status>completed</status>"})
        cls.transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_gate(self, stdin, auto="true", sub="sonnet", transcript=True):
        env = {k: v for k, v in os.environ.items()
               if k not in ("CFGMS_AUTONOMOUS", "CLAUDE_CODE_SUBAGENT_MODEL")}
        env["CLAUDE_PROJECT_DIR"] = self.project
        if auto:
            env["CFGMS_AUTONOMOUS"] = auto
        if sub:
            env["CLAUDE_CODE_SUBAGENT_MODEL"] = sub
        if not isinstance(stdin, str):
            stdin = json.dumps(stdin)
        return subprocess.run([sys.executable, str(GATE)], input=stdin, env=env,
                              capture_output=True, text=True)

    def call(self, model="", st="general-purpose", prompt=BRIEF, **kw):
        ti = {"description": "d", "prompt": prompt}
        if st:
            ti["subagent_type"] = st
        if model:
            ti["model"] = model
        return self.run_gate({"tool_input": ti, "transcript_path": str(self.transcript)}, **kw)

    def test_plain_opus_refused_and_message_names_form(self):
        r = self.call("opus")
        self.assertEqual(r.returncode, 2)
        self.assertIn("opus-class:", r.stderr)
        self.assertIn("opus-after:", r.stderr)

    def test_full_opus_id_and_missing_type_refused(self):
        self.assertEqual(self.call("claude-opus-5-5").returncode, 2)
        self.assertEqual(self.call("Opus", st="").returncode, 2)

    def test_old_model_reason_line_no_longer_accepted(self):
        old = "Build.\nModel reason: the grammar rewrite failed twice on Sonnet"
        self.assertEqual(self.call("opus", prompt=old).returncode, 2)

    def test_bad_class_refused(self):
        for line in ("opus-class: speed -- faster", "opus-class: crypto", "opus-class: crypto --",
                     "opus-class:  -- x", "  opus-class: crypto -- indented is no line"):
            r = self.call("opus", prompt="Build.\n" + line)
            self.assertEqual(r.returncode, 2, line)

    def test_each_class_accepted(self):
        for c in ("authorization", "trust", "crypto", "concurrency"):
            r = self.call("opus", prompt=f"Build.\nopus-class: {c} -- reason here")
            self.assertEqual(r.returncode, 0, c)

    def test_large_needs_ten_different_files_in_the_brief(self):
        def brief(names):
            return "Build.\nopus-class: large -- one rename\n" + "\n".join(f"- `{n}`" for n in names)

        ten = [f"pkg/a/f{i}.go" for i in range(9)] + ["docs/x.md"]
        self.assertEqual(self.call("opus", prompt=brief(ten)).returncode, 0)
        self.assertEqual(self.call("opus", prompt=brief("/workspace/" + n for n in ten)).returncode, 0)
        r = self.call("opus", prompt=brief(ten[:9]))
        self.assertEqual(r.returncode, 2)
        self.assertIn("names 9", r.stderr)
        # the same file again, in both spellings, and words that are no path do not count
        same = ten[:9] + ten[:3] + ["/workspace/" + ten[0], "main.go", "pkg/a/", "and/or", "v1.2/3"]
        self.assertEqual(self.call("opus", prompt=brief(same)).returncode, 2)

    def test_opus_after_accepted_for_real_sonnet_helper_by_name_and_id(self):
        self.assertEqual(self.call("opus", prompt=AFTER).returncode, 0)
        by_id = "Build.\nopus-after: a111 -- Sonnet failed the tests"
        self.assertEqual(self.call("opus", prompt=by_id).returncode, 0)

    def test_opus_after_by_quoted_multi_word_description(self):
        q = 'Build.\nopus-after: "Fix the parser grammar" -- Sonnet left it red'
        self.assertEqual(self.call("opus", prompt=q).returncode, 0)
        unquoted = "Build.\nopus-after: Fix the parser grammar -- Sonnet left it red"
        self.assertEqual(self.call("opus", prompt=unquoted).returncode, 2)
        wrong = 'Build.\nopus-after: "Fix the other grammar" -- failed'
        r = self.call("opus", prompt=wrong)
        self.assertEqual(r.returncode, 2)
        self.assertIn("agentId", r.stderr)
        self.assertIn("double quotes", r.stderr)

    def test_opus_after_refused_while_helper_still_running(self):
        run = 'Build.\nopus-after: "slow background job" -- failed'
        r = self.call("opus", prompt=run)
        self.assertEqual(r.returncode, 2)
        self.assertIn("still running", r.stderr)
        self.assertEqual(self.call("opus", prompt="Build.\nopus-after: a444 -- x").returncode, 2)

    def test_opus_after_accepted_once_background_helper_finished(self):
        done = 'Build.\nopus-after: "finished background job" -- failed'
        self.assertEqual(self.call("opus", prompt=done).returncode, 0)

    def test_opus_after_refused_for_unknown_or_opus_helper(self):
        ghost = "Build.\nopus-after: ghost -- Sonnet failed"
        self.assertEqual(self.call("opus", prompt=ghost).returncode, 2)
        was_opus = "Build.\nopus-after: opus-helper -- it failed"
        self.assertEqual(self.call("opus", prompt=was_opus).returncode, 2)

    def test_opus_after_unverified_when_transcript_unreadable(self):
        ti = {"model": "opus", "prompt": AFTER, "subagent_type": "general-purpose"}
        r = self.run_gate({"tool_input": ti, "transcript_path": "/nonexistent/x.jsonl"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.run_gate({"tool_input": ti}).returncode, 0)

    def test_unnamed_model_runs_on_sonnet_or_is_refused(self):
        self.assertEqual(self.call("").returncode, 0)
        self.assertEqual(self.call("inherit").returncode, 0)
        r = self.call("", sub="")
        self.assertEqual(r.returncode, 2)
        self.assertIn("model: sonnet", r.stderr)
        self.assertEqual(self.call("", sub="opus").returncode, 2)
        self.assertEqual(self.call("inherit", sub="").returncode, 2)

    def test_sonnet_and_haiku_pass(self):
        self.assertEqual(self.call("sonnet").returncode, 0)
        self.assertEqual(self.call("haiku", sub="").returncode, 0)

    def test_pinned_agents_untouched(self):
        self.assertEqual(self.call("", st="judge", sub="").returncode, 0)
        self.assertEqual(self.call("", st="pr-reviewer", sub="").returncode, 0)
        self.assertEqual(self.call("sonnet", st="pr-reviewer").returncode, 0)
        self.assertEqual(self.call("opus", st="fork").returncode, 0)

    def test_pinned_agent_with_explicit_opus_is_gated(self):
        self.assertEqual(self.call("opus", st="pr-reviewer").returncode, 2)
        self.assertEqual(self.call("opus", st="pr-reviewer", prompt=CLASS).returncode, 0)

    def test_explicit_opus_on_opus_pinned_agent_passes_without_reason(self):
        for st in ("judge", "developer", "custom-opus"):  # read from the definition, quoted or not
            self.assertEqual(self.call("opus", st=st, sub="").returncode, 0, st)
            self.assertEqual(self.call("claude-opus-5-5", st=st).returncode, 0, st)

    def test_opus_pin_does_not_open_other_agents(self):
        self.assertEqual(self.call("opus", st="pr-reviewer").returncode, 2)
        self.assertEqual(self.call("opus", st="free").returncode, 2)
        self.assertEqual(self.call("opus", st="general-purpose").returncode, 2)

    def test_unreadable_definition_allows(self):
        d = Path(self.project) / ".claude" / "agents" / "locked.md"
        d.write_text("---\nmodel: sonnet\n---\n")
        d.chmod(0)
        try:
            if os.access(d, os.R_OK):
                self.skipTest("running as a user that ignores file modes")  # justified: root
            self.assertEqual(self.call("opus", st="locked").returncode, 0)
        finally:
            d.chmod(0o644)

    def test_agent_without_pin_is_gated(self):
        self.assertEqual(self.call("opus", st="free").returncode, 2)
        self.assertEqual(self.call("opus", st="../agents/judge").returncode, 2)

    def test_not_autonomous_not_gated(self):
        self.assertEqual(self.call("opus", auto="").returncode, 0)

    def test_malformed_input_fails_safe(self):
        for bad in ("", '{"tool_input": {"model": "opus"', '["opus"]', '{"tool_input": "opus"}',
                    '{"tool_input": {"model": ["opus"], "prompt": 5}}', "null", "\x00"):
            self.assertEqual(self.run_gate(bad).returncode, 0, bad)

    def test_opus_with_non_string_prompt_is_refused_not_crashed(self):
        bad = {"tool_input": {"model": "opus", "prompt": ["opus-class: crypto -- x"]}}
        self.assertEqual(self.run_gate(bad).returncode, 2)

    def test_unparseable_transcript_lines_do_not_crash_the_gate(self):
        broken = Path(self.tmp.name) / "broken.jsonl"
        broken.write_text('"Agent" "agentId" not json\n')
        ti = {"model": "opus", "prompt": CLASS, "subagent_type": "general-purpose"}
        self.assertEqual(self.run_gate({"tool_input": ti, "transcript_path": str(broken)}).returncode, 0)

    def test_class_form_with_extra_text_accepted(self):
        self.assertEqual(self.call("opus", prompt=CLASS).returncode, 0)


if __name__ == "__main__":
    unittest.main()
