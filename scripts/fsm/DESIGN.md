# Dev-agent harness as a finite-state machine

Status: proposed, **revision 3** (cfg-is/cfgms pipeline stopped pending this work, 2026-11-06).

Revision history:
- r1: in-container harness owning transitions. Rejected: any credential in the
  agent container is readable by the agent (same uid, `/proc/<pid>/environ`).
- r2: host supervisor + agent-free validator. Reviewed "buildable after changes".
- r3 (this): folds in both reviews — tree snapshots instead of patch/apply, no
  separate REVIEW state, validator as a real git repo, docker-state contracts
  (ledger, watcher, preflight, capacity, cleanup), output sanitisation, secret
  scanning, timeouts from measured data, supervisor crash/resume.

## 1. Problem

The dev agent controls its own lifecycle: one `claude -p` session implements,
runs story-review, writes `/tmp/agent-validation-passed`, commits, pushes and
opens the PR, inside a container that also holds `GH_TOKEN`. The harness only
checks the agent-written marker afterwards.

| Observed failure | Root cause |
|---|---|
| PR opened before validation; validated fix left staged and lost (cfg-is/cfgms#5932, PR #5927) | Agent owns commit/push/PR; marker is agent-written |
| Stale base reached review/CI (PR #5599, PR #5954) | No rebase-and-revalidate before publish |
| Review FAILs for missing CI numbers in PR bodies (#5938, #5960, #5968, #5970) | Agent writes evidence before CI exists |
| resolve-conflict reports success after a failed push | Success inferred from HEAD movement |
| Agent instructions "exit non-zero" ignored | `claude` exit code carries no agent intent |

## 2. Principles

1. **Privilege separation.** Nothing an agent can execute ever runs in a
   process, container or uid that holds a GitHub write credential.
2. **A trusted host supervisor owns every transition and side effect.**
   Agents only edit files in a scratch workspace.
3. **The publishable candidate is a git tree object in a supervisor-owned
   repository**, built by the supervisor from the agent's workspace. The pushed
   commit's tree is that tree, by construction.
4. **Authoritative validation runs in an agent-free container** on that tree.
5. **Evidence is what the supervisor observed** (`docker wait` exit codes,
   `docker logs`, its own git objects). Nothing an agent or candidate code can
   write is treated as proof.

## 3. Components

| Component | Where / as | Holds | Never holds |
|---|---|---|---|
| **Supervisor** (`scripts/fsm/supervisor.py`) | host user, detached, one per run; runs from a snapshot of the tooling copied into the run dir at start | `GH_TOKEN`, the lease, run dir `~/.cache/cfgms-fsm-runs/<run-id>/`, the candidate repo `R` | — |
| **Candidate repo `R`** | bare-ish repo in the run dir, supervisor-owned | base commit, candidate trees and commits | — |
| **Agent container** (one per work session) | `cfg-agent` image, `docker run -d` (no `--rm`), firewall + privilege drop as today | Claude credentials (as today), workspace `A` (rw), `context/` (ro), `out/` (rw), its own session dir | any GitHub credential, gh config, git credential helper, `R`, other sessions' dirs |
| **Validator container** | `cfg-agent` image, `docker run -d`, root firewall init then drop to `agent`, no `claude` | a private tmpfs clone of the candidate (§7), per-run Go caches | any credential, `R`, `A`, shared cache volumes |
| **Workspace `A`** | host dir mounted into agent containers | scratch clone the agent edits | — |

The supervisor **never runs git in `A`** (neither with `A`'s git directory
nor with `A` as a work tree). It snapshots a no-follow copy of `A` through
`R`'s git directory (§6.1).

## 4. States

| State | Actor | Purpose |
|---|---|---|
| `PREPARE` | supervisor | Gates (lease, author trust, base, capacity, existing PR/branch idempotency), snapshot tooling, create `R` at `BASE`, materialise `A`, fetch context into `context/` |
| `AGENT` | agent container | One work session. Kind: `implement` (issue/branch), `fix` (failure context), `resolve` (conflict markers present). The agent may run tests and story-review itself (§8); it writes `out/*` |
| `SNAPSHOT` | supervisor | Build the candidate tree from `A`, filter it (§6), scan it (§6.4) |
| `VALIDATE` | validator container | `make test-agent-complete` on `(BASE, candidate_tree)`; verdict from `docker wait` |
| `SYNC` | supervisor | Bring the candidate onto current `origin/develop` (issue/branch; fix-pr only when needed, §5.2) |
| `PUBLISH` | supervisor | Idempotent sub-steps: commit, push, find-or-create PR, landed check, validator status |
| `REPORT` | supervisor | Board, follow-ups, manifest, ledger, lease release |
| `NO_OP` | supervisor | fix-pr/resolve with nothing actionable |
| `REFUSED` | supervisor | PREPARE gate refused or deferred; no WIP; prints `FSM_REFUSED:<target>:<reason>` or `DISPATCH_DEFERRED:<target>:<reason>`; the lease is released only if this run acquired it or was handed it (`--acquire-lease`, `--lease-handoff`) |
| `FAILED` | supervisor | Budget spent or unrecoverable: preserve work as a WIP draft (§10), report, release lease |

Terminal: `REPORT`, `NO_OP`, `REFUSED`, `FAILED`. Outside the transition
table, `supervisor.py abandon <run> --reason R` ends a crashed run that must
not be resumed (its work finished elsewhere) with an `abandoned` record and
`terminal_done` (state `ABANDONED`), releasing its lease if this host holds
it; the run index also treats a run crashed for longer than
`CFGMS_FSM_CRASHED_TTL_HOURS` (24 h) as abandoned (§11).

Exit codes of `supervisor.py run` / `resume` (`po-act.sh` maps them, §11):

| Code | Meaning |
|---|---|
| 0 | `REPORT`, `NO_OP`, or `REFUSED` as a resource deferral (stdout has `DISPATCH_DEFERRED:<target>:<reason>`: capacity, lease held by another host) |
| 1 | `FAILED` |
| 2 | usage error (bad mode, target or run id); no run was driven |
| 3 | `REFUSED` (gate said no: untrusted author, fork PR, no story item, item mismatch, PR not open, head moved, live run on the key, cross-run cap) |
| 4 | the run is locked by another live supervisor (`resume` of a running run) |
| 10 | `REFUSED` as a credentials deferral (no agent token and no credentials file) |
| 75 | interrupted by SIGTERM / SIGHUP / SIGINT; the run is resumable |

`supervisor.py abandon` exits 0 (`FSM_ABANDONED:<run>:<reason>:lease=<…>`,
or `FSM_ABANDON_SKIPPED:<run>:finished`), 2 on a bad reason or unknown run,
4 when a live supervisor holds the run (`FSM_ABANDON_SKIPPED:<run>:locked`).

## 5. Transitions

### 5.1 Table

```
PREPARE ─gates ok, issue/branch──────▶ AGENT(implement)
        ─gates ok, fix-pr────────────▶ AGENT(fix)        context = review findings + CI failure
        ─gates ok, resolve-conflict──▶ SYNC              candidate = PR head tree
        ─gate refused/deferred───────▶ REFUSED

AGENT ─session ended (any exit)───────▶ SNAPSHOT
      ─container timeout/error─────────▶ SNAPSHOT        (work may still be salvageable; reason recorded)

SNAPSHOT ─tree == start tree, kind=implement───────────────▶ FAILED(zero_work)
         ─tree == start tree, kind=fix, out/noop.txt, fix answered VALIDATE fail
                                                            ▶ VALIDATE(revalidate) if revalidate_budget else FAILED(validation_unreproducible)
         ─tree == start tree, kind=fix, out/noop.txt───────▶ NO_OP
         ─tree == start tree, kind=fix, no noop────────────▶ AGENT(fix) if fix_budget else FAILED(no_change)
         ─filter or scan violation, fix_budget left────────▶ AGENT(fix)   context = violation list
         ─filter or scan violation, spent──────────────────▶ FAILED(export_rejected)
         ─unresolved conflict markers/unmerged paths────────▶ AGENT(resolve) if resolve_budget else FAILED(conflict)
         ─ok──────────────────────────────────────────────▶ VALIDATE

VALIDATE ─cache hit (same BASE, same tree already passed)──▶ (next as below)
         ─pass, not yet synced─────────────────────────────▶ SYNC
         ─pass, synced─────────────────────────────────────▶ PUBLISH
         ─fail, re-validating an unchanged tree────────────▶ FAILED(validation_unreproducible)
         ─fail, fix_budget left────────────────────────────▶ AGENT(fix)   context = log tail
         ─fail, spent──────────────────────────────────────▶ FAILED(validation)
         ─validator timeout/infra error (1 retry)──────────▶ VALIDATE | FAILED(validator_error)

SYNC ─origin/develop is ancestor of BASE (nothing to do)───▶ VALIDATE(synced)   cache hit → PUBLISH
     ─rebased cleanly──────────────────────────────────────▶ VALIDATE(synced)   new BASE, new tree
     ─conflict─────────────────────────────────────────────▶ AGENT(resolve) if resolve_budget else FAILED(conflict)

PUBLISH ─all sub-steps ok──────────────────────────────────▶ REPORT
        ─sub-step failed (resumable, §9)───────────────────▶ FAILED(publish)

any ─supervisor signal / host error────────────────────────▶ FAILED(<state>_error)  (or resumable, §11)
```

`AGENT(resolve)` always re-enters through `SNAPSHOT → VALIDATE`, so a conflict
resolution is validated like any other change. The single `fix_budget` (default
3) counts every AGENT(fix) entry; `resolve_budget` defaults to 2. Every loop
consumes a budget, so each run terminates. A cross-run cap (§10) stops the
WIP-resume loop between runs.

A validation failure the fix session cannot reproduce (it changes nothing and
writes `out/noop.txt`) does not end the run in NO_OP: the same tree is
validated once more, counted against `revalidate_budget` (default 1, recorded in
the state context with the `after_validate_fail` / `revalidating` flags). Only
passing results are cached, so the re-validation runs the validator again. A
pass continues to SYNC or PUBLISH as usual; a second failure ends
FAILED(validation_unreproducible), which keeps the candidate as a WIP draft
(§10). NO_OP remains the outcome for a fix session with nothing actionable that
did not answer a VALIDATE failure (for example the first fix-pr session).

### 5.2 Mode specifics
- **issue / branch:** branch = today's names (`feature/story-N-agent`,
  `feature/item-<LAST12>-agent`, or the given branch). If an open PR already
  exists for the branch, PUBLISH updates it instead of creating one.
- **fix-pr:** `BASE` = PR head at PREPARE (`pr_head0`). SYNC runs only if the
  PR is `CONFLICTING` at PREPARE; otherwise the candidate is one new commit on
  `pr_head0` and the merge queue validates against develop. Push uses
  `--force-with-lease=<branch>:<pr_head0>`.
- **resolve-conflict:** candidate starts as the PR head tree; SYNC rebases it;
  conflicts go to AGENT(resolve); push with force-with-lease.
- **item mode** (no issue number): subject regex accepts `(Item #<LAST12>)`;
  no `Fixes` line.

### 5.3 Timeouts (from measured data, 2026-11-06)
story-review p50 46 min / p90 134 min (n=737); one `make test-agent-complete`
p50 37 min / p90 49 min (n=992). Defaults (env-overridable, recorded):
agent session 180 min, validator 75 min (once 30 min more,
`CFGMS_VALIDATOR_EXTEND_MIN`, when the 15-minute load is above the core count
at the limit; a flake rerun is a run of its own with the same limit and
extension), whole run 8 h. The lease is renewed by
the supervisor every 30 min and re-checked before PUBLISH. Timeouts kill
containers with `docker kill` + `docker rm -f` after `timeout … docker wait`
(killing the `docker` client does not stop a container).

## 6. Candidate construction and checks

### 6.1 Snapshot (no git in `A`, no git in any repository under `A`)
Git never runs against `A`. The supervisor first copies `A`, without following
symlinks, into a fresh supervisor-owned directory `<run>/snapA`: every entry
named `.git` at any depth is skipped (a nested one is reported as a
violation), `.claude/tooling` is skipped, symlinks are recreated as symlinks,
FIFOs/devices/sockets are violations, and the file-count, total-size and
per-file caps (salvage today: 5 MB; an oversized file is left out unless it is
byte-identical to the base version) are enforced during the walk. Then:
```
GIT_DIR=R GIT_WORK_TREE=<run>/snapA GIT_INDEX_FILE=<run>/idx \
GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=<run>/gitconfig HOME=<run> \
git -c core.attributesFile=<base .gitattributes extracted from R> \
    -c core.excludesFile=<base .gitignore extracted from R> \
    -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.fileMode=true \
    -c diff.ignoreSubmodules=all -c submodule.recurse=false \
    read-tree BASE && git update-index --force-remove <gitlinks> \
    && git add -A -- :/ && git update-index --index-info <gitlinks> && git write-tree
```
Gitlinks are out of the index while git looks at the work tree, so git has no
submodule to inspect and never starts a child process in a nested repository
(which would read that repository's own config, attributes and filters).
`R`'s config is supervisor-written and the git environment is an allowlist.
The top-level attributes and ignore rules come from the base commit. Git also
reads `.gitignore`/`.gitattributes` files in subdirectories of the copy, which
the agent may have written; that cannot be switched off and is harmless, since
`R` defines no filter, diff or merge driver and the top-level files are
protected paths. A cap on total changed bytes (256 MB) and a wall-clock
timeout bound the snapshot.

### 6.2 Filters (on `git diff-tree -r --raw BASE <tree>`)
Reject, with a reason the agent sees in `context/failure.md` on the next
AGENT(fix):
- symlinks (mode 120000) whose target is absolute or leaves the repo;
- gitlink changes (mode 160000), including `.claude/tooling`;
- paths under `.git/`; credential-like names (today's salvage denylist,
  `devcontainer/entrypoint.sh:120-150`);
- protected paths not listed in the story's Files In Scope (parsed with the
  preflight parser): `Makefile`, `scripts/complexity/**`, `.github/**`,
  `.claude/**` (workflows, agents, commands, skills, settings, model routing),
  `.gitattributes`, `.gitignore`, `.gitmodules`, `go.mod`, `go.sum`,
  `web/package*.json`, `CODEOWNERS`, and the `scripts/` gate scripts the
  Makefile's `test-commit` calls;
- any change to a CI file (`.github/workflows/**`, `.github/actions/**`,
  `.github/scripts/**`, `.github/ci-images.yml`) that is not pin-only
  (`workflow_pins.py`), whatever Files In Scope or an approval record
  unlocks: a new, deleted, renamed or mode-changed CI file, and every
  changed line that is not a pin (a `uses:` ref that stays a SHA and does
  not go down in version, an image tag (not lower) or digest at an image
  position, or a version (not lower) or same-length checksum value under
  the same key; removed and
  added lines paired in order within a hunk). A story run passes no tag resolver, so
  it refuses every changed `uses:` ref (an owner slice verifies them; see
  EPIC-DESIGN.md section 7). The check fails closed: a diff it cannot get
  or read refuses the file. Every other CI change is built in an
  interactive session.
Ignored files the agent created (dropped by the base ignore rules) are listed in
the failure context so a resulting build failure is explainable.

### 6.3 Conflict markers
Unmerged paths or lines matching `^(<{7}|={7}|>{7})( |$)` in changed text files
send the run to AGENT(resolve) (budgeted), not to VALIDATE.

### 6.4 Secret scan
Before VALIDATE and again before PUBLISH, scan the candidate diff and every
agent-written text the supervisor will publish (summary, subject, follow-ups,
failure tails) for: the exact values of every credential mounted into the agent
container (raw, base64, hex), the existing credential-name denylist, and a
generic secret scanner (trufflehog in the image). Any hit: AGENT(fix) with the
location (value redacted) or FAILED(secret_detected); the content is never
pushed or posted.

### 6.5 Agent outputs
`out/summary.md`, `out/commit-subject.txt`, `out/followups.json`,
`out/noop.txt`: read with no-follow (regular files only, `O_NOFOLLOW`, size
cap). Text published by the supervisor is sanitised: `Fixes/Closes/Resolves #N`,
`@mentions` and HTML comments (including `<!-- cfgms-* -->` markers) are
stripped; the supervisor adds its own `Fixes #N`.

`out/` is emptied before every session. After each session whose texts pass
the secret scan (§6.4), the supervisor keeps its sanitised summary per session
(`summary-s<seq>.md` in the run dir), whether or not the tree passed the
export filters. Only the run's **first** session sets the commit subject
(`subject.txt`): the implement session in issue/item/branch runs, the first
fix session in fix-pr runs, the first resolve session in resolve-conflict runs.
A later fix or resolve session's subject is ignored (a `note` in
`state.jsonl`), so it cannot replace the subject, and does not fill a missing
one either; the fallback is the story title.

## 7. VALIDATE

The validator gets a **private standalone clone in tmpfs** built by the
supervisor from `R`: `HEAD = BASE`, `refs/remotes/origin/develop = BASE` (for
synced candidates: the develop tip it was rebased onto), the candidate tree
**staged in the index** (so `git diff --cached`-based gates such as
`security-precommit` and `check-architecture` see the change, and merge-base
based gates such as complexity/duplication/frontend work), and a writable
private `.git`. The module cache is image-baked. The build caches never use
the shared named volumes of the agent containers:

- When the validator image id is known, the go-build, golangci-lint and
  staticcheck caches come from the validator-only shared root
  `~/.cache/cfgms-validator/shared/<UTC day>-<image id>/`
  (`CFGMS_VALIDATOR_HOME`, `validator.shared_cache`). A new day or a new
  image starts an empty generation; a generation that no run used for
  `CFGMS_VALIDATOR_SHARED_KEEP_HOURS` (default: two validator time limits, each
  with its extension of 30 minutes, plus 30 minutes, 4 hours with the limit of
  75 minutes; a flake rerun uses the
  generation again) is removed. Its last use
  is the mtime of its `.last-used`, else of the folder; a symlink in
  `shared/` is never followed or removed. Two callers apply this one rule
  (`validator.prune_shared`): each validator start, and `cleanup-stale`
  through `runindex.py gc` every orchestrator cycle, so idle generations go
  also on a host that runs no validation (`CLEANED:validator-shared:<gen>:<bytes>`).
  Each generation's go-build cache also has a size limit,
  `CFGMS_VALIDATOR_SHARED_MAX_GB` (default 60, whole GB, 0 = off, a bad value
  gives 60). `cleanup-stale` (`runindex.py gc`, through `validator.trim_shared`;
  a validator start does not scan) deletes the files with the oldest mtime
  first until the cache is at 80% of the limit (`CLEANED:validator-shared-size:<gen>:<bytes>`).
  A file changed in the last 2 hours is never deleted (Go refreshes the mtime
  of an entry on use only when it is older than 1 hour), so a cache that grows
  faster than that stays over the limit for a while. The trim takes no lock and
  never follows a link (`safefs.trim_oldest`); a failure never fails cleanup.
  No agent container mounts it.
- Otherwise go-build is per run, `<run>/cache/go-build`.

The temp dir is always per run (`<run>/cache/tmp`). The supervisor removes
`<run>/cache/` when the run reaches a terminal state (a `note` with
`cache_dropped` in `state.jsonl`, a line in `logs/supervisor.log`); a
crashed, resumable run keeps it. The entrypoint sets `CFGMS_VALIDATOR=1` for
`make`, so the cfgms Makefile keeps the Go test cache in this container only.

The entrypoint (`devcontainer/fsm-validate-entrypoint.sh`, image-baked) runs
`init-firewall.sh` as root, drops to `agent`, and runs
`make test-agent-complete` with a scrubbed environment. It sources nothing
from the candidate tree. Verdict = `docker wait` exit status; evidence =
`docker logs` (tail stored in the run dir). A non-zero status is
`infra_error`, not `fail`, when the log shows that every failure is a process
killed in the container (`signal: killed`, a `Killed` job line, a shard with
exit 137 or no status: the 4 GiB OOM killer) or a Go test timeout
(`panic: test timed out`), and no `--- FAIL` or data race line
(`validator.killed_without_failure`). A real hang in the candidate is then
found in the merge queue.

A `fail` whose every failure is a `--- FAIL` test (`validator.failing_tests`:
no kill, timeout, race, panic, `fatal error:`, build or lint failure, and
nothing between the last package result and make's own trailing error
lines) is matched on (package, top-level test), the package taken from the
`FAIL\t<pkg>` line (module prefix stripped; an api.test shard failure is
`features/controller/api`). Each pair must be named in an open cfgms issue
that carries both the `flaky` and `internal` labels, whose latest `flaky`
labelled event was made by the trusted identity (the login the audit marker
posts as: `CFGMS_AUDIT_POSTER`, else `gh api user`; `epic_audit.poster_login`),
and whose title nobody else renamed after it (`validator.flake_tests`). The
names are the title's tests under its scope when the scope is a package
(`pkg/x: TestA flakes`), and `Flaky test: <package> <TestName>` body lines
when every body edit after the label was by the trusted identity. A name
without a package never matches. Such a run runs once more with the same
argv: the PR validator first renews its lease `val-<target>` for a full
TTL and marks its owner record `renewed_epoch` (`prvalidate.renew_for_rerun`;
not renewed: the first `fail` stands), then the host capacity lock and the
`review` capacity gate must admit it (`validator.capacity_rerun_gate`, at
most `CFGMS_VALIDATOR_RERUN_GATE_WAIT_SECS`, default 600; not admitted: the
first `fail` stands). The rerun is the whole `make test-agent-complete`,
since make stopped at the failing recipe and the stages after it never ran
(the kept Go test cache answers the packages that passed). A passing rerun
is `pass`, with a note that names the flake issues. A rerun whose failures
are again only known flakes stays `fail`; the log tail starts and ends with
a note that names each such test and its issues, so the owner's
`validate.log` shows it. The tests that failed both times go to
`<validator home>/flakes/repeats.jsonl` as `{package, test, issues}`; the
preflight reads that file (bounded, bad lines skipped) into
`flake_quarantine_candidates` (package, test, issues, count, last run) for
orc to hand to techlead. Any other rerun failure is a plain `fail`; an
infra_error rerun keeps the first `fail`. The flake list (one GraphQL read:
labels, the newest 100 label and rename events, body edit authors) is read
with the supervisor's `gh` only after a failed run; when it, the timeline
or the trusted login cannot be read, nothing is rerun.

A slice gets `CFGMS_VALIDATOR_SKIP_GO_RACE=1`, which the entrypoint passes to
`make`, only when every path its tree changes against its base is on the
non-Go allowlist (`validator.skip_go_race`, `validator.non_go_path`):

- `.github/**` except `.github/workflows/**` (a workflow change runs Go);
- `web/**` except `web/dist/**` (Go embeds only the built `web/dist`);
- `.claude/**` except `.claude/agents/**` (a Go test reads an agent
  definition) and the `.claude/tooling` submodule pointer;
- image files (`png`, `jpg`, `jpeg`, `gif`, `svg`, `ico`, `webp`) outside
  `testdata/`, `test/` and `fixtures/` directories.

A `*.go` file is never on it. `*.md`, `docs/**`, `CLAUDE.md`, `Makefile`,
`*.yaml`, `*.sql`, `*.ps1`, `scripts/**`, `build/**`, `examples/**` and
`test/**` are not, because cfgms Go code embeds them (`//go:embed`) or its
tests read them. Go tests that walk the whole repository read only `*.go`
files. Any path off the list runs the groups, and so do an empty
diff and a diff that cannot be read. The Go `-race` groups are skipped only once the
cfgms Makefile reads that variable; until then it changes nothing.
Merge-queue CI always runs every group. The recipe of
`test-agent-complete` comes from the candidate's `Makefile`, which the
protected-path filter (§6.2) keeps equal to the base unless the story scopes it.

Docker-dependent targets remain deferred to CI, as today.

Cache key: `(BASE, develop tip, tree, image id)` (the image id when it is
known). A passing key is never re-validated.

### 7.1 PR mode and base-branch tip (`prvalidate.py`)

The same validator runs on any internal PR head, so that every PR class gets
a verdict, not only FSM slices:

- `agent-dispatch.sh validate-pr <PR> --head <sha>` checks the PR on GitHub:
  open, head equal to `--head`, not a draft, base equal to
  `CFGMS_BASE_BRANCH`. A push+ author on a branch of this repository uses the
  shared cache. The Dependabot app on a manifest-only PR, and a fork or
  external PR that a person released at exactly this head (`human-reviewed:ok`
  and that person's approval of the head), use caches made for the run and
  removed after it. Anything else is refused (`external_unreleased`); a fork
  PR never runs before its release.
- `prvalidate.py start` fetches `refs/pull/<N>/head` and the base branch into
  a validator-owned bare mirror (`~/.cache/cfgms-validator/repo.git`) and
  refuses when the fetched head is not `--head`. The clone is the §7 clone
  with `BASE` = `merge-base(head, origin/<base>)`, the head's tree staged, and
  `origin/<base>` = the base tip, so `git diff --cached` is the PR's change.
  `.claude/tooling` holds the tooling commit the head points to (from the
  host's tooling checkout, else the public tooling repository; not found is an
  `error` verdict).
- Verdict cache: `(base branch, merge base, tree, image id)` in
  `~/.cache/cfgms-validator/verdicts.json`; passes only.
- Capacity: the host capacity gate (kind `review`: a validator may use the
  shared review reserve), then at most `CFGMS_PR_VALIDATE_MAX`
  (default 2) live PR and base-branch runs. A live run is a running
  validator container or a live owner record (`owners/<target>.json`): a
  token, started within the lease TTL, and its pid alive, or no pid yet and
  started under 10 minutes ago. So a run counts before its container starts.
  `fsm/validatorowners.py` holds this rule for prvalidate and the preflight.
  The check, the lease and the owner record are one step under the host lock
  `capacity.lock`. The detached run checks capacity again under the same
  lock right before `docker run -d` and holds it until that returned; a
  full recheck (or the lock held for 10 minutes) defers the run: no
  verdict, the owner record and the lease are given back, and the head
  record (`develop.json` for the base branch) says `deferred` with
  `resources` or `busy`, so the preflight dispatches it again. The
  attempt `start` counted is given back (`Home.give_back_attempt`): a
  deferral is no attempt and does not use up the two error retries.
  `start` counts its attempt with the read and the write under the heads
  lock (`Home.count_attempt`), so a concurrent give-back is not lost. The
  deferring run compares its owner token and gives back its attempt, its
  owner record and its lease under the owners lock, which `start` holds
  while it takes the lease and writes its owner record: a run taken over
  never gives back the newer run's attempt or releases its lease. If that
  lock cannot be had, nothing is given back and the lease's TTL reclaims it.
  **Limit:** attempts are counted per head (`heads/<sha>.json`), not per
  target, so the PR run and the base-branch run of one commit share a count.
- Host locks are tried without blocking for `CFGMS_PRV_LOCK_WAIT_SECS`
  (default 20 s), then `VALIDATE_DEFERRED:busy`. Fetches inside the lock
  time out after 300 s (`fetch_failed`). The detached run waits up to an
  hour for the repository lock and 10 minutes for the others; if a record
  still cannot be written it logs that, and it still posts the verdict and
  releases the lease.
- Lease `val-pr-<N>`. A living run of the same head is left alone
  (`VALIDATE_DISPATCHED:<target>:<sha7> (already_running)`, nothing posted).
  This host's run of another head of the PR is taken over: its container is
  removed, and it posts nothing when it ends; a run taken over before its
  container starts starts none. Another host's run defers.
- A head the FSM publish marked (`heads/<sha>.json` `published_by_fsm`) is not
  run: `VALIDATE_CACHED:<target>:<sha7> (published_by_fsm)`, nothing posted,
  so no `pending` replaces the publish's success.
- Refusals are recorded in `heads/<sha>.json` (`refused`, and `refused_base`,
  the PR's base branch) for the preflight.
- The image check never rebuilds: a stale image prints `IMAGE_STALE` on stderr
  and `VALIDATE_DEFERRED:image_stale` on stdout, and records `deferred` and
  `deferred_since` (the first time) in `heads/<sha>.json`; the next agent
  launch rebuilds it. The run uses the image id it read, not the tag.
- A run that gets past every check clears `refused` and `deferred` of its
  head.
- Leftover clones, caches, job files and owner records of runs that are not
  alive and older than the lease TTL + 15 minutes are removed at each start.
- The run is a detached host process. Container `cfg-validate-pr-<N>`,
  labels `kind=validate`, `mode=pr`, `pr=<N>`. Log:
  `~/.cache/cfgms-validator/logs/pr-<N>-<sha7>.log`.
- Commit status, context `validator`, posted with the host's GitHub token:
  `pending` before the run, then `success`, `failure` (make failed) or `error`
  (timeout, docker failure, missing tooling). The description is at most 140
  characters and holds no log text; there is no target_url.
- `agent-dispatch.sh validate-develop --sha <sha>` is the same for the base
  branch tip: `BASE` = its first parent, container `cfg-validate-develop`,
  lease `val-develop`, the result also in
  `~/.cache/cfgms-validator/develop.json`.
- `cleanup-stale` removes an exited `cfg-validate-pr-<N>` or
  `cfg-validate-develop` container only when its lease is free or expired.
- Outputs: `VALIDATE_DISPATCHED:<target>:<sha7>`,
  `VALIDATE_CACHED:<target>:<sha7>`, `VALIDATE_DEFERRED:<why>` (`resources`,
  `lease_held`, `lease_error`, `busy`, `fetch_failed`, `image_stale`,
  `github_unreadable`; exit 0),
  `VALIDATE_REFUSED:<reason>` (exit 3), `VALIDATE_ERROR:<reason>` (exit 1).

The PR head's own Makefile defines `test-agent-complete`, as for a slice. The
host's GitHub token posts the status; an agent container holds the same
token today, so the status is as strong as the other checks on the PR.

Who starts it, and who reads the result:

- FSM publish: after `landed`, the sub-step `status` posts `validator` =
  success on the published head (its tree passed §7 before publish). Once per
  head (`publish_step step=status`); a resumed run first reads the commit's
  status and does not post a success that is already there. It also marks
  the head (`heads/<sha>.json` `published_by_fsm`). A failed post is a
  `note`; the publish stands and the preflight below asks for a run.
- `/orc` preflight (`po-cycle-preflight.py`): `validator_status` on each PR
  summary, and `validator_recommendations`:
  - `validate_head {pr, head}`: no validator status on the head; a `pending`
    status older than the run timeout + 15 minutes with no
    `cfg-validate-pr-<N>` running; an `error` status while this host started
    at most 2 retries of the head (`~/.cache/cfgms-validator/heads/<sha>.json`).
    Not for drafts, queued PRs, unreleased external PRs (an untrusted
    Dependabot PR is external), heads marked `published_by_fsm`, or heads
    refused for a reason a later cycle cannot clear (anything but `draft`,
    `external_unreleased`, `head_moved`) while the PR's base is still the
    one it was refused on. At most the free validate slots
    (`CFGMS_PR_VALIDATE_MAX` less the live runs) per cycle; a PR whose own
    run of an older head holds a slot takes that slot over and needs no
    free one.
  - A degraded line for a PR head deferred `image_stale` for over 2 hours.
  - `validate_develop {sha}`: the base-branch tip has no result yet (or an
    `error` with retries left, or a `running` record older than the lease
    TTL: its process died), no PR head waits, a slot is free, the capacity
    gate has room and no `cfg-validate-develop` runs.
- The stuck-CI check and `po-act.sh rerun` never count the `validator` status:
  a long validator run is not a stuck workflow, and a re-run cannot clear it.
- `pipeline-watch.sh`: `pr_head pr=<N> head=<sha>` for a new PR head and
  `container_exited name=cfg-validate-pr-<N>` when a validator container ends.

The gate (default off, for the soak) is one host file,
`~/.config/cfgms/validator-gate` (`CFGMS_VALIDATOR_GATE_FILE`): the first
word of its first non-blank line is `1`, `on` or `live`. `CFGMS_VALIDATOR_GATE=1` or `=0` overrides it.
`fsm/validatorgate.py` and `lib/validator-gate.sh` read it the same way, for
the preflight, the FSM, `po-act.sh` and the watcher.

- on: the `validator` status counts in the preflight CI verdict (an `error`
  counts as a failure), in the watcher's `checks_green` / `checks_red` and in
  the LANDING `checks_failed` signal of a slice; `po-act.sh enqueue` refuses unless
  the head it binds the merge to has `validator` = success
  (`ENQUEUE_REFUSED:<pr>:validator_<state>`, state `none` when absent); a
  failed base-branch tip run is a failing `code_health` check `validator`,
  so the broken-develop path takes it.
- off: the status is reported (`validator_status`, `validator_recommendations`,
  a degraded reason for a failed tip) and changes no other decision. LANDING
  computes the check state from the rollup contexts without `validator`
  (GitHub's own rollup state counts every status). Over 100 contexts it
  reads the next pages (`contexts(after:)`, up to 10 more); if it still
  cannot read them all, the state is `FAILURE` for a seen failure of
  another check and `PENDING` otherwise, never GitHub's state.

## 8. AGENT sessions

- Launched `docker run -d --name cfg-agent-<N>` (or `-pr-fix-<N>`,
  `-resolve-conflict-<N>`; today's names, so preflight/cleanup/isoagents
  regexes keep working), labels `cfg-agent=true`, `run_id`, `state=agent`,
  `kind`, `seq`. The previous session's container is removed (after the
  supervisor captured its exit code and usage) before the next starts.
- Session dir per session: `<sessions-base>/cfg-agent-<N>-<seq>`, `meta.json`
  with today's `mode` plus `run_id`, `kind`, `seq`.
- Environment: no `GH_TOKEN`/`GITHUB_TOKEN`; no gh or git credential
  configuration; image-baked prompt templates (`devcontainer/fsm/prompts/
  {implement,fix,resolve}.md`); headless settings as today
  (`CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0`, no-background rule); resolved
  model **and effort** passed to `claude`; OAuth token freshness checked
  before every session.
- `A` is re-materialised from the current candidate before every session
  (checkout of the candidate commit in `A` by the supervisor using `R`'s
  gitdir), so the agent always sees exactly what will be validated and the
  failure it must fix.
- The prompt tells the agent it cannot commit, push or use GitHub, and asks
  it to run its own fast checks and story-review (with `includeTests: false`
  once that option exists) for feedback. The supervisor ignores both results;
  they only help the agent converge. Everything the agent needs from GitHub
  (spec, PR body, reviews, comments, CI tail, linked issue) is in `context/`.

## 9. PUBLISH (idempotent sub-steps, recorded in `state.jsonl`)

1. **Commit:** `git commit-tree <validated tree> -p <expected parent>` in `R`
   (issue/branch: parent = synced `BASE`; fix-pr: `pr_head0`), message =
   the first session's validated subject (§6.5;
   `^[a-z0-9/_.-]+: .+ \((Issue|Item) #[0-9A-Za-z]+\)$`, else story title) +
   `Fixes #N` + attribution trailers. A squash merge of a one-commit PR uses
   this message, so it must describe the story's change, not a fix round.
2. **Push:** `git push <fixed URL> <sha>:refs/heads/<branch>` with the
   supervisor token; force-with-lease against the head recorded at PREPARE for
   any pre-existing branch; skip if the remote already has `<sha>`.
3. **PR:** find open PR for the branch; issue/branch create if none (title =
   the commit subject; body = the first session's sanitised summary, then a
   "Later sessions in this run" list with one `Fix round N: <first line of its
   summary>` (or `Resolve round N`) per later session, then the supervisor
   "Validation" section: base, tree, validator run, log link; CI evidence
   lives in checks);
   if the PR is a draft from an earlier FAILED run, retitle (to the commit
   subject) and mark ready; on an existing PR (fix-pr/resolve, or a branch run
   onto an open PR) post one round comment with the same summary text,
   carrying a `<!-- cfgms-fsm-round:<run-id> -->` idempotency marker.
4. **Landed check:** `git ls-remote` head == `<sha>` == PR `headRefOid`
   (retry for propagation).

A crash between sub-steps resumes at the first incomplete one (§11).

## 10. FAILED, NO_OP, REPORT

- **FAILED** with a non-empty candidate: commit the latest candidate as WIP,
  push, open or keep a draft PR. Strings stay compatible with consumers:
  title `WIP: <branch> (agent failed)`, body starting
  `Agent session failed with exit code 1`, plus a trailer
  `FSM-Reason: <reason>` (preflight `po-cycle-preflight.py:165-172` and
  `acceptance-reviewer.md:97` keep matching). A cross-run counter
  (`FsmFailedRuns` project field, else a `FSM-Attempt:` trailer count) caps
  automatic resume at 2; beyond it the item goes to Blocked with a comment.
  `zero_work` keeps today's `ZeroWorkRetries` logic. Salvage-to-Done (work
  already landed via a merged PR) is kept.
- **NO_OP:** today's no-op comment. Promotion of a salvaged WIP draft happens
  only through VALIDATE: NO_OP on a WIP draft goes to SNAPSHOT of the PR head
  → VALIDATE → PUBLISH (retitle/ready), never on agent say-so.
- **REPORT:** board `set-pr`; follow-ups from `out/followups.json` filed by the
  supervisor via `pipeline-helper.sh create-story --defer` (sanitised, capped
  at 3, epic validated); manifest; ledger; lease release.
- **Manifest** `agent-result.json`, written by the supervisor to the run dir
  and to the last session dir (where `token_report.py` reads it): every
  current field plus `run_id`, `fsm_final_state`, `fsm_reason`,
  `fsm_transitions[]`, `fix_rounds`, `final_tree`, per-session usage and the
  summed total. `validation_passed = (fsm_final_state == "REPORT")`;
  `head_advanced = (final_tree != start_tree)`.
- **Ledger:** the supervisor appends exit records itself
  (`source=fsm-supervisor`), keyed `(container, run_id, kind, seq)`, then
  removes containers. Host-side `ledger_reconcile_exit` stays for legacy
  containers during the migration only.

## 11. Supervisor operations

- **Start:** `po-act.sh dispatch|dispatch-fix|resolve-conflict` and
  `dispatch --branch` are the one launch path for all modes. Before any side
  effect they apply, in order: the author gate (fix-pr, resolve-conflict,
  `--branch`), the capacity gate (as a `launch`, which leaves
  `CFGMS_AGENT_REVIEW_RESERVE` slots, default 1, free for `review-pr` and the
  slice and PR validators, which ask the `review` kind, whenever anything is
  running and the host is near a ceiling, and holds launches at
  `CFGMS_AGENT_LAUNCH_LIMIT` agents, default 12; `CFGMS_AGENT_CAPACITY_GATE=off`
  admits the launch and its PREPARE probe, not the validators of the run), the image staleness gate (refuse, exit 3,
  when `cfg-agent:latest`'s `cfgms.build_inputs_hash` label is not this
  checkout's `devcontainer` tree; this path never rebuilds or retags the
  image, while review / interactive / investigator launches keep their
  auto-rebuild), the Dependencies gate (dispatch: no open `#NNN`; an
  unreadable state counts as open), the unfinished-run gate (no second run
  beside a live, hung, starting or crashed run for the same key or item; an
  unreadable run index refuses) and the duplicate-PR gate (no open PR on any
  branch references the story, the PR being fixed excepted; a failed lookup
  refuses). fix-pr and resolve-conflict resolve the story's project item from
  the PR (`feature/story-<N>` or `Fixes #N` → `project-queue.sh
  item-for-issue`). po-act then acquires the lease, claims the story
  (dispatch; `dispatch --recover` may claim an item still In Progress once the
  gates above and the lease prove nothing works on it), starts
  `supervisor.py run … --lease-key K --lease-handoff --detach` in the
  background (own session, inherited fds closed, log in
  `<runs>/launch-logs/`), and polls `runindex.py launch-status` for up to
  `CFGMS_FSM_LAUNCH_WAIT_SECS` (120 s; up to `CFGMS_FSM_PREPARE_WAIT_SECS`,
  600 s, while still in PREPARE): an `agent_launched` record (or gates passed
  without an agent, as resolve-conflict does) means dispatched; a terminal
  state means the supervisor's exit code is mapped onto po-act's tokens. A
  claimed story goes back to Ready when no run is left on it. From the
  handoff on the run owns the lease and releases it on every terminal state,
  REFUSED included. `po-act.sh dispatch status [RUN_ID]` lists or shows runs.

  po-act exit codes for the launch subcommands: 0 dispatched, deferred
  (`*_DEFERRED`) or skipped (`*_SKIPPED`: lease held, run in flight, run
  resumable); 1 the run FAILED before launching (`LAUNCH_FAILED`); 2 usage;
  3 refused (`*_REFUSED`: author, image_stale, dependency_open,
  open_pr_exists, open_pr_check_failed, run_index_unreadable, no_story_item,
  or the supervisor's own refusal); 4 run locked by a live supervisor;
  10 credentials deferral; 75 interrupted (resumable).
- **Resume:** `po-act.sh dispatch resume <RUN_ID>` re-runs the PREPARE gates
  before anything starts. Work finished elsewhere (item Done, story closed,
  PR merged or closed) abandons the run (`FSM_ABANDONED`, exit 0, lease
  released); a state that cannot be read refuses (`FSM_RESUME_REFUSED`, 3);
  an issue/item run whose item is not In Progress is refused; then capacity
  (deferral), the image gate, and the lease (held here, or free/expired and
  re-acquired here; held by another host refuses). A lease acquired by the
  resume is released if the resume fails (`FSM_RESUME_FAILED`).
- **In flight signal:** `<run>/lock` (`flock`) + `<run>/heartbeat` (updated
  every 60 s), indexed by `~/.cache/cfgms-fsm-runs/active/<key>`. Preflight
  treats an active run as in-flight for its item/PR (and checks `pr-N` leases,
  not only story leases). The watcher emits `container_exited` for FSM
  containers only when the run reaches a terminal state, and emits
  `container_stalled` from a stale heartbeat. Capacity counts validator
  containers (label `cfg-agent=true`, `state=validate`, name
  `cfg-validate-<N>`); cleanup knows the `cfg-validate-` class.
- **Crash/resume:** `supervisor.py resume <run-id>` continues from the last
  non-terminal record; PUBLISH sub-steps make resume safe. Preflight resumes a
  run whose heartbeat is stale and whose lease this host still holds. After a
  reboot, the next cycle's preflight does this.
- **Tooling snapshot:** at start the supervisor copies its own code into the
  run dir and runs from there; the tooling commit is recorded.
- **Run-dir GC:** `cleanup-stale` first abandons crashed runs whose work
  finished elsewhere, then removes run dirs of finished runs (done or
  abandoned, crashed past `CFGMS_FSM_CRASHED_TTL_HOURS` included) whose lock
  is free and that have been idle for `CFGMS_FSM_RUN_RETENTION_HOURS` (24 h),
  the `cache/` dir of finished, unlocked runs still inside retention (a
  supervisor that died before dropping it at the terminal state), plus stale `active/` entries, old launch logs and the FSM trust dirs
  (`<trust base>/fsm/`) of runs that are not unfinished. Through
  `runindex.py gc` it also removes the validator shared-cache generations
  (`<validator home>/shared/<gen>`, §7) idle past
  `CFGMS_VALIDATOR_SHARED_KEEP_HOURS`, by the same rule a validator start
  uses. Nothing of an
  unfinished run (in flight or crashed) is removed: not its run dir, its
  containers, its session or trust dirs. A container whose run state cannot
  be read counts as owned; a running validator is removed only when its run
  is known finished. The run dirs' filesystem counts
  toward the capacity gate, and every in-flight run with no running container
  reserves a slot, unless it is idle: no record other than `lease` or `note`
  in `state.jsonl`, no new run dir and no new run lock for longer than
  `CFGMS_AGENT_MEM_WARMUP_SECONDS` (default 600). An idle run waits for an
  outside signal and starts nothing until it comes. Except an epic run with a
  slice whose last `slice_transition` is to `VALIDATE` and no `validate_start`
  for that slice and round since, in a live run (lock held, heartbeat fresh;
  `validate_waiting`): its validator waits for
  capacity, so it keeps the slot however long it waits, and new owners do not
  take it first. The run's own capacity check (`CFGMS_FSM_RUN_ID`) does not
  count it. A run whose `state.jsonl` cannot be read is never idle
  (`runindex.py` `reserves`).
- **Language:** Python 3 (already required by the ledger, preflight and
  token_report). Explicit transition table; `transition()` raises on any edge
  not in the table.

## 12. Contracts

| Consumer | Contract | Change |
|---|---|---|
| ledger, token_report | exited container + `agent-result.json` | supervisor writes ledger records and manifest itself; per-session session dirs |
| preflight | running `cfg-agent-*` names = in flight; WIP draft title/body strings | add active-run index + `pr-N` lease check; WIP strings unchanged + trailer |
| pipeline-watch | `container_exited` / `container_stalled` on `cfg-agent-*` | run-terminal / heartbeat based for FSM runs |
| capacity, cleanup, isoagents | `label=cfg-agent=true`, name classes | validators labelled and classed; `fsm-status` view for runs |
| acceptance reviewer | `<!-- cfgms-acceptance-review -->` round counting; WIP prefix at line 97 | agent text stripped of HTML comments; WIP strings unchanged |
| po-act / dispatch | exit 3 refusals, `DISPATCHED*`, `DISPATCH_DEFERRED` tokens | unchanged (REFUSED state maps to them) |

The stdout lines `Agent completed successfully. PR:` etc. have no script
consumers; the supervisor still writes them to its run log for humans.

## 13. Implementation plan (PR series in cfgms-tooling)

1. **Core:** `scripts/fsm/` (Python): transition table, run state
   (`state.jsonl`), snapshot + filters + conflict check + secret scan,
   validator clone builder, publish sub-steps, budgets/timeouts, sanitiser.
   Tests with a real git repo + bare remote and a fake `docker` on PATH that
   records argv and returns scripted exit codes. Table test: every edge taken
   under its guard; every non-edge raises. Scenario tests per mode (success,
   fix loop, conflict→resolve, develop moved, zero work, no-op, budget spent,
   filter/secret rejections, crash mid-PUBLISH → resume). Revert-proof tests
   for: tree identity at publish, no credential in agent `docker run` argv/env,
   no git invocation with `A`'s gitdir.
2. **Containers:** `devcontainer/fsm-agent-entrypoint.sh`,
   `devcontainer/fsm-validate-entrypoint.sh`, prompts, Dockerfile changes
   (bake entrypoints + prompts + trufflehog), image staleness gate coverage.
3. **Integration:** `po-act.sh` single launch path → supervisor; preflight,
   pipeline-watch, capacity, cleanup, ledger, isoagents changes (§12); delete
   the legacy single-session path from `entrypoint.sh`.
4. **cfgms PR:** submodule bump; story-review `includeTests` option;
   acceptance-reviewer evaluates CI-number ACs from checks; story template
   stops asking agents for CI numbers.
5. One watched run per mode before the stop is lifted.

## 14. Out of scope
Interactive mode, review containers, investigator containers, story-review lens
internals, controller credential minting for agent tenants (unchanged; not
mounted into validators).
