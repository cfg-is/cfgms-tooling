"""
Shared by test-fsm-epic-ci-rerun.py and test-fsm-epic-ci-rerun-signals.py: an
epic run whose slice has a pull request with failed CI jobs. Two files, so that
each one ends well inside the time limit of the runner.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_epiclib import EpicCase, DONE, submit, write  # noqa: E402

MOD = "github.com/cfgis/cfgms"
JOB, GATE = "Windows Unit Tests (steward)", "Build Gate"
#: short limits for the tests (the supervisor reads them at start)
LIMITS = {"CFGMS_FSM_CI_RERUN_START_SECS": "600", "CFGMS_FSM_CI_RERUN_WAIT_SECS": "600",
          "CFGMS_FSM_CI_RERUN_SETTLE_SECS": "600", "CFGMS_FSM_CI_RERUN_FINISH_SECS": "600"}


def log_of(*tests, pkg="pkg/other"):
    """A plain `go test` log with failing tests in a package."""
    body = "".join(f"--- FAIL: {t} (0.10s)\n    x_test.go:9: Condition never satisfied\n" for t in tests)
    return f"ok  \t{MOD}/pkg/fine\t0.2s\n{body}FAIL\nFAIL\t{MOD}/{pkg}\t1.5s\n"


FAIL_REVIEW = "<!-- cfgms-acceptance-review -->\n## Acceptance Review \u2014 FAIL\n\nx\n"


class CiRerunCase(EpicCase):
    def mutate(self, fn):
        st = self.f.gh()
        fn(st)
        self.f.gh(st)

    def start(self, plan=None, env=None):
        self.f.plan({"owner": plan or [[write("src/a.go", "package src\n"), submit(1)], [DONE]]})
        self.skew = Path(self.f.root) / "ci-clock-skew"
        self.launch(env=dict(LIMITS, CFGMS_FSM_CI_RERUN_SKEW_FILE=str(self.skew), **(env or {})))
        pr = self.wait_pr(1)
        return pr, self.f.remote_head("feature/epic-900-slice-1")

    def fail_head(self, pr, head, log=None, files=("src/a.go",), extra_checks=(), run_status="completed",
                  first_job=601, rollup="FAILURE", attempt=1, comments=()):
        """The checks of `head` fail: one test job and the gate that needs it."""
        def fn(st):
            st.setdefault("check_runs", {})[head] = [
                {"id": first_job, "name": JOB, "conclusion": "failure", "run": 7001},
                {"id": first_job + 1, "name": GATE, "conclusion": "failure", "run": 7002}] + list(extra_checks)
            st.setdefault("job_logs", {})[str(first_job)] = log if log is not None else log_of("TestSlow")
            st["runs"] = {"7001": {"attempt": attempt, "status": run_status, "conclusion": "failure"},
                          "7002": {"attempt": attempt, "status": "completed", "conclusion": "failure"}}
            st["reruns"] = []
            st.setdefault("compare", {})[head] = list(files)
            for p in st["prs"]:
                if p["number"] == pr["number"]:
                    p.update(rollup=rollup, rollupOid=head)
                    p["comments"].extend(comments)
        self.mutate(fn)

    def end_rerun(self, pr, head, ok, log=None, new_job=611, rollup=None):
        """The rerun ends: the runs have a new attempt with new jobs."""
        def fn(st):
            for r in st["runs"].values():
                r["status"], r["conclusion"] = "completed", "success" if ok else "failure"
            conclusion = "success" if ok else "failure"
            st["check_runs"][head] = [
                {"id": new_job, "name": JOB, "conclusion": conclusion, "run": 7001},
                {"id": new_job + 1, "name": GATE, "conclusion": conclusion, "run": 7002}]
            if log is not None:
                st["job_logs"][str(new_job)] = log
            for p in st["prs"]:
                if p["number"] == pr["number"]:
                    p.update(rollup=rollup or ("SUCCESS" if ok else "FAILURE"), rollupOid=head)
        self.mutate(fn)

    def reruns(self):
        return self.f.gh().get("reruns", [])

    def wait_reruns(self, n=2):
        self.wait_for("the rerun request", lambda: len(self.reruns()) >= n)

    def notes(self):
        """The ci_rerun notes of the run, in order."""
        return [r["ci_rerun"] for r in self.recs("note") if isinstance(r.get("ci_rerun"), dict)]

    def phases(self):
        return [n["phase"] for n in self.notes()]

    def wait_phase(self, phase):
        return self.wait_for(f"ci_rerun phase {phase}", lambda: phase in self.phases())

    def woke_for_checks(self):
        return [r for r in self.recs("slice_transition") if r["to"] == "NEEDS_OWNER"]

    def settle(self, secs=1.0):
        """Several landing polls (0.2 s each) pass."""
        time.sleep(secs)

    def set_pr(self, number, **fields):
        def fn(st):
            for p in st["prs"]:
                if p["number"] == number:
                    p.update(fields)
        self.mutate(fn)

    def add_comment(self, number, body, author):
        def fn(st):
            for p in st["prs"]:
                if p["number"] == number:
                    p["comments"].append({"body": body, "author": {"login": author},
                                          "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                     time.gmtime(time.time() + 2))})
        self.mutate(fn)

    def reads(self, needle):
        """How many calls of gh so far had `needle` in an argument."""
        return sum(1 for r in self.f.records("gh") if any(needle in a for a in r["argv"]))

    def held_for_polls(self, needle, polls=4):
        """Wait until the supervisor has read `needle` `polls` more times:
        that many landing polls passed (an event, not a wait of some seconds)."""
        base = self.reads(needle)
        self.wait_for(f"{polls} polls", lambda: self.reads(needle) >= base + polls)

    def clock_forward(self, secs):
        """The limits of the rerun see `secs` more seconds (ci_now)."""
        self.skew.write_text(str(secs))

    def wake_events(self):
        return [r["event"] for r in self.recs("slice_transition") if r["to"] == "NEEDS_OWNER"]
