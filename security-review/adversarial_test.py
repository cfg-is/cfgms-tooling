#!/usr/bin/env python3
"""Tests for adversarial.py (Issue #5025): real files in a temporary sweep base."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adversarial  # noqa: E402
import approved_models  # noqa: E402
import schema  # noqa: E402

SWEEP = "2026-01-01T0000Z-abc"


def _write(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


class SweepFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name
        self.sweep = os.path.join(self.base, SWEEP)
        triage = os.path.join(self.sweep, "triage")
        _write(os.path.join(triage, "stories", "index.json"), {
            "03": {"slug": "gitsync", "item_id": "PVTI_a", "findings": ["F0007", "F0099"], "sweep_id": SWEEP},
            "28": {"slug": "relay", "item_id": "PVTI_b", "sweep_id": SWEEP},
            "30": {"slug": "nothing", "item_id": "PVTI_c", "findings": [], "sweep_id": SWEEP},
        })
        stories = os.path.join(triage, "stories")
        Path(stories, "28-relay.md").write_text(
            "## Summary\n\nThe relay keeps running after the admin session is revoked.\n")
        _write(os.path.join(triage, "tier-high.json"), [{
            "_id": "F0007", "file": "pkg/gitsync/syncer.go", "symbol": "importConfigs", "cwe": "CWE-59",
            "vuln_class": "link following", "evidence": "reads entries with os.ReadFile",
            "verification": {"entry_point": "TriggerSync", "attacker_input": "committed symlink",
                             "call_path": ["TriggerSync", "syncScope", "importConfigs"],
                             "citation": ["pkg/gitsync/syncer.go:405"]},
        }])
        _write(os.path.join(triage, "verdict-hc-3.json"), [{
            "_id": "F0007", "attacker": "repo committer", "severity_final": "high",
            "fix": "use os.OpenRoot", "evidence": "only IsDir is checked",
        }])
        self.addCleanup(self._tmp.cleanup)


class LookupTest(SweepFixture):
    def test_indexed_item_resolves_to_its_sweep_and_findings(self):
        entry = adversarial.lookup(self.base, "PVTI_a")
        self.assertEqual(entry["sweep_dir"], self.sweep)
        self.assertEqual(entry["story"], "03")
        self.assertEqual(entry["findings"], ["F0007", "F0099"])

    def test_unindexed_item_is_not_applicable(self):
        self.assertIsNone(adversarial.lookup(self.base, "PVTI_other"))

    def test_unreadable_index_is_skipped_not_fatal(self):
        bad = os.path.join(self.base, "other-sweep", "triage", "stories", "index.json")
        os.makedirs(os.path.dirname(bad))
        with open(bad, "w") as fh:
            fh.write("{not json")
        self.assertEqual(adversarial.lookup(self.base, "PVTI_a")["story"], "03")


class BuildStepTest(SweepFixture):
    def _step(self, diff="--- a\n+++ b\n"):
        detail = adversarial.load_finding_detail(self.sweep, ["F0007", "F0099"])
        return detail, adversarial.build_step(sweep_id="adv-pr1-abc", head_sha="a" * 40, pr="1", story="03",
                                              detail=detail, changed_files=["pkg/gitsync/syncer.go"], diff=diff)

    def test_missing_finding_ids_are_dropped(self):
        detail, _ = self._step()
        self.assertEqual([d["id"] for d in detail], ["F0007"])

    def test_step_is_a_valid_plan_step(self):
        _, step = self._step()
        self.assertEqual(schema.validate_plan_step(step), [])

    def test_prompt_carries_the_private_call_path_and_triage_detail(self):
        _, step = self._step()
        self.assertIn("TriggerSync -> syncScope -> importConfigs", step["description"])
        self.assertIn("repo committer", step["description"])
        self.assertIn("pkg/gitsync/syncer.go:405", step["description"])

    def test_one_hypothesis_per_weakness_plus_variant_and_regression(self):
        _, step = self._step()
        self.assertEqual([h["id"] for h in step["hypotheses"]], ["h1", "h-variant", "h-regression"])

    def test_large_diff_is_truncated(self):
        _, step = self._step(diff="x" * (adversarial.MAX_DIFF_CHARS + 500))
        self.assertIn("diff truncated", step["description"])
        self.assertLess(len(step["description"]), adversarial.MAX_DIFF_CHARS + 5000)

    def test_prepare_writes_only_inside_the_run_dir(self):
        run_dir = os.path.join(self.sweep, "adversarial", "pr-1", "adv-pr1-aaaa")
        os.makedirs(run_dir)
        diff = os.path.join(run_dir, "pr.diff")
        changed = os.path.join(run_dir, "changed-files.txt")
        Path(diff).write_text("diff")
        Path(changed).write_text("pkg/gitsync/syncer.go\n")
        before = set(Path(self.base).rglob("*"))
        rc = adversarial.main(["prepare", "--base", self.base, "--item", "PVTI_a", "--pr", "1", "--head", "a" * 40,
                               "--run-dir", run_dir, "--diff-file", diff, "--changed-files-file", changed])
        self.assertEqual(rc, 0)
        new = set(Path(self.base).rglob("*")) - before
        self.assertTrue(new)
        for p in new:
            self.assertTrue(str(p).startswith(run_dir), p)


class StoryTextFallbackTest(SweepFixture):
    """A story written from triage reasoning has no sweep finding; its own
    private story text is the weakness the review checks against."""

    def _prepare(self, item):
        run_dir = os.path.join(self.sweep, "adversarial", "pr-2", "adv-pr2-bbbb")
        os.makedirs(run_dir)
        diff = os.path.join(run_dir, "pr.diff")
        changed = os.path.join(run_dir, "changed-files.txt")
        Path(diff).write_text("diff")
        Path(changed).write_text("features/controller/transport/terminal_handler.go\n")
        rc = adversarial.main(["prepare", "--base", self.base, "--item", item, "--pr", "2", "--head", "b" * 40,
                               "--run-dir", run_dir, "--diff-file", diff, "--changed-files-file", changed])
        return rc, run_dir

    def test_story_text_becomes_the_weakness_block(self):
        detail = adversarial.load_story_detail(self.sweep, "28", "relay")
        self.assertEqual([d["id"] for d in detail], ["story-28"])
        step = adversarial.build_step(sweep_id="adv-pr2-bbbb", head_sha="b" * 40, pr="2", story="28",
                                      detail=detail, changed_files=["x.go"], diff="")
        self.assertEqual(schema.validate_plan_step(step), [])
        self.assertIn("keeps running after the admin session is revoked", step["description"])
        self.assertEqual([h["id"] for h in step["hypotheses"]], ["h1", "h-variant", "h-regression"])

    def test_prepare_uses_story_text_when_the_story_has_no_findings(self):
        rc, run_dir = self._prepare("PVTI_b")
        self.assertEqual(rc, 0)
        with open(os.path.join(run_dir, "plan", "step-001.json")) as fh:
            self.assertIn("admin session is revoked", json.load(fh)["description"])

    def test_no_findings_and_no_story_text_is_an_error(self):
        rc, _ = self._prepare("PVTI_c")
        self.assertEqual(rc, 1)

    def test_large_story_text_is_truncated(self):
        Path(self.sweep, "triage", "stories", "28-relay.md").write_text("y" * (adversarial.MAX_STORY_CHARS + 100))
        detail = adversarial.load_story_detail(self.sweep, "28", "relay")
        self.assertIn("story text truncated", detail[0]["story_text"])
        self.assertLess(len(detail[0]["story_text"]), adversarial.MAX_STORY_CHARS + 200)


class CollectTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def _run(self, n, findings):
        _write(os.path.join(self.run_dir, "lanes", f"adv-{n}", "step-001.findings.json"),
               {"step_id": "step-001", "findings": findings})

    def test_all_runs_clean_is_pass(self):
        for n in (1, 2, 3):
            self._run(n, [{"file": "a.go", "symbol": "F", "cwe": "CWE-20", "severity": "low"}])
        self.assertEqual(adversarial.collect(self.run_dir, 3)["status"], "pass")

    def test_union_deduplicates_across_runs(self):
        same = {"file": "a.go", "symbol": "F", "cwe": "CWE-59", "severity": "high"}
        self._run(1, [same])
        self._run(2, [same, {"file": "b.go", "symbol": "G", "cwe": "CWE-22", "severity": "medium"}])
        self._run(3, [])
        result = adversarial.collect(self.run_dir, 3)
        self.assertEqual(len(result["findings"]), 2)
        self.assertEqual(result["status"], "hold:2")

    def test_a_run_without_a_result_is_an_error_never_a_pass(self):
        self._run(1, [])
        self._run(2, [])
        self.assertTrue(adversarial.collect(self.run_dir, 3)["status"].startswith("error:"))

    def test_invalid_result_is_an_error(self):
        _write(os.path.join(self.run_dir, "lanes", "adv-1", "step-001.findings.json"), {"findings": "nope"})
        self.assertTrue(adversarial.collect(self.run_dir, 1)["status"].startswith("error:"))

    def test_collect_cli_writes_result_and_prints_status(self):
        self._run(1, [])
        self.assertEqual(adversarial.main(["collect", "--run-dir", self.run_dir, "--runs", "1"]), 0)
        with open(os.path.join(self.run_dir, "result.json")) as fh:
            self.assertEqual(json.load(fh)["status"], "pass")


class RelationAndBlockingTest(unittest.TestCase):
    """Issue #5100: relation is derived from the hypothesis id; the block rule
    holds on high/critical, or a medium residual/regression."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        _write(os.path.join(self.run_dir, "plan", "step-001.json"),
               {"hypotheses": [{"id": "h1"}, {"id": "h-variant"}, {"id": "h-regression"}]})

    def _collect(self, finding, **kw):
        _write(os.path.join(self.run_dir, "lanes", "adv-1", "step-001.findings.json"),
               {"step_id": "step-001", "findings": [dict({"file": "a.go", "symbol": "F", "cwe": "CWE-20"}, **finding)]})
        return adversarial.collect(self.run_dir, 1, **kw)

    def test_medium_variant_passes_and_is_deferred(self):
        r = self._collect({"severity": "medium", "hypothesis_id": "h-variant"})
        self.assertEqual(r["status"], "pass")
        self.assertEqual(len(r["deferred"]), 1)
        self.assertEqual(r["findings"][0]["relation"], "variant")

    def test_medium_residual_holds(self):
        r = self._collect({"severity": "medium", "hypothesis_id": "h1"})
        self.assertEqual(r["status"], "hold:1")
        self.assertEqual(r["deferred"], [])

    def test_medium_regression_holds(self):
        r = self._collect({"severity": "medium", "hypothesis_id": "h-regression"})
        self.assertEqual(r["status"], "hold:1")

    def test_high_variant_holds(self):
        self.assertEqual(self._collect({"severity": "high", "hypothesis_id": "h-variant"})["status"], "hold:1")

    def test_missing_or_unknown_hypothesis_holds_as_residual(self):
        r = self._collect({"severity": "medium"})
        self.assertEqual((r["status"], r["findings"][0]["relation"]), ("hold:1", "residual"))
        r = self._collect({"severity": "medium", "hypothesis_id": "h99"})
        self.assertEqual((r["status"], r["findings"][0]["relation"]), ("hold:1", "residual"))

    def test_medium_block_at_holds_a_variant(self):
        r = self._collect({"severity": "medium", "hypothesis_id": "h-variant"}, block_at="medium")
        self.assertEqual(r["status"], "hold:1")

    def test_unknown_block_at_is_an_error(self):
        with self.assertRaises(ValueError):
            self._collect({"severity": "low"}, block_at="low")

    def test_duplicate_keeps_stricter_relation_and_higher_severity(self):
        base = {"file": "a.go", "symbol": "F", "cwe": "CWE-20"}
        _write(os.path.join(self.run_dir, "lanes", "adv-1", "step-001.findings.json"), {"findings": [
            dict(base, severity="medium", hypothesis_id="h-variant")]})
        _write(os.path.join(self.run_dir, "lanes", "adv-2", "step-001.findings.json"), {"findings": [
            dict(base, severity="medium", hypothesis_id="h1")]})
        r = adversarial.collect(self.run_dir, 2)
        self.assertEqual(len(r["findings"]), 1)
        self.assertEqual(r["findings"][0]["relation"], "residual")
        self.assertEqual(r["status"], "hold:1")

    def test_result_records_mode_and_earlier_head(self):
        r = self._collect({"severity": "low"}, mode="rereview", earlier_head="e" * 40)
        self.assertEqual((r["mode"], r["earlier_head"]), ("rereview", "e" * 40))


class RereviewAndReuseTest(SweepFixture):
    def test_rereview_plan_carries_the_earlier_findings(self):
        detail = adversarial.load_finding_detail(self.sweep, ["F0007"])
        prior = [{"hypothesis_id": "h1", "severity": "high", "file": "pkg/x.go", "line": 9,
                  "symbol": "Sink", "vuln_class": "link following", "evidence": "still reads symlinks"}]
        step = adversarial.build_step(sweep_id="s", head_sha="b" * 40, pr="1", story="03", detail=detail,
                                      changed_files=[], diff="", prior_findings=prior, earlier_head="a" * 40)
        self.assertIn("FOCUSED RE-REVIEW", step["description"])
        self.assertIn("pkg/x.go:9", step["description"])
        self.assertIn("still reads symlinks", step["description"])
        self.assertEqual(schema.validate_plan_step(step), [])
        first = adversarial.build_step(sweep_id="s", head_sha="b" * 40, pr="1", story="03", detail=detail,
                                       changed_files=[], diff="")
        self.assertNotIn("FOCUSED RE-REVIEW", first["description"])

    def _store(self, pr_dir, head, fp, status, released=False):
        adversarial.record_fingerprint(pr_dir, head, fp)
        run = os.path.join(pr_dir, f"adv-pr1-{head[:12]}")
        _write(os.path.join(run, "result.json"), {"status": status, "findings": []})
        if released:
            _write(os.path.join(run, "released.json"), {})

    def test_same_fingerprint_reuses_result_and_release(self):
        pr_dir = os.path.join(self.sweep, "adversarial", "pr-1")
        self._store(pr_dir, "a" * 40, "fp1", "hold:1", released=True)
        run = os.path.join(pr_dir, "adv-pr1-" + "b" * 12)
        reuse = adversarial.find_reusable(pr_dir, "1", "b" * 40, "fp1")
        adversarial.apply_reuse(run, reuse, "fp1")
        with open(os.path.join(run, "result.json")) as fh:
            result = json.load(fh)
        self.assertEqual(result["status"], "hold:1")
        self.assertEqual(result["carried_over"]["from_head"], "a" * 40)
        self.assertTrue(os.path.exists(os.path.join(run, "released.json")))

    def test_changed_fingerprint_or_error_result_is_not_reused(self):
        pr_dir = os.path.join(self.sweep, "adversarial", "pr-1")
        self._store(pr_dir, "a" * 40, "fp1", "pass")
        self._store(pr_dir, "c" * 40, "fp3", "error:prepare")
        self.assertIsNone(adversarial.find_reusable(pr_dir, "1", "b" * 40, "fp2"))
        self.assertIsNone(adversarial.find_reusable(pr_dir, "1", "b" * 40, "fp3"))
        self.assertIsNone(adversarial.find_reusable(pr_dir, "1", "b" * 40, ""))

    def test_rereview_source_is_an_earlier_held_head_only(self):
        pr_dir = os.path.join(self.sweep, "adversarial", "pr-1")
        self.assertIsNone(adversarial.find_rereview_source(pr_dir, "1", "b" * 40))
        self._store(pr_dir, "a" * 40, "fp1", "pass")
        self.assertIsNone(adversarial.find_rereview_source(pr_dir, "1", "b" * 40))
        self._store(pr_dir, "c" * 40, "fp2", "hold:2")
        self.assertEqual(adversarial.find_rereview_source(pr_dir, "1", "b" * 40)["head"], "c" * 40)
        self.assertIsNone(adversarial.find_rereview_source(pr_dir, "1", "c" * 40))


class DefaultModel(unittest.TestCase):
    def test_the_default_is_deepseek_flash_and_on_the_list(self):
        self.assertEqual(adversarial.DEFAULT_MODEL, "deepseek-v4.1-flash:cloud")
        self.assertIsNone(approved_models.refusal(adversarial.HARNESS, adversarial.DEFAULT_MODEL))

    def test_harness_prints_the_pair_when_allowed(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = adversarial.main(["harness"])
        self.assertEqual((rc, buf.getvalue()), (0, "opencode_agent\tdeepseek-v4.1-flash:cloud\n"))

    def test_harness_refuses_a_default_off_the_list(self):
        saved = adversarial.DEFAULT_MODEL
        try:
            for bad in ("glm-5.3:cloud", "glm-5.3-flash", "GLM-5.3-flash:cloud", "glm-5.3-flash:cloud ",
                        "glm-5.3-flash:cloud,glm-5.3:cloud"):
                adversarial.DEFAULT_MODEL = bad
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = adversarial.main(["harness"])
                self.assertEqual((rc, out.getvalue()), (2, ""), bad)
                self.assertIn("MODEL_NOT_APPROVED", err.getvalue())
            adversarial.DEFAULT_MODEL = "glm-5.3-flash:cloud"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(adversarial.main(["harness"]), 0)
        finally:
            adversarial.DEFAULT_MODEL = saved


if __name__ == "__main__":
    unittest.main()
