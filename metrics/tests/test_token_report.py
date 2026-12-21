#!/usr/bin/env python3
"""Tests for the transcript token/cost reporter.

Run: python3 -m unittest discover -s .claude/tooling/metrics/tests -t .

The two tests that matter most are test_duplicate_request_ids_counted_once and
the cache-TTL pair: both failure modes produce a report that looks plausible
while being wrong, which is worse than an obvious crash.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from token_report import (  # noqa: E402
    CACHE_READ_MULT,
    Bucket,
    ParseStats,
    Pricing,
    read_carry_cost_est,
    SessionMeta,
    TranscriptRef,
    build_parser,
    call_to_fact,
    collect,
    compute_cost,
    correlate_cycle_manifest,
    extract_agent_spawns,
    helper_report,
    group_key,
    parse_transcript,
    story_cost_report,
    totals,
    split_cache_write,
)


def ref_for(path: Path, project: str = "proj") -> TranscriptRef:
    """Classify a standalone temp file as a top-level session transcript."""
    return TranscriptRef.classify(path, path.parent, project)


PRICING = Pricing.load()
JULY = datetime(2026, 7, 24, tzinfo=timezone.utc)


def usage(
    inp: int = 0, w5: int | None = None, w1h: int | None = None, read: int = 0, out: int = 0
) -> dict:
    body: dict = {
        "input_tokens": inp,
        "cache_read_input_tokens": read,
        "output_tokens": out,
    }
    if w5 is not None or w1h is not None:
        body["cache_creation_input_tokens"] = (w5 or 0) + (w1h or 0)
        body["cache_creation"] = {
            "ephemeral_5m_input_tokens": w5 or 0,
            "ephemeral_1h_input_tokens": w1h or 0,
        }
    return body


def assistant_row(request_id: str, model: str = "claude-opus-4-8", **kwargs) -> str:
    row = {
        "type": "assistant",
        "requestId": request_id,
        "timestamp": "2026-07-24T23:24:42.285Z",
        "sessionId": "s1",
        "gitBranch": kwargs.pop("branch", "develop"),
        "cwd": "/workspace",
        "isSidechain": kwargs.pop("sidechain", False),
        "message": {"model": model, "usage": kwargs.pop("usage", usage(inp=10, out=20))},
    }
    row.update(kwargs)
    return json.dumps(row)


class TestCacheWriteSplit(unittest.TestCase):
    def test_reads_per_ttl_split(self):
        self.assertEqual(split_cache_write(usage(w5=100, w1h=900)), (100, 900))

    def test_falls_back_to_flat_field_as_5m(self):
        # No per-TTL breakdown: attribute to the cheaper bucket so a missing
        # split can only understate, never inflate.
        self.assertEqual(split_cache_write({"cache_creation_input_tokens": 500}), (500, 0))

    def test_missing_entirely_is_zero(self):
        self.assertEqual(split_cache_write({}), (0, 0))


class TestCost(unittest.TestCase):
    def test_one_hour_cache_write_costs_more_than_five_minute(self):
        """The bug this guards: assuming 1.25x when the pipeline writes at 2x."""
        opus_in = 5.0
        cost_5m = compute_cost(PRICING, "claude-opus-4-8", usage(w5=1_000_000), JULY, None)
        cost_1h = compute_cost(PRICING, "claude-opus-4-8", usage(w1h=1_000_000), JULY, None)
        self.assertAlmostEqual(cost_5m, opus_in * 1.25)
        self.assertAlmostEqual(cost_1h, opus_in * 2.0)
        self.assertGreater(cost_1h, cost_5m)

    def test_cache_read_is_a_tenth_of_input(self):
        read = compute_cost(PRICING, "claude-opus-4-8", usage(read=1_000_000), JULY, None)
        fresh = compute_cost(PRICING, "claude-opus-4-8", usage(inp=1_000_000), JULY, None)
        self.assertAlmostEqual(read, fresh * 0.1)

    def test_output_rate_applied(self):
        self.assertAlmostEqual(
            compute_cost(PRICING, "claude-opus-4-8", usage(out=1_000_000), JULY, None), 25.0
        )

    def test_fast_mode_bills_at_premium(self):
        standard = compute_cost(PRICING, "claude-opus-5", usage(out=1_000_000), JULY, "standard")
        fast = compute_cost(PRICING, "claude-opus-5", usage(out=1_000_000), JULY, "fast")
        self.assertAlmostEqual(standard, 25.0)
        self.assertAlmostEqual(fast, 50.0)

    def test_unknown_model_is_unpriced_not_guessed(self):
        pricing = Pricing.load()
        self.assertIsNone(compute_cost(pricing, "claude-future-9", usage(out=1000), JULY, None))
        self.assertIn("claude-future-9", pricing.unpriced)

    def test_exact_name_not_shorter_prefix(self):
        self.assertEqual(PRICING.rates("claude-sonnet-4-6", JULY, None), (3.0, 15.0))
        # 5-5 and 5-6 must not fall back to the opus-5 entry (5/25).
        self.assertEqual(PRICING.rates("claude-opus-5-5", JULY, None), (4.0, 20.0))
        self.assertEqual(PRICING.rates("claude-opus-5-6", JULY, None), (4.0, 20.0))
        self.assertEqual(PRICING.rates("claude-opus-5", JULY, None), (5.0, 25.0))

    def test_unknown_version_is_unpriced_and_warned(self):
        pricing = Pricing.load()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(pricing.rates("claude-opus-5-9", JULY, None))
            self.assertIsNone(pricing.rates("claude-opus-5-9", JULY, None))
        self.assertIn("claude-opus-5-9", pricing.unpriced)
        self.assertEqual(err.getvalue().count("claude-opus-5-9"), 1)

    def test_date_and_bracket_suffixes_resolve(self):
        for name in ("claude-opus-5-5-20261201", "claude-opus-5-5[1m]", "claude-opus-5-5-20261201[1m]"):
            self.assertEqual(PRICING.rates(name, JULY, None), (4.0, 20.0), name)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(Pricing.load().rates("claude-opus-5-5-beta", JULY, None))

    def test_cache_read_multiplier_is_per_model(self):
        for model, mult in (
            ("claude-opus-5-5", 0.05),
            ("claude-sonnet-5-6", 0.05),
            ("claude-fable-5-2", 0.025),
            ("claude-fable-5-1", 0.025),
            ("claude-opus-5", 0.1),
            ("claude-haiku-4-5", 0.1),
        ):
            read = compute_cost(PRICING, model, usage(read=1_000_000), JULY, None)
            fresh = compute_cost(PRICING, model, usage(inp=1_000_000), JULY, None)
            self.assertAlmostEqual(read, fresh * mult, msg=model)

    def test_haiku_long_prompt_tier(self):
        # Prompt = input + cache reads + cache writes; tier is over 100,000.
        at = compute_cost(PRICING, "claude-haiku-5-5", usage(inp=60_000, read=40_000, out=1000), JULY, None)
        over = compute_cost(PRICING, "claude-haiku-5-5", usage(inp=60_000, read=40_001, out=1000), JULY, None)
        self.assertAlmostEqual(at, (60_000 * 0.10 + 40_000 * 0.10 * 0.1 + 1000 * 0.50) / 1e6)
        self.assertAlmostEqual(over, (60_000 * 0.50 + 40_001 * 0.50 * 0.1 + 1000 * 2.50) / 1e6)
        written = compute_cost(PRICING, "claude-haiku-5-5", usage(inp=1, w5=100_000), JULY, None)
        self.assertAlmostEqual(written, (0.50 + 100_000 * 0.50 * 1.25) / 1e6)


class TestParsing(unittest.TestCase):
    def _write(self, lines: list[str]) -> Path:
        tmp = Path(tempfile.mkdtemp()) / "sess-abc.jsonl"
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return tmp

    def test_duplicate_request_ids_counted_once(self):
        """One API call written across three content-block rows bills once."""
        body = usage(inp=100, w1h=1000, read=2000, out=50)
        path = self._write([assistant_row("req_1", usage=body) for _ in range(3)])
        stats = ParseStats()
        calls, _ = parse_transcript(ref_for(path), Pricing.load(), stats)
        self.assertEqual(len(calls), 1)
        self.assertEqual(stats.duplicate_rows, 2)
        self.assertEqual(calls[0].output_tokens, 50)

    def test_distinct_request_ids_all_counted(self):
        path = self._write([assistant_row(f"req_{i}") for i in range(4)])
        calls, _ = parse_transcript(ref_for(path), Pricing.load(), ParseStats())
        self.assertEqual(len(calls), 4)

    def test_rows_without_request_id_are_kept_and_flagged(self):
        row = json.loads(assistant_row("req_x"))
        del row["requestId"]
        path = self._write([json.dumps(row), json.dumps(row)])
        stats = ParseStats()
        calls, _ = parse_transcript(ref_for(path), Pricing.load(), stats)
        # Kept (billable usage is never silently dropped) and surfaced.
        self.assertEqual(len(calls), 2)
        self.assertEqual(stats.rows_without_request_id, 2)

    def test_synthetic_rows_excluded(self):
        path = self._write([assistant_row("req_1", model="<synthetic>")])
        stats = ParseStats()
        calls, _ = parse_transcript(ref_for(path), Pricing.load(), stats)
        self.assertEqual(calls, [])
        self.assertEqual(stats.synthetic_rows, 1)

    def test_unparseable_line_counted_not_fatal(self):
        path = self._write(['{"usage": broken', assistant_row("req_1")])
        stats = ParseStats()
        calls, _ = parse_transcript(ref_for(path), Pricing.load(), stats)
        self.assertEqual(len(calls), 1)
        self.assertEqual(stats.bad_lines, 1)

    def test_sidechain_flag_preserved(self):
        path = self._write(
            [assistant_row("req_1", sidechain=True), assistant_row("req_2", sidechain=False)]
        )
        calls, _ = parse_transcript(ref_for(path), Pricing.load(), ParseStats())
        self.assertEqual([c.is_sidechain for c in calls], [True, False])


class TestSegmentAttribution(unittest.TestCase):
    def test_agent_name_wins(self):
        meta = SessionMeta(agent_name="PO", commands=["po"], branch="feature/story-42-x")
        self.assertEqual(meta.segment(), "PO")

    def test_slash_command_used_when_unnamed(self):
        self.assertEqual(SessionMeta(commands=["pr-review"]).segment(), "/pr-review")

    def test_story_branch_used_when_no_command(self):
        self.assertEqual(
            SessionMeta(branch="feature/story-3027-token-telemetry").segment(), "story-3027"
        )

    def test_falls_back_to_unknown(self):
        self.assertEqual(SessionMeta().segment(), "unknown")

    def test_command_extracted_from_transcript(self):
        tmp = Path(tempfile.mkdtemp()) / "s.jsonl"
        tmp.write_text(
            json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": "<command-name>/po</command-name>"},
                    "gitBranch": "develop",
                }
            )
            + "\n"
            + assistant_row("req_1")
            + "\n",
            encoding="utf-8",
        )
        _, meta = parse_transcript(ref_for(tmp), Pricing.load(), ParseStats())
        self.assertEqual(meta.segment(), "/po")


class TestNestedTranscripts(unittest.TestCase):
    """Subagent and workflow transcripts live under <session>/subagents/.

    A top-level-only glob silently reports zero subagent spend, which on the
    real corpus hid every planning and reviewer call.
    """

    def _corpus(self) -> Path:
        root = Path(tempfile.mkdtemp())
        project = root / "-workspace"
        (project / "sess1" / "subagents" / "workflows" / "wf_abc").mkdir(parents=True)
        (project / "sess1.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": "<command-name>/po</command-name>"},
                }
            )
            + "\n"
            + assistant_row("req_main")
            + "\n",
            encoding="utf-8",
        )
        (project / "sess1" / "subagents" / "sub1.jsonl").write_text(
            assistant_row("req_sub") + "\n", encoding="utf-8"
        )
        (project / "sess1" / "subagents" / "workflows" / "wf_abc" / "w1.jsonl").write_text(
            assistant_row("req_wf") + "\n", encoding="utf-8"
        )
        return root

    def test_nested_transcripts_are_discovered(self):
        calls, stats = collect([self._corpus()], Pricing.load(), None, None)
        self.assertEqual(stats.files, 3)
        self.assertEqual(len(calls), 3)

    def test_agent_kind_classified(self):
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        kinds = sorted(call.agent_kind for call, _ in calls)
        self.assertEqual(kinds, ["main", "subagent", "workflow"])

    def test_nested_spend_rolls_up_to_parent_session_and_segment(self):
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        self.assertEqual({call.session for call, _ in calls}, {"sess1"})
        # The subagent's own transcript has no slash command; it must inherit
        # the parent's segment rather than falling into "unknown".
        self.assertEqual({segment for _, segment in calls}, {"/po"})

    def test_workflow_id_captured(self):
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        workflows = {call.workflow for call, _ in calls if call.workflow}
        self.assertEqual(workflows, {"wf_abc"})


class TestBuiltinCommandFiltering(unittest.TestCase):
    def test_builtin_command_does_not_become_the_segment(self):
        """A session opening with /clear is not a '/clear session'."""
        meta = SessionMeta(commands=["clear", "model", "po"])
        self.assertEqual(meta.segment(), "/po")

    def test_only_builtins_falls_through_to_branch(self):
        meta = SessionMeta(commands=["clear"], branch="feature/story-3027-telemetry")
        self.assertEqual(meta.segment(), "story-3027")


class TestBucket(unittest.TestCase):
    def test_cache_hit_rate_excludes_output(self):
        bucket = Bucket()
        path = Path(tempfile.mkdtemp()) / "s.jsonl"
        path.write_text(
            assistant_row("req_1", usage=usage(inp=100, w1h=100, read=800, out=9999)) + "\n",
            encoding="utf-8",
        )
        calls, _ = parse_transcript(ref_for(path), Pricing.load(), ParseStats())
        bucket.add(calls[0])
        self.assertAlmostEqual(bucket.cache_hit_rate, 0.8)

    def test_unpriced_calls_tracked_separately(self):
        path = Path(tempfile.mkdtemp()) / "s.jsonl"
        path.write_text(assistant_row("req_1", model="claude-future-9") + "\n", encoding="utf-8")
        calls, _ = parse_transcript(ref_for(path), Pricing.load(), ParseStats())
        bucket = Bucket()
        bucket.add(calls[0])
        self.assertEqual(bucket.unpriced_calls, 1)
        self.assertEqual(bucket.cost_usd, 0.0)
        self.assertGreater(bucket.total_tokens, 0)


class TestTotals(unittest.TestCase):
    """Agent containers stamp this into /tmp/agent-result.json on exit."""

    def _calls(self):
        path = Path(tempfile.mkdtemp()) / "s.jsonl"
        path.write_text(
            assistant_row("req_1", usage=usage(inp=10, w1h=1000, read=5000, out=20))
            + "\n"
            + assistant_row("req_2", model="claude-haiku-4-5", usage=usage(out=100))
            + "\n",
            encoding="utf-8",
        )
        calls, _ = parse_transcript(ref_for(path), Pricing.load(), ParseStats())
        return [(call, "story-3028") for call in calls]

    def test_aggregates_every_component(self):
        result = totals(self._calls())
        self.assertEqual(result["calls"], 2)
        self.assertEqual(result["input_tokens"], 10)
        self.assertEqual(result["cache_write_1h"], 1000)
        self.assertEqual(result["cache_read"], 5000)
        self.assertEqual(result["output_tokens"], 120)
        self.assertGreater(result["cost_usd"], 0)

    def test_reports_model_mix_and_span(self):
        result = totals(self._calls())
        self.assertEqual(set(result["models"]), {"claude-opus-4-8", "claude-haiku-4-5"})
        self.assertIsNotNone(result["first_call"])
        self.assertIsNotNone(result["last_call"])

    def test_is_json_serializable(self):
        # Written straight into the run manifest, so it must round-trip.
        json.loads(json.dumps(totals(self._calls())))

    def test_empty_input_does_not_crash(self):
        result = totals([])
        self.assertEqual(result["calls"], 0)
        self.assertEqual(result["cost_usd"], 0)
        self.assertIsNone(result["first_call"])


class TestCollect(unittest.TestCase):
    def test_walks_project_directories(self):
        root = Path(tempfile.mkdtemp())
        project = root / "-home-jrdn-git-cfg-is-cfgms"
        project.mkdir()
        (project / "a.jsonl").write_text(assistant_row("req_1") + "\n", encoding="utf-8")
        (project / "b.jsonl").write_text(assistant_row("req_2") + "\n", encoding="utf-8")
        calls, stats = collect([root], Pricing.load(), None, None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(stats.files, 2)
        self.assertTrue(all(c.project == "-home-jrdn-git-cfg-is-cfgms" for c, _ in calls))

    def test_project_filter(self):
        root = Path(tempfile.mkdtemp())
        for name in ("proj-a", "proj-b"):
            directory = root / name
            directory.mkdir()
            (directory / "s.jsonl").write_text(assistant_row("req_1") + "\n", encoding="utf-8")
        calls, _ = collect([root], Pricing.load(), None, ["proj-a"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0].project, "proj-a")


class TestRoleAttribution(unittest.TestCase):
    """Every fact record carries a role, sourced from transcript data (Issue #3054).

    Confirmed empirically against a real transcript tree before writing this
    code (per the issue's own Implementation Notes -- "do not let an
    implementer guess a field name"): `attributionAgent` carries the exact
    subagent_type ("acceptance-checker", "developer", ...) on every row of an
    Agent/Task-spawned nested transcript; a Skill that forks into its own
    agent carries `attributionSkill` instead (the same field already read
    into `call.skill`) with no `attributionAgent` at all. Both were observed
    on real transcripts from this repo's own pipeline runs.
    """

    def _corpus(self) -> Path:
        root = Path(tempfile.mkdtemp())
        project = root / "-workspace"
        (project / "sess1" / "subagents" / "workflows" / "wf_abc").mkdir(parents=True)
        (project / "sess1.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": "<command-name>/po</command-name>"},
                }
            )
            + "\n"
            + assistant_row("req_main")
            + "\n",
            encoding="utf-8",
        )
        # Agent/Task spawn: attributionAgent carries the role verbatim.
        (project / "sess1" / "subagents" / "sub_role.jsonl").write_text(
            assistant_row("req_sub_role", attributionAgent="acceptance-checker") + "\n",
            encoding="utf-8",
        )
        # Skill fork: attributionAgent absent, attributionSkill carries it instead.
        (project / "sess1" / "subagents" / "sub_skill.jsonl").write_text(
            assistant_row("req_sub_skill", attributionSkill="doc-review") + "\n",
            encoding="utf-8",
        )
        # Nested with neither field -- the genuine "cannot be determined" case.
        (project / "sess1" / "subagents" / "sub_bare.jsonl").write_text(
            assistant_row("req_sub_bare") + "\n", encoding="utf-8"
        )
        # Workflow-nested lens, same attributionAgent mechanism.
        (project / "sess1" / "subagents" / "workflows" / "wf_abc" / "w1.jsonl").write_text(
            assistant_row("req_wf", attributionAgent="security-engineer") + "\n",
            encoding="utf-8",
        )
        return root

    def test_agent_spawn_role_is_the_subagent_type(self):
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        by_req = {c.request_id: c for c, _ in calls}
        self.assertEqual(by_req["req_sub_role"].role, "acceptance-checker")

    def test_skill_fork_role_falls_back_to_attribution_skill(self):
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        by_req = {c.request_id: c for c, _ in calls}
        self.assertEqual(by_req["req_sub_skill"].role, "doc-review")

    def test_workflow_nested_lens_role(self):
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        by_req = {c.request_id: c for c, _ in calls}
        self.assertEqual(by_req["req_wf"].role, "security-engineer")

    def test_main_loop_role_is_main_not_unknown(self):
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        by_req = {c.request_id: c for c, _ in calls}
        self.assertEqual(by_req["req_main"].role, "main")

    def test_undeterminable_nested_role_is_unknown_not_dropped(self):
        # AC4: never silently dropped, never merged into a neighbouring role.
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        by_req = {c.request_id: c for c, _ in calls}
        self.assertIn("req_sub_bare", by_req)
        self.assertEqual(by_req["req_sub_bare"].role, "unknown")

    def test_group_by_role_covers_a_full_tree(self):
        # AC5: a transcript tree containing main, subagent, and workflow-agent
        # calls, sliced by role in one pass.
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        roles = sorted({group_key(call, segment, "role") for call, segment in calls})
        self.assertEqual(
            roles, ["acceptance-checker", "doc-review", "main", "security-engineer", "unknown"]
        )

    def test_role_is_in_the_fact_record(self):
        calls, _ = collect([self._corpus()], Pricing.load(), None, None)
        by_req = {c.request_id: c for c, _ in calls}
        fact = call_to_fact(by_req["req_sub_role"], "some-segment")
        self.assertEqual(fact["role"], "acceptance-checker")

    def test_role_is_a_valid_group_by_choice(self):
        parser = build_parser()
        args = parser.parse_args(["--group-by", "role"])
        self.assertEqual(args.group_by, "role")


class TestCycleManifestCorrelation(unittest.TestCase):
    """Bucketing a cycle's measured calls into its recorded step boundaries.

    The core claim under test (Issue #3053): every dollar attributed to a step
    comes from parse_transcript's per-message usage accounting, never from a
    step's own self-reported count -- the story exists because self-reporting
    understated real cost by 31.5x on a real cycle.
    """

    def _corpus(self, session: str = "cycle-session") -> Path:
        # A session is identified by its transcript's FILE NAME (see
        # TranscriptRef.classify), not by any `sessionId` field inside a row --
        # so the "different session" fixture below must live in its own file.
        root = Path(tempfile.mkdtemp())
        project = root / "-workspace"
        project.mkdir()
        rows = "\n".join(
            [
                # Before any step boundary -> unattributed.
                assistant_row("req_pre", timestamp="2026-07-28T10:00:00.000Z"),
                # Falls in step 0 [10:01, 10:05).
                assistant_row("req_s0a", timestamp="2026-07-28T10:01:00.000Z"),
                assistant_row("req_s0b", timestamp="2026-07-28T10:03:00.000Z"),
                # Falls in step 1 [10:05, end).
                assistant_row("req_s1a", timestamp="2026-07-28T10:06:00.000Z"),
            ]
        )
        (project / f"{session}.jsonl").write_text(rows + "\n", encoding="utf-8")
        # A different session, in its own transcript file, inside the same
        # project directory -- must never be counted for this cycle.
        (project / "other-session.jsonl").write_text(
            assistant_row("req_other", timestamp="2026-07-28T10:02:00.000Z") + "\n",
            encoding="utf-8",
        )
        return root

    def _manifest(self, tmp_path: Path, session: str = "cycle-session") -> Path:
        manifest = {
            "cycle_id": "cycle-test",
            "mode": "cron",
            "session": session,
            "host": "test-host",
            "start": "2026-07-28T09:59:00Z",
            "end": "2026-07-28T10:10:00Z",
            "steps": [
                {"ts": "2026-07-28T10:01:00Z", "subcommand": "dispatch", "args": "3060"},
                {"ts": "2026-07-28T10:05:00Z", "subcommand": "enqueue", "args": "3061 3053"},
            ],
            "leases": [],
            "containers": [],
        }
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return path

    def test_calls_bucket_into_the_right_step(self):
        root = self._corpus()
        manifest_path = self._manifest(root)
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        result = json.loads(manifest_path.read_text())
        self.assertEqual(result["steps"][0]["calls"], 2)  # req_s0a, req_s0b
        self.assertEqual(result["steps"][1]["calls"], 1)  # req_s1a

    def test_calls_before_first_boundary_are_unattributed(self):
        root = self._corpus()
        manifest_path = self._manifest(root)
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        result = json.loads(manifest_path.read_text())
        self.assertEqual(result["unattributed"]["calls"], 1)  # req_pre

    def test_other_sessions_never_counted(self):
        root = self._corpus()
        manifest_path = self._manifest(root)
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        result = json.loads(manifest_path.read_text())
        total_calls = (
            result["steps"][0]["calls"] + result["steps"][1]["calls"] + result["unattributed"]["calls"]
        )
        self.assertEqual(total_calls, 4)  # req_pre + 2 in step0 + 1 in step1, never req_other/req_other2

    def test_step_and_unattributed_cost_sums_to_cycle_cost(self):
        root = self._corpus()
        manifest_path = self._manifest(root)
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        result = json.loads(manifest_path.read_text())
        summed = (
            result["steps"][0]["cost_usd"] + result["steps"][1]["cost_usd"] + result["unattributed"]["cost_usd"]
        )
        # Each bucket rounds independently, so the sum of rounded buckets can
        # drift from the once-rounded cycle total by a unit in the last
        # decimal place -- that's float rounding, not a mis-attributed call.
        self.assertAlmostEqual(summed, result["cycle_cost_usd"], places=3)
        self.assertGreater(result["cycle_cost_usd"], 0)

    def test_cost_is_measured_not_self_reported(self):
        # The whole point of this story: a step's cost_usd comes from real
        # per-message usage accounting on the transcript, not from any field
        # an agent wrote into the manifest itself. Assert the input manifest
        # carried no cost data at all, and the output carries real numbers
        # derived purely from the fixture transcript's usage tokens.
        root = self._corpus()
        manifest_path = self._manifest(root)
        before = json.loads(manifest_path.read_text())
        self.assertNotIn("cost_usd", before["steps"][0])
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        after = json.loads(manifest_path.read_text())
        self.assertIn("cost_usd", after["steps"][0])
        self.assertIn("total_tokens", after["steps"][0])
        self.assertGreater(after["steps"][0]["total_tokens"], 0)

    def test_missing_session_skips_without_writing(self):
        root = self._corpus()
        manifest_path = self._manifest(root, session="")
        # No "session" recorded (e.g. a cycle started outside Claude Code) --
        # correlation must decline rather than guess, and must not touch the
        # file (a human can still read the raw steps by hand).
        manifest = json.loads(manifest_path.read_text())
        manifest["session"] = None
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        before_mtime = manifest_path.stat().st_mtime_ns
        call_count, note = correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        self.assertEqual(call_count, 0)
        self.assertIn("no session", note)
        self.assertEqual(manifest_path.stat().st_mtime_ns, before_mtime)

    def test_malformed_manifest_raises_for_caller_to_handle(self):
        root = self._corpus()
        path = root / "bad-manifest.json"
        path.write_text("{not valid json", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            correlate_cycle_manifest(path, [root], Pricing.load())

    def test_incomplete_cycle_manifest_still_correlates(self):
        # AC4: a cycle that fails partway leaves a manifest describing how far
        # it got. Correlation must not require "end" to be set.
        root = self._corpus()
        manifest_path = self._manifest(root)
        manifest = json.loads(manifest_path.read_text())
        manifest["end"] = None
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        result = json.loads(manifest_path.read_text())
        self.assertIsNotNone(result["cycle_cost_usd"])


def agent_spawn_rows(
    tool_use_id: str,
    role: str,
    agent_id: str,
    ts: str,
    description: str = "do the thing",
    tool: str = "Agent",
    model: str = "claude-sonnet-5",
) -> list[str]:
    """The two transcript rows Claude Code writes for one nested agent spawn."""
    use_input = {"description": description, "subagent_type": role}
    if tool == "Skill":
        use_input = {"skill": role, "args": description}
    return [
        json.dumps({
            "type": "assistant",
            "timestamp": ts,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": tool_use_id, "name": tool, "input": use_input}
                ],
            },
        }),
        json.dumps({
            "type": "user",
            "timestamp": ts,
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": tool_use_id, "content": "launched"}
                ],
            },
            "toolUseResult": {
                "agentId": agent_id,
                "description": description,
                "resolvedModel": model,
                "status": "async_launched",
                "commandName": role,
            },
        }),
    ]


class TestNestedAgentSpawns(unittest.TestCase):
    """AC1: the manifest records nested agents spawned, with their roles.

    A cron cycle's nested agents (Tech Lead, BA, pin-refresh-runner,
    pipeline-sweep-runner, reviewers) are spawned by the orchestrator's own
    tool calls, so no helper script sees that boundary -- but the transcript
    records both the role (`subagent_type`) and the agentId naming the nested
    transcript, which is what makes the role's cost measurable rather than
    narrated.
    """

    def _corpus(self, session: str = "cycle-session") -> Path:
        root = Path(tempfile.mkdtemp())
        project = root / "-workspace"
        project.mkdir()
        rows = [
            assistant_row("req_main", timestamp="2026-07-28T10:01:00.000Z"),
            *agent_spawn_rows(
                "toolu_tl", "techlead", "aaa111", "2026-07-28T10:02:00.000Z",
                description="Draft tech notes for 3053",
            ),
            *agent_spawn_rows(
                "toolu_ba", "business-analyst", "bbb222", "2026-07-28T10:06:00.000Z",
                description="Groom the backlog",
            ),
        ]
        (project / f"{session}.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")

        nested = project / session / "subagents"
        nested.mkdir(parents=True)
        (nested / "agent-aaa111.jsonl").write_text(
            assistant_row(
                "req_tl", timestamp="2026-07-28T10:02:30.000Z", usage=usage(inp=5000, out=900)
            )
            + "\n",
            encoding="utf-8",
        )
        (nested / "agent-bbb222.jsonl").write_text(
            assistant_row(
                "req_ba", timestamp="2026-07-28T10:06:30.000Z", usage=usage(inp=1000, out=100)
            )
            + "\n",
            encoding="utf-8",
        )
        return root

    def _manifest(self, root: Path, **overrides) -> Path:
        manifest = {
            "cycle_id": "cycle-test",
            "mode": "cron",
            "session": "cycle-session",
            "host": "test-host",
            "start": "2026-07-28T10:00:00Z",
            "end": "2026-07-28T10:10:00Z",
            "steps": [
                {"ts": "2026-07-28T10:01:00Z", "subcommand": "preflight", "args": ""},
                {"ts": "2026-07-28T10:05:00Z", "subcommand": "state", "args": ""},
            ],
            "leases": [],
            "containers": [],
            "agents": [],
        }
        manifest.update(overrides)
        path = root / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return path

    def test_extract_reads_role_and_agent_id(self):
        root = self._corpus()
        spawns = extract_agent_spawns(root / "-workspace" / "cycle-session.jsonl")
        self.assertEqual(
            [(s["role"], s["agent_id"]) for s in spawns],
            [("techlead", "aaa111"), ("business-analyst", "bbb222")],
        )

    def test_skill_fork_records_the_skill_as_the_role(self):
        root = Path(tempfile.mkdtemp())
        path = root / "s.jsonl"
        path.write_text(
            "\n".join(
                agent_spawn_rows(
                    "toolu_sk", "pipeline-sweep", "ccc333", "2026-07-28T10:02:00.000Z",
                    tool="Skill",
                )
            )
            + "\n",
            encoding="utf-8",
        )
        spawns = extract_agent_spawns(path)
        self.assertEqual([(s["tool"], s["role"]) for s in spawns], [("Skill", "pipeline-sweep")])

    def test_inline_tool_call_is_not_a_spawn(self):
        # A Skill that ran inline (no agentId in its result) never became a
        # nested agent and must not appear as one.
        root = Path(tempfile.mkdtemp())
        path = root / "s.jsonl"
        rows = agent_spawn_rows(
            "toolu_inline", "story-start", "unused", "2026-07-28T10:02:00.000Z", tool="Skill"
        )
        result_row = json.loads(rows[1])
        result_row["toolUseResult"] = {"success": True, "commandName": "story-start"}
        path.write_text(rows[0] + "\n" + json.dumps(result_row) + "\n", encoding="utf-8")
        self.assertEqual(extract_agent_spawns(path), [])

    def test_manifest_records_agents_with_roles_and_measured_cost(self):
        root = self._corpus()
        manifest_path = self._manifest(root)
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        result = json.loads(manifest_path.read_text())
        roles = [a["role"] for a in result["agents"]]
        self.assertEqual(roles, ["techlead", "business-analyst"])
        techlead = result["agents"][0]
        self.assertEqual(techlead["agent_id"], "aaa111")
        self.assertEqual(techlead["model"], "claude-sonnet-5")
        self.assertEqual(techlead["calls"], 1)
        # Measured from the nested transcript's own usage rows: the Tech Lead
        # fixture spends 5x the BA's input tokens, so its cost must be larger.
        self.assertGreater(techlead["cost_usd"], result["agents"][1]["cost_usd"])

    def test_agent_is_attributed_to_the_step_that_spawned_it(self):
        root = self._corpus()
        manifest_path = self._manifest(root)
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        result = json.loads(manifest_path.read_text())
        # 10:02 falls in step 0 [10:01, 10:05); 10:06 falls in step 1.
        self.assertEqual([a["step"] for a in result["agents"]], [0, 1])

    def test_spawns_outside_the_cycle_window_are_excluded(self):
        # One long-lived session can run several cycles back to back; each
        # cycle must claim only the agents it actually spawned.
        root = self._corpus()
        manifest_path = self._manifest(
            root, start="2026-07-28T10:04:00Z", end="2026-07-28T10:10:00Z",
            steps=[{"ts": "2026-07-28T10:05:00Z", "subcommand": "state", "args": ""}],
        )
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        result = json.loads(manifest_path.read_text())
        self.assertEqual([a["role"] for a in result["agents"]], ["business-analyst"])

    def test_nested_agent_cost_rolls_into_the_cycle_total(self):
        root = self._corpus()
        manifest_path = self._manifest(root)
        correlate_cycle_manifest(manifest_path, [root], Pricing.load())
        result = json.loads(manifest_path.read_text())
        agent_cost = sum(a["cost_usd"] for a in result["agents"])
        self.assertGreater(agent_cost, 0)
        self.assertGreaterEqual(result["cycle_cost_usd"], agent_cost)


class TestStoryCostReport(unittest.TestCase):
    """Cost per story: dev vs fix-round vs review (Issue #3055).

    The join is issue number (or branch-parsed story number) from meta.json
    (Issue #3051), written host-side at launch -- never self-reported. Cost
    itself is always computed fresh from the container's own persisted
    transcript, the same measured accounting every other report in this tool
    uses, even when agent-result.json already carries a pre-baked number.
    """

    def _container(
        self,
        sessions_base: Path,
        name: str,
        mode: str,
        issue=None,
        pr=None,
        branch="",
        started_at="2026-07-28T10:00:00Z",
        usage_tokens: int | None = 1000,
        write_transcript: bool = True,
    ) -> Path:
        container_dir = sessions_base / name
        container_dir.mkdir(parents=True)
        meta = {"container": name, "mode": mode, "issue": issue, "pr": pr, "branch": branch, "started_at": started_at}
        (container_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        # agent-result.json deliberately claims an absurd, wrong cost -- the
        # report must never trust it; only the transcript's own measured
        # usage may produce a dollar figure.
        (container_dir / "agent-result.json").write_text(
            json.dumps({"mode": mode, "usage": {"cost_usd": 99999.0}}), encoding="utf-8"
        )
        if write_transcript:
            workspace = container_dir / "-workspace"
            workspace.mkdir()
            (workspace / "sess.jsonl").write_text(
                assistant_row("req_1", usage=usage(inp=usage_tokens, out=usage_tokens)) + "\n",
                encoding="utf-8",
            )
        return container_dir

    def test_dev_fix_review_sum_into_separate_buckets(self):
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-42", "issue", issue=42)
        self._container(sessions, "cfg-agent-pr-fix-42", "fix-pr", issue=42, pr=100)
        self._container(sessions, "cfg-agent-review-pr-42", "review", issue=42, pr=100)
        stories = story_cost_report(sessions, Pricing.load())
        self.assertEqual(len(stories), 1)
        story = stories[0]
        self.assertEqual(story["story"], 42)
        self.assertEqual(story["pr"], 100)
        self.assertGreater(story["dev_cost_usd"], 0)
        self.assertGreater(story["fix_cost_usd"], 0)
        self.assertGreater(story["review_cost_usd"], 0)
        self.assertAlmostEqual(
            story["total_cost_usd"],
            story["dev_cost_usd"] + story["fix_cost_usd"] + story["review_cost_usd"],
            places=4,
        )

    def test_cost_is_measured_not_taken_from_agent_result(self):
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-7", "issue", issue=7)
        stories = story_cost_report(sessions, Pricing.load())
        # agent-result.json claimed cost_usd=99999.0; the real transcript's
        # usage is tiny by comparison.
        self.assertLess(stories[0]["dev_cost_usd"], 100.0)
        self.assertGreater(stories[0]["dev_cost_usd"], 0.0)

    def test_story_resolved_from_branch_when_issue_field_absent(self):
        sessions = Path(tempfile.mkdtemp())
        self._container(
            sessions, "cfg-agent-branch-x", "branch", issue=None, branch="feature/story-88-x"
        )
        stories = story_cost_report(sessions, Pricing.load())
        self.assertEqual(stories[0]["story"], 88)

    def test_multiple_fix_rounds_counted_and_summed(self):
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-pr-fix-9-a", "fix-pr", issue=9, pr=200)
        self._container(sessions, "cfg-agent-pr-fix-9-b", "fix-pr", issue=9, pr=200)
        self._container(sessions, "cfg-agent-resolve-conflict-9", "resolve-conflict", issue=9, pr=200)
        stories = story_cost_report(sessions, Pricing.load())
        self.assertEqual(stories[0]["fix_rounds"], 3)

    def test_missing_dev_container_is_flagged_partial(self):
        # AC4: the largest cost component is silently missing, not zero.
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-review-pr-5", "review", issue=5, pr=50)
        stories = story_cost_report(sessions, Pricing.load())
        self.assertTrue(stories[0]["partial"])
        self.assertEqual(stories[0]["dev_cost_usd"], 0.0)

    def test_dev_container_present_is_not_flagged_partial_for_that_reason(self):
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-6", "issue", issue=6)
        stories = story_cost_report(sessions, Pricing.load())
        self.assertFalse(stories[0]["partial"])

    def test_session_dir_with_no_transcript_is_flagged_partial(self):
        # meta.json exists (a launch was recorded) but the transcript was
        # never captured -- a crash before persistence, or a pruned session.
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-11", "issue", issue=11, write_transcript=False)
        stories = story_cost_report(sessions, Pricing.load())
        self.assertTrue(stories[0]["partial"])
        self.assertEqual(stories[0]["dev_cost_usd"], 0.0)

    def test_unresolvable_story_is_grouped_by_container_and_flagged_partial(self):
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-interactive-scratch", "branch", issue=None, branch="")
        stories = story_cost_report(sessions, Pricing.load())
        self.assertEqual(len(stories), 1)
        self.assertIsNone(stories[0]["story"])
        self.assertTrue(stories[0]["partial"])

    def test_since_filters_by_launch_time(self):
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-old", "issue", issue=1, started_at="2020-01-01T00:00:00Z")
        self._container(sessions, "cfg-agent-new", "issue", issue=2, started_at="2026-07-28T00:00:00Z")
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        stories = story_cost_report(sessions, Pricing.load(), since=since)
        self.assertEqual({s["story"] for s in stories}, {2})

    def test_excludes_field_names_cron_orchestration(self):
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-3", "issue", issue=3)
        stories = story_cost_report(sessions, Pricing.load())
        self.assertIn("cron-orchestration-share", stories[0]["excludes"])

    def test_missing_sessions_dir_returns_empty_not_an_error(self):
        stories = story_cost_report(Path("/nonexistent/path"), Pricing.load())
        self.assertEqual(stories, [])

    def test_sorted_by_total_cost_descending(self):
        sessions = Path(tempfile.mkdtemp())
        self._container(sessions, "cfg-agent-small", "issue", issue=1, usage_tokens=10)
        self._container(sessions, "cfg-agent-big", "issue", issue=2, usage_tokens=100000)
        stories = story_cost_report(sessions, Pricing.load())
        self.assertEqual(stories[0]["story"], 2)
        self.assertEqual(stories[1]["story"], 1)

    def test_cli_flags_exist(self):
        parser = build_parser()
        args = parser.parse_args(["--story-report", "--sessions-dir", "/tmp/x"])
        self.assertTrue(args.story_report)
        self.assertEqual(str(args.sessions_dir), "/tmp/x")




class TestReadCarryCostEstimate(unittest.TestCase):
    """A Read's real price is its size times the calls that follow it.

    A tool result stays in the conversation and is re-sent as cache-read input on
    every later call in the session, so the same read costs far more early in a
    long session than late in a short one. That is invisible per-call, and it is
    the largest single component of dev-agent spend.

    Every factor here is exact except the token count of the read itself
    (transcripts record the text, not a per-tool token count) — which is why the
    figure is labelled `_est` wherever it surfaces.
    """

    def _tree(self, rows: list[str]) -> Path:
        root = Path(tempfile.mkdtemp())
        (root / "sess.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
        return root

    @staticmethod
    def _read_use(tool_id: str) -> str:
        return json.dumps({
            "type": "assistant",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": tool_id, "name": "Read",
                 "input": {"file_path": "/workspace/big.go"}}]},
        })

    @staticmethod
    def _read_result(tool_id: str, text: str) -> str:
        return json.dumps({
            "type": "user",
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": text}]},
        })

    @staticmethod
    def _call(request_id: str, model: str = "claude-opus-5") -> str:
        return json.dumps({
            "type": "assistant", "requestId": request_id,
            "timestamp": "2026-08-07T10:00:00Z",
            "message": {"model": model, "usage": {
                "input_tokens": 1, "cache_read_input_tokens": 0, "output_tokens": 1}},
        })

    def test_carry_equals_tokens_times_following_call_rates(self):
        # 3700 chars / 3.7 = 1000 tokens. The result lands after call 1, so it is
        # carried by calls 2 and 3 — two opus-5 cache reads, nothing else.
        text = "x" * 3700
        root = self._tree([
            self._call("req_1"),
            self._read_use("toolu_1"),
            self._read_result("toolu_1", text),
            self._call("req_2"),
            self._call("req_3"),
        ])
        carry, reads = read_carry_cost_est([root], Pricing.load())
        self.assertEqual(reads, 1)
        opus_input = 5.0  # pricing.json, claude-opus-5
        expected = 1000 * 2 * (opus_input * CACHE_READ_MULT / 1_000_000)
        self.assertAlmostEqual(carry, expected, places=10)

    def test_a_read_on_the_last_call_carries_nothing(self):
        # Nothing follows it, so it is billed once as part of that call and never
        # re-read. Charging for it here would inflate every short session.
        root = self._tree([
            self._call("req_1"),
            self._read_use("toolu_1"),
            self._read_result("toolu_1", "y" * 3700),
        ])
        carry, reads = read_carry_cost_est([root], Pricing.load())
        self.assertEqual(reads, 1)
        self.assertEqual(carry, 0.0)

    def test_each_following_call_is_priced_at_its_own_model_rate(self):
        # A transcript can mix models (a sonnet subagent under an opus parent) and
        # they differ several-fold, so one blended rate would be wrong. sonnet-4-6
        # input is 3.0, opus-5 is 5.0.
        root = self._tree([
            self._call("req_1"),
            self._read_use("toolu_1"),
            self._read_result("toolu_1", "z" * 3700),
            self._call("req_2", model="claude-sonnet-4-6"),
            self._call("req_3", model="claude-opus-5"),
        ])
        carry, _ = read_carry_cost_est([root], Pricing.load())
        expected = 1000 * ((3.0 + 5.0) * CACHE_READ_MULT / 1_000_000)
        self.assertAlmostEqual(carry, expected, places=10)

    def test_non_read_tool_results_are_not_counted(self):
        # The figure is specifically about Read. Bash output carries too, but is
        # reported separately; conflating them would misdirect the fix.
        bash_use = json.dumps({
            "type": "assistant",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_b", "name": "Bash",
                 "input": {"command": "ls"}}]},
        })
        root = self._tree([
            self._call("req_1"),
            bash_use,
            self._read_result("toolu_b", "q" * 3700),
            self._call("req_2"),
        ])
        carry, reads = read_carry_cost_est([root], Pricing.load())
        self.assertEqual((carry, reads), (0.0, 0))

    def test_transcript_with_no_reads_is_skipped_cheaply(self):
        root = self._tree([self._call("req_1"), self._call("req_2")])
        self.assertEqual(read_carry_cost_est([root], Pricing.load()), (0.0, 0))

    def test_malformed_and_missing_input_never_raises(self):
        root = Path(tempfile.mkdtemp())
        (root / "broken.jsonl").write_text("not json\n{}\n", encoding="utf-8")
        (root / "empty.jsonl").write_text("", encoding="utf-8")
        carry, reads = read_carry_cost_est([root, Path("/nonexistent-path")], Pricing.load())
        self.assertEqual((carry, reads), (0.0, 0))

    def test_unpriced_model_contributes_zero_not_a_crash(self):
        # Consistent with the rest of the tool: an unpriced model's tokens are
        # counted, its dollars are never guessed.
        root = self._tree([
            self._call("req_1"),
            self._read_use("toolu_1"),
            self._read_result("toolu_1", "w" * 3700),
            self._call("req_2", model="some-local-model:27b"),
        ])
        carry, reads = read_carry_cost_est([root], Pricing.load())
        self.assertEqual(reads, 1)
        self.assertEqual(carry, 0.0)


class HelperReportTest(unittest.TestCase):
    """Helpers per model and the redo rate come from the transcripts."""

    def _spawn(self, n, model, prompt, aid):
        return [
            json.dumps({"type": "assistant", "timestamp": "2026-12-21T10:00:00Z", "message": {
                "role": "assistant", "content": [{"type": "tool_use", "id": n, "name": "Agent",
                "input": {"description": "h" + n, "subagent_type": "general-purpose",
                          "model": model, "prompt": prompt}}]}}),
            json.dumps({"type": "user", "timestamp": "2026-12-21T10:00:01Z", "message": {
                "role": "user", "content": [{"type": "tool_result", "tool_use_id": n,
                                              "content": "ok"}]},
                "toolUseResult": {"agentId": aid, "resolvedModel": "claude-" + model + "-5-5"}}),
        ]

    def test_counts_per_model_and_redo_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            rows = (
                self._spawn("1", "sonnet", "a", "a1")
                + self._spawn("2", "sonnet", "b", "a2")
                + self._spawn("3", "opus", "x\nopus-after: h1 -- failed", "a3")
                + self._spawn("4", "opus", "x\nopus-class: crypto -- kdf", "a4")
                + self._spawn("5", "opus", "no reason line", "a5")
            )
            (proj / "s.jsonl").write_text("\n".join(rows) + "\n")
            rep = helper_report([Path(tmp)], None)
        self.assertEqual(rep["helpers_per_model"], {"sonnet": 2, "opus": 3})
        self.assertEqual(rep["opus_by_reason"], {"after": 1, "class": 1, "no-reason": 1})
        self.assertEqual(rep["sonnet_redos"], 1)
        self.assertEqual(rep["redo_rate"], 0.5)

    def test_report_holds_no_prompt_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            (proj / "s.jsonl").write_text(
                "\n".join(self._spawn("1", "sonnet", "SECRET-BRIEF", "a1")) + "\n")
            self.assertNotIn("SECRET-BRIEF", json.dumps(helper_report([Path(tmp)], None)))


if __name__ == "__main__":
    unittest.main()
