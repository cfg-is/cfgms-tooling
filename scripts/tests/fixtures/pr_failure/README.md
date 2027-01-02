# Fixtures for test-pr-failure.py

Recorded GitHub answers for `scripts/pr_failure.py` (`po-act.sh pr-failure`).
They were read from the cfg-is/cfgms REST API on 2026-12-08. The tests serve
them with `fake_gh.py`, so no test calls GitHub.

## Layout

- One folder per case. A file name is the endpoint key (`fake_gh.endpoint_key`)
  of the `gh api` call that it answers.
- `logs/` holds the job logs. All cases share it.

## The cases

| Folder | PR, head | What failed |
|---|---|---|
| `pr6844/` | 6844, `e7dbd75` | `unit-tests-api` panicked (nil `*AutomationRunStore` in `grantFireStarter.endRun`). This was a race on develop, later fixed by cfgms #6839 / #6856. `unit-tests` failed as its aggregate. |
| `pr6876/` | 6876, `383a7d8` | The Windows controller leg failed `TestDispatcher_PinnedPrivilegeLookupFailure_IsRetriedNotEnded` (cfgms #6878). PR 6875 failed in the same way. `Build Gate` failed as its aggregate. |
| `pr6870/` | 6870, `6e2697d` (an older head, so the test uses `--head`) | The macOS `cmd/steward` shard 3 job hit `panic: test timed out after 6m0s` with no test running long (cfgms #6872). |
| `pr6883/` | 6883, `c9ee766` (an older head, `--head`; run 48056032739) | `unit-tests-rest` failed `TestGrantLifecycle_ResendNeverRevivesOrStretchesTheGrant` on `database is locked (5) (SQLITE_BUSY)`. PRs 6887 and 6888 failed the same test, and PR 6882 failed another test of the same file (`grant_lifecycle_test.go`). Re-runs of those PR jobs passed later. A Windows `controller/api` leg failed too. |
| `green6875/` | 6875, `015bff6` | No failed check. |

## How the fixtures were made

1. Each JSON answer was saved by `fake_gh.py` in record mode
   (`FAKE_GH_RECORD=1`, with `FAKE_GH_REAL` set to the real `gh`) while
   `pr_failure.py` ran. Then each answer was cut down to the fields that
   `pr_failure.py` reads.
2. The head check runs of 6876, 6870 and 6883 (the latest list, the one the
   command reads for the head) are the failed first attempt. By the time of
   recording, those jobs had been run again and had passed. So the records
   were read with `filter=all`, and each later re-run record of a failed check
   was removed. What remains is what the orchestrator saw while the PR was
   red. The check runs of the other open PRs are unchanged `filter=all`
   answers, which is what the command reads for them.
3. Each log was read with
   `gh api repos/cfg-is/cfgms/actions/jobs/<id>/logs --allow-escape-sequences`.
   The log keeps its real lines (git stores the CRLF line ends of the Windows
   logs as LF; a test covers CRLF input). Only lines far from a failure
   line (`--- FAIL`, `panic:`, `FAIL <pkg>`, `##[error]`, a cross mark,
   `SHARD_BUDGET`) were removed: the logs keep 15 lines before and 60 lines
   after each failure line, and the first and last 15 lines.
4. The commit statuses (`commits/<sha>/status`), the pull request commits
   (`pulls/<n>/commits`) and the merge bases (`compare/<a>...<b>`) were read on
   2027-01-02 and cut down to the fields that `pr_failure.py` reads. The
   statuses are those of that day, not of the day when the PR was red.
