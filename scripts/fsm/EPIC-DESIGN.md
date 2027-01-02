# FSM `epic` mode: design

Status: the design of `epic` mode. Written 2026-11-15, before the code;
brought in line with the code on 2026-11-18. Where this file and the code
differ, the code is right. "Not built" marks a plan the code does not
implement. It extends `DESIGN.md` in this folder (called "FSM design" below;
`§` numbers point there) and section 5 of `docs/dev-model-design.md`.

Legend: **[F]** = decided by the founder. **[P]** = proposed by Claude;
confirm before building on it. **[T]** = must be tested; not known.

---

## 1. What changes, in one picture

A story run: one run = one agent session = one candidate = one PR. The
agent's turn ends, and only then does the supervisor look at its files.

`epic` mode: one run = one owner session that lives for the whole epic, and
many slices that land beside it.

```
PREPARE     gates, lease, repo R, workspace A, context
OWNER       owner container starts; the owner works in turns
  |
  |  owner runs `slice-submit`            (any time, many times)
  v
  slice n:  SNAPSHOT -> [VALIDATE -> WAIT_PARENT] -> SYNC -> VALIDATE -> PUBLISH -> LANDING
            every result -> /fsm/context/slices/<n>/ ; important ones wake the owner
  |
  |  every submitted slice has ended, one is merged, and the owner said "done"
  v
REPORT      follow-ups, `epic-result.json`, lease release
            (board and ledger records: not built; the epic audit is outside this repo)
```

The five principles of the FSM design (§2) do not change. No GitHub
credential enters the owner container. The validator is still the only proof.
The supervisor still never runs git in `A`.

**Read all, write nothing** **[F]** (2026-11-15). The owner may read
everything of `cfgms` on GitHub and writes nothing there. The supervisor
keeps the write path: snapshot, validate, push, pull request. The founder
rejected giving the owner push access: `cfgms` is public, a push cannot be
taken back, the container holds private canon and memory text, and the secret
scan must sit between the owner and every push. The read-only token of this
decision is not built (section 2): the owner reads public data without a
token.

## 2. The owner container and its turns

- **One container for the whole epic** **[P]**: `cfg-owner-<epic>`, labels
  `cfg-agent=true`, `mode=epic`, `kind=owner`, `epic`, `run_id`. Its
  entrypoint refuses any GitHub credential, sets up the firewall, drops to
  `agent`, and then waits. It does not run `claude` by itself. The supervisor
  removes it when the run ends. Reason for one container: the helper sub
  agents' files and the session's working state live as long as the epic.
  (The Go build and module caches are named volumes; they outlive the
  container.) Memory and CPU
  need (limit `--memory=4g --cpus=4`) is not measured **[T]**.
- **Container runtime**: rootless Podman (`runtime.py`).
- **A turn is one `exec` in the container** **[P]**: `fsm-owner-turn.sh
  <turn>`. The turn number is the only value passed. Session id, model,
  effort, time limit and the events of the turn come from files the
  supervisor writes under `/fsm/context`, which the owner cannot change. The
  script runs `claude -p --session-id <uuid>` when the session has no
  transcript yet, and `claude -p --resume <uuid>` when it has. The session
  files sit in a session dir on the host, so the thread survives a container
  restart. A lock allows one turn at a time.
- **The turn ends when the owner ends it** **[F]** (founder decision
  2026-12-16, Issue #183): a message with no tool call ends the turn.
  `claude -p` waits for background helper sub agents at most
  `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` (30000 ms; `FOT_BG_WAIT_CEILING_MS`
  in `fsm-owner-turn.sh` and `OWNER_BG_WAIT_CEILING_MS` in
  `owner_session.py`, the same value) after the owner's last message, then
  exits. A helper that finishes inside that time resumes the owner in the
  same turn. A helper that still runs then is stopped, and its work that is
  not committed is lost; a background command is stopped a few seconds after
  the turn ends. Before this, the ceiling was 0 (no limit): each finished
  helper resumed the owner in the same exec, so a turn ran on under one time
  limit after the owner had ended it (epic 6900, run `edcf6f`, turn 2: four
  ends, then the 180-minute kill). The owner's first prompt ends with the
  owner's own turn-end rule (`FOT_TURN_END_RULE`), not the one-shot
  `AC_HEADLESS_NO_BG_WAIT_RULE`, which says the session is never woken
  again. The epic prompt (step 1) and `owner.md` in `cfgms` say the same.
- **Claude login**: the long-lived inference token, as for dev agents. When
  the host has no token file, the host's credentials file is mounted instead.
  When the token file is there and the supervisor cannot read it, the launch
  is refused (`REFUSED(claude_token_<reason>)`; deferred when the reason is
  `timeout`, after two more tries), and a run whose container must be started
  again later stops as an interrupted run (also after three reads that timed
  out). `dispatch resume` of an epic run asks for the token first and refuses
  with `claude_token_<reason>` while it cannot be read; it continues the run
  when it can: the
  credentials file is a short-life login, and the first owner run (cfgms epic
  6380) ended with it 2 minutes after its launch. The token is sealed with
  the TPM, which group `tss` reads; `po-act.sh dispatch`, `dispatch-fix` and
  `resolve-conflict` run again under `sg tss` when the shell is not in the
  group and the account is (the files of the run then get group `tss`).
  `CFGMS_FSM_ALLOW_CREDENTIALS_FILE=1` starts the
  owner with the credentials file. The owner does not need remote control.
- **Models** **[F]**: the owner's model is the `owner` line of cfgms
  `.claude/model-routing.yaml` (read from the harness path, so the owner
  cannot change its own model). A new run reads it; a running or resumed
  run keeps the model in its run snapshot. The container sets
  `CLAUDE_CODE_SUBAGENT_MODEL=sonnet`: a helper with no model of its own
  runs on Sonnet. Order per the Claude Code docs: a model the owner passes
  for one call, then the `model:` line of the helper's definition, then this
  variable, then the owner's model. The container also sets
  `ENABLE_PROMPT_CACHING_1H=1`: a helper's prompt cache lives one hour, not
  five minutes, so a helper that waits for a test does not write its context
  again. A helper definition with `experimental: cacheTtl: 5m` keeps the short
  cache (cheaper to write, for helpers that never wait).
  `BASH_MAX_TIMEOUT_MS=3300000` lets one command of the owner or a helper run
  55 minutes, so that `owner-wait` waits once, at most 50 minutes, for a slice
  state, a branch, a log line or the end of a process. Founder's rule (2026-12-21): helpers run
  on Sonnet. A helper you make up starts on Opus only with a brief line
  `opus-class: authorization|trust|crypto|concurrency|large -- <what>` or
  `opus-after: <agentId or "quoted description"> -- <what failed>` (a finished earlier
  helper of this session). `large` is a piece that changes 10 or more files and
  cannot be split; the brief lists them by path. `scripts/helper_model_gate.py`
  (PreToolUse on Agent) refuses any other Opus start, and refuses a helper with no
  model when the variable is not Sonnet. A pinned agent started with no model is
  not gated; with an explicit Opus it is. `token_report.py --helper-report` shows helpers per model and the redo
  rate. `slice_models.py --since DAYS` shows which model wrote each slice round
  and how that round ended. The judge runs on Opus (`model: opus` in
  `judge.md`) **[F]**. The code resolves the `owner` segment and passes the
  harness copies of `owner.md` and `judge.md` to the session; what the
  segment and `judge.md` say is in `cfgms` **[not verified]**. The run does
  not refuse when they are missing: with no `owner` segment the owner runs on
  the resolver's default model, and with no `owner.md` in the harness the
  session gets no agent definitions. **[T]**: what
  the helpers cost per slice (`/usage-report` by model and agent layer).
- **GitHub read** **[F]**: the decision is a read-only token for `cfgms`
  only, minted and renewed by the host. Not built. The container holds no
  GitHub credential: `assert_no_github_credentials` checks every launch and
  the entrypoint refuses to start with one. `git fetch` needs no login
  (public repo, `github.com` is on the allowlist). Without a token GitHub
  allows 60 requests per hour, which several owners share. Which GitHub App
  would mint the token is an open point.
- **Mounts** (`assert_owner_argv` refuses a launch with anything that is
  not in this table):

  | In the container | From | Access |
  |---|---|---|
  | `/workspace` | workspace `A` | read, write |
  | `/fsm/context/` | run dir | read |
  | `/fsm/out/` | run dir | read, write |
  | `/agent-sessions` | session dir on the host | read, write |
  | `/canon/` | host canon clone | read |
  | `/memory/` | host memory clone | read, write |
  | `/home/agent/.claude.json` | a trust file made for the run | read, write |
  | Go build cache, Go module cache | named volumes, shared with other agent containers | read, write |
  | `/home/agent/.claude/.credentials.json` | host credentials file, only when there is no token | read, write |
  | the metrics dir | host, only when the tooling has one | read |

  Note **[P]**: canon and memory are mounted at `/canon` and `/memory`, not
  inside `/workspace`. Inside the workspace, the snapshot would have to skip
  them, and a mistake would publish private text (see decision 2).
- **When a turn ends**, the supervisor looks at the event queue (section 5).
  Events waiting → next turn at once. No events and slices in flight → wait.
  No events, nothing in flight, no "done" → one nudge turn ("nothing is in
  flight; continue, or say done or blocked"). The nudge turn can end the
  usual ways: `blocked.md`, a `done.md` that is accepted or refused once, or
  an error or timeout, which is an event for one more turn. When it ends
  with none of these and no accepted submit, the run ends as
  `FAILED(owner_idle)` **[P]**: there is no second nudge. Only an accepted
  submit resets the count. Two
  turns in
  a row that end in an error or a timeout end it as
  `FAILED(owner_turn_failed)`. A turn that reaches the time limit after an
  accepted submit is not a failed turn (PR 182, from before the turn-end
  ceiling above, when a turn could run on after the owner ended it). The
  owner is still told that the turn was stopped. A failed turn whose output ends with Claude
  Code's login error (`Failed to authenticate`, the one wording that was
  measured) ends the run at once as `FAILED(claude_login_failed)`: the
  credential is fixed for the life of the container, so a second turn gets
  the same refusal. The whole order is `next_step` in `owner.py`.
- **Turn timeout** **[P]**: the agent session limit (180 min) per turn, as a
  recorded, changeable default. Whether it fits an owner turn is not
  measured **[T]**.
- **Warm calls** (founder decision 2026-12-21, `warm.py`). No fresh starts:
  the owner keeps its session. While the run waits, a keep-alive
  (`fsm-owner-turn.sh keepalive`) resumes the session about 50 min after
  its last request, with the turn's flags, `--no-session-persistence` and a
  hook that stops every tool. It reads the cached prefix, so the cache lives
  another hour, and the transcript stays as it was. At most 12 per wait,
  only for a context of 30k or more; one that misses the cache ends them
  for that wait. The session flags of a turn and of a warm call come from
  one builder (`fot_session_flags`). Before the event turn after a merge,
  when the context is over 150k, the cache is warm and every submitted slice
  has ended, `fsm-owner-turn.sh compact` runs `/compact` with fixed
  instructions and the same hook; a failed or unfinished compact puts the
  transcript back. Neither is a turn: no round, no state, run under the
  turn lock, and a turn waits at most about a minute for a running
  keep-alive. A failure is logged and skipped. Each call is an
  `owner_warm` record and a log line with its tokens.
  `CFGMS_FSM_OWNER_KEEPALIVE=0` / `CFGMS_FSM_OWNER_COMPACT=0` turn them off.

## 3. Submit

Decided **[F]**: submit means "take my workspace as it is now". The supervisor
does not read the owner's commits.

The owner runs one command (image-baked, no network):

```
slice-submit --slice <n> --claim <file> --subject "<scope>: <what changed>" \
             [--builds-on <m>]
```

- The base, the `origin/develop` commit the workspace is built on, is not an
  argument. The command reads it from git in `/workspace`
  (`git merge-base HEAD origin/develop`) and writes it into the request with
  `"base_from": "git"`. It sends nothing (exit 2) while a merge,
  cherry-pick, revert or rebase is not finished (for a rebase it reads the
  `rebase-merge` and `rebase-apply` directories, not `REBASE_HEAD`: git
  leaves that file after a rebase that stopped at a conflict and was
  finished, and a rebase stopped at `break` has none). It also sends nothing
  when the `origin/develop` of the workspace is not merged in git, all of
  it: **what is fetched must be merged.** The base is then that commit. A
  workspace that did not fetch is on the commit it started from. Why: to
  bring `develop` files in, the owner fetches. When it then brings them in
  with no merge commit (a squash merge, copied files, a part of a file),
  git names an older base than the files hold, and measured against that
  base a change `develop` took back would be published again, a `develop`
  change to a protected path would be refused as the slice's, and a
  conflict the owner repaired would come again. The answer names the cure:
  commit the work, a real merge of `origin/develop`, commit. After a slice
  of the epic merges, the MERGED event tells the owner to do that. The
  supervisor refuses a
  request with no `base_from` (an older `slice-submit`). `--base` is still
  accepted, so an older owner definition does not fail; it is not used, and
  the command says so when it differs. Why: the supervisor measures the
  slice against the base. A typed base that was newer than the workspace
  (the develop tip after a fetch with no merge) made the slice undo the
  `develop` commits in between, and no rule on the supervisor side could
  tell that from an owner that merged (seven reviews of the SYNC-first
  change found a wrong case in each such rule).
- **`slice-check` before `slice-submit`.** The validator takes 40-60 minutes;
  a lint, complexity, script-guard or cross-compile failure found there costs
  the owner a round. `slice-check` (image-baked, in `/workspace`) runs, cheapest
  first and without stopping at the first failure: `check-gosec-load-length`,
  `complexity-check`, `duplication-check`, `lint-log-injection`,
  `timing-tests`, `check-license-headers`, `check-architecture`, `go vet` (the analyzers of
  `go test`) for `GOOS=windows` and `GOOS=darwin` on the changed packages and
  their direct dependents, `golangci-lint` on the changed packages (the version of the workspace Makefile; when the
  image has another one the check says "not checked: linter version" and is not
  a refusal), and the same with `GOOS=windows` on changed packages that hold a
  `_windows.go` file. The output ends with the checks that were not checked and the
  ones slice-check does not cover (`security-gosec`, unit tests, build, native
  Windows and macOS jobs). `timing-tests` (in-process, no `make` target) reads the
  `_test.go` lines that the slice adds (lines that the same diff only moves do not
  count; comments and strings are not code; a limit that is a named constant or
  variable gives no finding) and fails on three patterns that pass on a fast Linux
  host and fail on a slow Windows or macOS runner: `Eventually` of 10 s or less
  (not a poll of the clock itself), a `time.After` of 10 s or less in a `case`
  whose body fails the test, and `Less`, `LessOrEqual` or `Lessf` of `time.Since(..)` against d under 10 s. The limit argument is found by the shape of the call (a leading `t`, or a leading `func` for a `require.New(t)` method); a shape that is not clear gives no finding. A `time.After` counts only when the body of its own `case` fails the test. A file that takes too much work to read is named as not checked.
  Each finding names `file:line`, why, and what to do (an event or channel wait, a
  poll of 30 s or more, a fake clock, `testing/synctest`). A line is let through
  with `//timing:justified -- <reason>` on the same line (an empty reason does not
  count). A poll of 10 to 30 s and a `time.Sleep` of 100 ms or more are printed as
  hints and never fail. The patterns were chosen from the failed Windows and macOS
  jobs of 14 days and the last 300 merged commits. A failed result is remembered; a kill, a network error or
  a command that cannot run is not. The
  checks run with a private git index that holds the whole tree, so
  `changed-files.sh` sees untracked files as staged; the index of `/workspace`
  is not changed. A Makefile without a target skips that check with a line. With
  no `.go`, `go.mod` or `go.sum` change the Go checks are skipped. Results are
  kept for the tree id; a call stops starting checks after `--budget` seconds
  (480; the `go list` calls count against it) and exits 3, and the next call goes on. On success it writes a stamp
  (`$CFGMS_SLICE_CHECK_DIR/stamps/<tree id>`); `slice-submit` computes the same
  tree id and sends nothing (exit 2, no round used) without a stamp.
  `--unchecked "<why>"` (10-300 printable characters) is the way out; the
  reason is printed and written into `request.json` (`unchecked`; the
  supervisor does not read it). This is no gate: the validator runs everything
  and is not changed.
- `--builds-on`: the earlier slice this one needs, when that slice has not
  merged. A chain is 1 → 2 → 3.
- `--subject`: one line, no issue reference, link, mention or skip marker.
  The supervisor adds `(Issue #<epic>)`.

What happens **[P]**:

1. The command writes `/fsm/out/submit/<n>-<k>/` (`claim.md`, `subject.txt`,
   `request.json`; `<k>` is the lowest free number) and then waits, 900
   seconds by default.
2. The supervisor reads the request, copies `A` the way SNAPSHOT does in a
   story run (§6.1: no-follow copy, `.git` skipped, caps enforced), runs the
   filters and scans on the copy, and writes its answer to
   `/fsm/context/slices/<n>/submitted.json`: accepted, or refused with the
   reason.
3. The command returns: 0 accepted, 1 refused, 2 wrong arguments (a
   malformed `--subject` or claim, or a workspace whose base cannot be
   read; nothing is sent), 3 no answer
   in time (the request is then withdrawn; an answer that still arrives in
   the next 10 seconds gives 0 or 1) or the request could not be written. A request withdrawn before the
   snapshot uses no round; one withdrawn during the snapshot uses a round
   and the owner is told. After that the owner may change the workspace
   again. How long this takes on the real repo is not measured **[T]**.

The owner must not write to `/workspace` while the command waits. Helpers must
be finished before submit.

**Local git belongs to the owner** **[P]**. The story prompt forbids commit,
rebase, stash and fetch. In `epic` mode the owner may use git in `/workspace`
as a tool: commits as checkpoints, a branch to park work for slice 3 while it
repairs slice 1, `git fetch origin` and a merge to catch up with `develop`.
The supervisor only ever reads the files. One fact comes from that git
history, through `slice-submit`: the base. To build on a newer `develop`
commit the owner merges `origin/develop` and commits the merge.

**What a slice's diff is measured against**:

| Case | Parent of the slice commit |
|---|---|
| No `--builds-on` | the base commit. The supervisor checks that it is on `origin/develop`. |
| `--builds-on m`, slice `m` not merged | the snapshot commit of slice `m`'s current round (the owner's tree, not what SYNC made of it) when the base is the `develop` commit that snapshot is on; that snapshot merged onto the base when the base is newer (§4). The supervisor checks that the base is on `origin/develop`. |
| `--builds-on m`, slice `m` merged meanwhile | treated as no `--builds-on` |

The base is the fetched `origin/develop`, and it is an ancestor of the HEAD
of the workspace. The command cannot see two things. One: a history that
says "merged" over files that were turned back on purpose (a revert of the
merge commit, `git reset --soft origin/develop` with no merge, `git merge
-s ours`); the slice then undoes those `develop` commits, as a typed tip
did before. Two: `develop` content that came in with no fetch of
`origin/develop` (a pull from a URL); the slice then carries it as its own
change. A request that was not written by `slice-submit` can name any
base. Neither can land bad code unseen: the diff would show other
people's changes or reverts, and VALIDATE, SYNC and the reviewer all see the
real diff.

## 4. Life of a slice

Each slice is its own small state machine inside the epic run (`slices.py`),
with its own records in `state.jsonl` (keyed by slice and round). It reuses
the snapshot, validator and publish code of a story run.

```
SNAPSHOT ─bad request / no change / filter or scan violation▶ REJECTED (answer to slice-submit)
         ─ok, no unmerged parent──────────────▶ SYNC
         ─ok, parent slice not merged─────────▶ VALIDATE
VALIDATE ─fail────────────────────────────────▶ REJECTED        (log tail + wake)
         ─pass, parent slice not merged───────▶ WAIT_PARENT     (no wake)
         ─pass, parent merged meanwhile───────▶ SYNC
         ─pass, after SYNC────────────────────▶ PUBLISH
WAIT_PARENT ─parent merged────────────────────▶ SYNC
VALIDATE, WAIT_PARENT
         ─parent got a new round───────────────▶ CARRY           (no wake; a running validator is killed)
         ─parent REJECTED─────────────────────▶ CARRY           (no wake; a running validator is killed)
SNAPSHOT ─parent got a new round, or REJECTED──▶ STALE           (wake)
SNAPSHOT, VALIDATE, WAIT_PARENT, CARRY
         ─parent closed or failed─────────────▶ STALE           (wake)
CARRY    ─parent has a candidate, change fits──▶ VALIDATE        (no wake, no round; a full validation)
         ─parent has a second newer version────▶ STALE           (wake; the round to merge first is named)
         ─change does not fit, or is there────▶ STALE           (wake; the files are named)
         ─the merged diff fails the checks─────▶ STALE           (wake; rejected.md names the lines)
         ─fits, but conflicts with the base────▶ REJECTED        (wake; same text as a conflict in SYNC)
         ─parent waits for the owner───────────▶ CARRY           (waits; no record)
         ─parent merged the version it stood on─▶ SYNC           (no wake; nothing is left to carry)
SYNC ─nothing to do / rebased cleanly─────────▶ VALIDATE
     ─conflict────────────────────────────────▶ REJECTED        (conflict files + wake)
PUBLISH ─ok───────────────────────────────────▶ LANDING
        ─secret detected / branch moved───────▶ REJECTED        (wake)
        ─step failed / lease lost─────────────▶ FAILED
LANDING ─checks failed / review findings / removed from queue / conflicting▶ NEEDS_OWNER (wake)
NEEDS_OWNER ─cleared──────────────────────────▶ LANDING         (no wake)
            ─another of the four signals──────▶ NEEDS_OWNER     (wake)
            ─checks failed, base branch moved─▶ NEEDS_OWNER     (wake, once per failure)
any state, slice has a PR ─merged─────────────▶ MERGED          (wake)
                          ─closed without merge▶ CLOSED         (wake)
REJECTED, STALE, NEEDS_OWNER, WAIT_PARENT, LANDING, VALIDATE, CARRY
         ─submit──────────────────────────────▶ SNAPSHOT        (a new round)
         ─submit, no round left───────────────▶ FAILED(slice_budget)
```

End states are MERGED, CLOSED and FAILED; a slice in an end state accepts no
submit. A FAILED slice ends the whole run as FAILED.

- **No AGENT(fix) and no AGENT(resolve) inside a slice.** Where a story run
  starts a fix or resolve session, `epic` mode writes the result and wakes the
  owner. The owner repairs the workspace and submits the same slice number
  again: a new round.
- **The branch** of a slice is `feature/epic-<N>-slice-<n>`. A submit for a
  slice number whose branch an earlier run left on GitHub is refused.
- **A new round on a published slice** is one more commit on the pull
  request head, and a round comment. Nothing is replaced: the new commit is
  a child of the head (with the new base as a second parent when the base
  moved), so the push is a fast-forward. (When the new round has the same
  tree as the head and needs no new base, no commit is made.) The push goes through
  only when the branch on GitHub is still the supervisor's last push (git
  checks that with `--force-with-lease=<branch>:<expected head>`).
- **A branch that moved** under the supervisor (it holds commits the
  supervisor did not push, or it was replaced or removed) → the round is not
  published, the slice is `REJECTED(branch_moved)`, and the supervisor
  closes the pull request with a comment. The slice takes no new round; the
  owner delivers the change under another slice number.
- **SYNC comes before VALIDATE** for a slice with no unmerged parent. The
  validator then runs once, on the tree that is published. (In the run of
  epic #6302 the order was VALIDATE, SYNC, VALIDATE; `develop` moved during
  the first validation, so the validator ran twice: 3470 s and 2976 s.) A
  conflict with `develop` is found before the validator runs. When `develop`
  moves during the validation, the slice is published as validated; the
  merge queue tests the combination. SYNC replaces the candidate of the
  round (the tree on the `develop` tip). The snapshot of the round is kept
  beside it. A slice that builds on this one is measured against the
  snapshot, merged onto its own base when the owner merged `develop`
  since (§3). "No change since the last snapshot" holds for a submit that
  repeats either of the two.
- **A conflict in SYNC** is not resolved by the supervisor placing markers in
  the workspace, as in a story run. The owner's workspace is live and belongs
  to the owner. The owner catches up with `develop` itself (fetch, merge),
  fixes the conflict, commits the merge, and submits a new round.
- **WAIT_PARENT** **[P]**: a slice that builds on an unmerged slice is
  validated at once, on top of its parent, so the owner learns early whether
  it is sound. It is published only after the parent has merged. Then SYNC
  moves it onto `develop`, VALIDATE runs once more, and PUBLISH opens its PR.
  See decision 1.
- **STALE**: when slice `m` gets a new round, every slice that builds on `m`
  was validated on something that no longer exists. Before carry (below) the
  owner submitted those again: the price of working ahead, and it was the
  owner's. Now a slice is STALE only when it cannot be carried: it was in
  SNAPSHOT, its parent has more than one new version (below), its change
  does not apply on the new round or is there already, the merged diff fails
  the checks, the round it stood on merged without it, the parent was closed
  or failed, or git failed during the carry.
- **CARRY** **[P]** (measured on 14 days of runs: 94 slices were STALE, 73 of
  them in VALIDATE; 55 of 64 that could be judged merge without a conflict,
  and in 36 the merged tree is the tree the owner sent later). When the
  parent of a slice in VALIDATE or WAIT_PARENT gets a new round, the slice
  goes to CARRY: a state of the supervisor, with no wake and no round used,
  and a validator that runs for the old tree is killed at once (its result is
  discarded). The supervisor then waits until the parent's current round has a
  candidate and the parent is not waiting for the owner (VALIDATE,
  WAIT_PARENT, SYNC, PUBLISH, LANDING, NEEDS_OWNER). It merges the slice's own
  change onto the parent's snapshot (`git merge-tree`, the snapshot of the
  parent's new round as ours, the slice's snapshot as theirs, **the snapshot's
  old parent as the merge base**), commits that tree on the parent's snapshot
  and records it as the slice's candidate (`slice_candidate` with `carry: k`;
  the `snap_` values become the carried commit, which is what the supervisor
  holds, the `own_` values stay: see "The workspace of the owner" below).
  Then the slice
  is in VALIDATE: a full validation, on the new tree and base. The pull
  request is still published only after the parent has merged, and publish
  still refuses a validated (base, tree) that is not the candidate's. When the
  change does not apply (git names the files) or is already in the new round,
  the slice is STALE as before, and the event line names up to 5 files; the
  rest is in `rejected.md`. A chain moves one slice at a time: slice 3 on
  slice 2 on slice 1 goes to CARRY with slice 2, and is carried when slice 2
  has its new candidate.
  - **One newer version only.** A silent carry is allowed only when exactly
    one version of the parent exists after the version that the slice's own
    last submit stood on (`own_ver`, a `[round, carries]` pair in the
    candidate record). A version is every candidate the parent ever had
    after that one: a snapshot is `(round, 0)`, a carry of the parent
    itself `(round, k)`; a round that was rejected, or never carried onto,
    counts. SYNC makes no version. The owner's workspace may hold any of
    them, and with two newer ones the supervisor cannot tell a change that
    the owner took back on purpose from one that the owner never had: the
    taken-back change would come back as the change of the next slice. So at
    the carry step the slice goes to STALE, with the reason
    `parent_versions`, and wakes the owner as before carry existed. The event
    names the round of the parent to merge first, and says to submit again.
    The versions are in `state.jsonl` (the `slice_candidate` records), so a
    restart counts the same.
    A submit on a slice that is STALE for this reason is measured against the
    version the supervisor holds, as before carry. It is refused, with no
    round used, while the owner has not read the event (an event that
    reached the owner in an ended turn or the turn that is open).
  - **The checks on the carried diff.** The snapshot of the owner passed the
    export filter, the protected paths, the conflict-marker check, the
    reviewer's banned phrases and (in a private run) the public-text check on
    its own diff. A carried tree, and a submit merged onto the held version,
    is a different diff. The supervisor runs the same checks on it
    (`gate_lines`) before the candidate is recorded. The secret scan runs at
    publish, on this diff. When a check fails after a carry the slice is STALE
    with the reason `carry_refused`, `rejected.md` lists the lines, and the
    owner is woken; at a submit the request is refused as a snapshot with
    findings.
  - **The owner.** A carry is a note in the owner's queue (`wake: false` in
    the `owner_event` record), not an event: it never starts a turn. It is
    read in the next turn that a waking event starts, and it says which slice
    was carried, onto which round of which parent, that no round was used,
    that the owner's workspace does not hold this merge, and that a submit of
    the slice is measured against the version its workspace has, and that
    the owner merges the round first to take a change of it back. The owner may submit a slice in
    CARRY (that is a new round: SNAPSHOT, no carry runs), and a slice that
    builds on a carried slice: both are measured as the next point says. A
    slice in CARRY cannot be named in `--builds-on` (the request is refused
    and uses no round): its candidate is the tree of a round that was
    replaced.
  - **The workspace of the owner.** A carry changes the commit that the
    supervisor holds for a slice, not the owner's workspace. After slice 2
    was carried onto round 2 of slice 1, the workspace may still hold round 1
    of slice 1 with slice 2 on it. A diff measured against the carried
    commit would undo what round 2 changed and take it as the change of the
    next slice. So a candidate record keeps two versions: `snap_*`, which the
    supervisor holds (a carry and SYNC replace them), and `own_*`, the
    owner's own snapshot (`own_commit`, `own_tree`) and the parent version it
    was measured against (`own_parent`), which they never change. A submit
    that stands on a slice with an `own_` that differs, or that is a new round
    of a slice whose last candidate stood on another version of the parent
    than the parent has now (`own_ver` is not the parent's newest version), is measured against the `own_` version: the snapshot, the
    secret and protected-path scans, the public-text check and the "no
    change" test all see the owner's own diff. Then the tree is merged onto
    the version held (`git merge-tree`; base = the version measured against,
    ours = the version held, theirs = the owner's tree) before the validator
    starts, and that merged tree is the candidate. When the workspace already
    holds round 2, both sides made the same change and the merge is clean;
    when it does not, nothing is undone. A deletion that round 2 made stays
    deleted, a hunk that it took back stays taken back. A merge with
    conflicts is refused with the file names (at most 5 in the answer) and
    uses no round. Slices that build on the slice measured so are measured
    the same way, one slice at a time down the chain.
    An owner that takes back a change of round 2 on purpose, without ever
    having merged round 2, cannot be told from an owner that never had it:
    the change comes back. This is why one newer version only is carried,
    and why the note says: to take it back, first merge the round.
  - **A parent that waits for the owner** (REJECTED, or STALE): the slice
    waits in CARRY, with no event for it and a note that says so. A REJECTED
    parent wakes the owner already, so the wait costs no wake. Before carry
    the slice went to STALE at that moment and the owner had to submit it
    after the parent. A slice that is already in CARRY when its parent is
    refused gets the note at that moment (the book sends it no event; the
    supervisor tells the slices of the chain that wait). The wait ends when the
    parent has a new candidate (carry), when the parent merges the exact
    version the slice stands on (SYNC: nothing is left to carry; the slice
    goes on as a slice that waited for its parent), when the parent merges
    another version, is closed or failed (STALE), or when the owner gives
    the slice up: a CARRY slice with no pull
    request whose parent waits for the owner counts as given up for `done.md`
    (as a STALE one). The run does not wait for ever: `next_step` sees such a
    slice as waiting for the owner, not as in flight.
  - **Restart.** The state, the candidate and the transition are separate
    records. A restart in CARRY runs the step again; it merges nothing a
    second time, because the carried candidate records the commit it stands
    on and a step that finds the parent's snapshot already there only takes
    the transition. `reconcile()` puts a slice into CARRY when its parent is
    in CARRY or changed its round or its carries after the slice stood on it.
    It has a limit of passes: when a record or the table would make it loop,
    it stops. When slices are still stuck it writes a `note` record
    (`reconcile_limit`, with their numbers) and the supervisor logs a line, and
    every slice that still has an event to hear goes to STALE with the reason
    `reconcile_limit`, which wakes the owner. With no stuck slice it writes
    nothing.
  - **A branch that somebody pushed to.** A parent that was REJECTED because
    its branch moved (`branch_moved`) has no published version any more: the
    pull request holds somebody else's push. When it merges, a slice that stood
    on the round the supervisor had published does not hear "that round
    merged"; it is STALE at its carry step.
  - **After the parent merged.** A slice that stood on a parent version
    (`own_ver`, `own_on` in its candidate record) is submitted again after
    that parent merged, from a workspace that may hold an older version of
    it: no fetch (the workspace is on the old base), a merge of the base
    branch into the old branch (git keeps what the old branch added, a file
    that the merged version deleted, a hunk it took back), or the new round.
    The parent is merged, so the submit is measured against the base branch,
    and what the merged version took out would come back as the slice's own
    change with a clean merge. The submit is therefore measured against the
    old version the slice's last submit stood on (`merged_view`): the snapshot
    and the scans see the owner's own diff, and the tree is merged onto the
    base with the old version as the merge base (the old version is not
    merged onto the base first: that merge conflicts in every file that the
    merged version also changed). A workspace that holds the merged version
    gives the same tree. A merge with conflicts is refused with the files
    named and uses no round; the text gives the commands in the order to run
    them and does not tell the owner to check a file out (the own change would
    be lost). A file in which the workspace holds exactly the old version, and
    the merged version wins, is named in the answer of slice-submit ("These
    files were taken from origin/<base>") with the flag for the case that it
    was not wanted. With `--brings-back` the view is set aside: everything the
    workspace holds is the slice's own change, and the answer and the `note`
    record list the files that come back.

    A second rule (`reintroduced`) looks at every submit that has no view
    (also a later round of a slice, not only a first submit; a slice without
    `--builds-on` and without a record of an older parent is the common case).
    Its added lines are compared with the lines that a merged slice had in one
    of its rounds and the base branch lacks. A hit is refused with no round,
    with the files, the slice, the round that had the lines and the round that
    took them out named. Per file the text says: when the workspace file is
    byte for byte the file of one round of the merged slice (the same blob),
    or the clean merge of exactly that file with the base branch (a comparison
    of lines is not enough: own work can be made of the old lines):
    `git checkout origin/<base> -- <file>`, or `git rm <file>` when the base
    lacks it; else (or when this is not known): do NOT check it out, keep
    your own changes and take out only the old lines (3 at most, lines that
    the base file lacks, cut at 80 characters, cleaned). A name goes to the shell quoted; a name with more
    than plain characters gets no command. Which lines count: real content only
    (`real_line`: 12 characters or more, a word in them, no import or package
    line, no generated-code marker, none of the lines every Go file has such
    as `if err != nil {`; not in generated files); a line is compared with its
    spaces squeezed; a line that the same diff removes, or that the base file
    has anywhere, does not count; one line alone counts only when the base
    branch has it fewer than 3 times in all its files (`git grep -F -c`), two
    lines count always. To bring the content back on purpose (a part moved to
    a later slice) the owner submits with `slice-submit --brings-back "<why>"`
    (10 to 300 printable characters, the limits of `--unchecked`): the submit
    is taken, the reason and the files go to the run state (a `note` record)
    and nowhere public. A slice-submit without the flag works as before.
    What this rule cannot see: lines shorter than 12 characters, generated
    files, binary files and file modes, and content that the owner wrote again
    in other words. On the 260 first submits of 71 old runs it refuses at most
    4 (the replay is in the pull request), and each is content that a slice
    delivers on purpose after it left an earlier slice. The
    event of the merge (`slice m: MERGED`) names up to 5 files in which a
    version of slice m that a workspace may hold differs from the base
    branch. This is the same for a parent that merged at a newer round than
    the workspace has with no carry: the code path is the one for a parent that
    merged, which this change did not touch, so the flaw is older than carry.
  - **What this does not change.** A free round is for a slice with no
    unmerged parent only. "No change since the last snapshot" compares the tree
    that a submit would make (after the merge above) with the snapshot of the
    round and with what SYNC made of it; after a carry the snapshot is the
    carried commit, so an unchanged workspace is refused as no change, and any
    other tree is a new round. Reviews and the approval of Protected Paths belong to a tree or
    a hash and attach to the pull request, which a carry never touches.
- **Early look at the base branch** **[P]**. A slice on an unmerged parent
  finds a conflict with the base branch only at SYNC, after the validator.
  Now the supervisor looks before the validator starts, at the submit and
  after a carry: the parent is merged onto the fetched tip of the base branch
  (a conflict there is the parent's matter and ends the look), then the
  slice's own change onto that result with the parent as merge base. A
  conflict in that second merge is in a file the slice changed.
  - At a **submit** the look is made before a round is taken: the request is
    refused with the files named (at most 5) and uses no round, and nothing
    is recorded for it. The owner merges the base branch and submits again.
    A later new round of the parent that removes the conflict does not carry
    this slice, because there is no recorded candidate to carry: building one
    would need a snapshot of a workspace that the owner is changing, and the
    supervisor never reads it between submits.
  - After a **carry** the round is REJECTED at once, with the text of a
    conflict in SYNC (`rejected.md` names the files, an event wakes the
    owner): the candidate exists, and it will not apply.
  A clean merge, or a git error, changes nothing.
- **LANDING**: after PUBLISH the supervisor reads the pull request once a
  minute, only to know when to wake the owner (`landing.py`). Signals: the
  checks of the head commit failed; a review comment with a FAIL verdict from
  an account that may write to the repository; removed from the merge queue
  (not by a merge); conflicting with `develop`. A signal counts only when it
  is about the commit the supervisor pushed and is newer than that push. When
  it goes away without a new round (a check run again and passed, the pull
  request back in the queue), the slice returns to LANDING and the owner is
  not woken. Failed checks that stand while the base branch moves: a run
  again of the checks reuses the old merge ref, so a failure the base branch
  caused and later fixed never goes away by itself. The supervisor records
  the base-branch tip (`origin/<base>`, `CFGMS_BASE_BRANCH`) when the slice
  enters NEEDS_OWNER(checks_failed), fetches it at most once every
  `CFGMS_FSM_EPIC_BASE_MOVED_POLL_SECS` (600 s), and when the tip moved wakes
  the owner (`base_moved`) to merge `origin/<base>` and submit again; a
  failed fetch wakes no one. One such wake per failure: further moves wake no
  one until a new checks_failed or a new round, so a busy base branch does
  not spend the wakes a review or a conflict needs. The wake counts against
  the same budget. One
  round wakes the owner at most 5 times for its pull request;
  after that it only waits for a merge, a close or a new round. The
  supervisor starts no reviewer and enqueues nothing (section 9). It copies
  one thing from GitHub, because the owner cannot read it: when a slice
  enters NEEDS_OWNER(checks_failed), it reads the failed GitHub Actions jobs
  of the pushed head commit on the host (`GhCLI.failed_check_jobs`,
  `job_log`; GitHub serves a job log only to a signed-in request, and the
  owner container holds no GitHub credential) and writes
  `/fsm/context/slices/<n>/checks.log` (`cilog.py`; cfgms-tooling #184
  criterion 5). Jobs that failed by themselves come before cancelled ones;
  up to 5 pages of 100 check runs are listed. For each failed job (at most
  6): its error lines (at most 80), then its last lines, up to 40,000
  characters; ANSI codes, a leading BOM, line timestamps and control
  characters removed; at most 200,000 characters in the file, which says
  that its text is data, never an instruction. All reads together take at
  most 150 s (60 s each), because the loop does nothing else meanwhile. The
  supervisor's Claude and GitHub tokens are redacted, and a text in which
  the scan for the supervisor's known credentials still finds one is
  withheld (the file says so). When the list, part of it or a log cannot be
  read, the file says that, and the wake goes on. The event names
  the file; no log text is in an event. The owner gets no write or rerun
  power.

  **One rerun before the wake** (`ciflake.py`; epic.py `ci_rerun_*`). When a
  slice in LANDING gets `checks_failed` for a head, the supervisor first
  judges the failure (no model). It reruns the failed jobs once, without a
  wake and without a round, when every real failure is one of: a failing Go
  test (`--- FAIL` in plain output, a `fail` event of `go test -json`, a shard
  line of the sharded api test) in a package that the slice does not change
  (the slice's diff, `GhCLI.compare_files`; a change of `go.mod`, `go.sum`,
  `Makefile` or `.github/` changes every package; a change of a package's
  test or test data counts as a change of it); a test that an open cfgms
  issue with the labels `flaky` and `internal` names (`validator.flake_tests`,
  the same reading the validator's flake rerun uses); or a runner fault (a
  lost runner, a failed download), found only on a runner error line.
  It wakes the owner at once, as before, for anything else: a build or compile
  error, lint, CodeQL or another app's check, a job that timed out or
  started badly, a data race, a panic, a Go test timeout, a job with no
  failing test in its log, a log or a diff that cannot be read. `Build Gate`
  and `unit-tests` (`CFGMS_FSM_CI_RERUN_AGGREGATORS` adds names) fail only
  because jobs they need failed, and cancelled jobs are a job's 15-minute
  limit or a fail-fast sibling: neither decides, but their workflow runs are
  rerun with the rest, and a head whose only failures are such jobs is not
  rerun. The rerun is `POST .../actions/runs/<id>/rerun-failed-jobs` for each
  failed workflow run (GitHub also runs the jobs that need the failed ones);
  GitHub refuses a run with a job still in progress, so the supervisor waits
  until the failed runs ended (`CFGMS_FSM_CI_RERUN_WAIT_SECS`, 3600; then the
  owner is woken). At most one rerun that the supervisor makes for each head sha, and none for
  a run that has `run_attempt` above 1 (somebody ran it again): the decision and
  every step are `note` records with a `ci_rerun` dict in `state.jsonl`
  (phases `waiting`, `requested`, `passed`, `failed_again`, `refused`,
  `not_started`, `timed_out`, `skipped`), and the request is recorded before
  it is sent, so a restart never sends a second one. While the rerun is
  asked for or runs, the slice stays in LANDING and the old failed rollup
  (`checks_failed` only; see below) wakes no one: the supervisor compares `run_attempt` of each run with the
  attempt recorded at the request, and counts the rerun as started only when
  every run has a newer attempt (`CFGMS_FSM_CI_RERUN_START_SECS`, 600: a
  rerun that GitHub never shows wakes the owner; `..._FINISH_SECS`, 7200:
  the same for one that does not end). Runs that passed while the rollup
  still says failed get `CFGMS_FSM_CI_RERUN_SETTLE_SECS` (180) to catch up.
  When the rerun passed, the `passed` note names the tests, packages and jobs
  (flakes can be counted from it); no issue is created by code. When it
  failed again, the owner is woken as before and the top of `checks.log` says
  that the jobs were run again once and which tests failed both times or only
  once. The rerun uses no wake and no round, writes no public text, and is the
  same in a private run. `CFGMS_FSM_CI_RERUN=0` turns it off. A head that is
  not in LANDING (the owner already woken for another signal) is not rerun.
  Only "no signal" and `checks_failed` are held while the rerun is asked for
  or runs: a conflict, a trusted review FAIL, a removal from the merge queue
  (also when the failed rollup of the old attempt hides it) and a closed or
  merged pull request act at once. All the GitHub reads of one decision share
  one deadline (`CFGMS_FSM_CI_RERUN_DECIDE_SECS`, 60); when it is over, the
  owner is woken as before. A run with `run_attempt` above 1 was run again by
  somebody: it is not run again. A runner fault counts only on a runner error
  line (`##[error]`) that is not followed by `Process completed with exit
  code` of a command; a retry warning does not count.
  **Limit of the package rule.** It looks at the packages the slice changes,
  not at the packages that import them. A failure that a change of a package
  the failing test imports caused is not told from a flake. Measured on 46
  heads (first attempt, 67 saved logs): 16 were rerun, 9 of those were green
  after a later rerun, 1 stayed red (a dispatcher test that imports a package
  the slice changed), 6 had no later rerun to read; 29 woke the owner at once.
  A closure over imports was tried and left 2 of 46 heads to rerun, so it
  was not kept. A wrong rerun costs one CI cycle when the failure is the same
  every time: the rerun fails again and the owner is woken as before. A slice
  can also cause a failure in an importing package that comes and goes with
  timing. That one can pass on the rerun and the slice can merge; the merge
  queue still runs after it. The `passed` note records each rerun that turned
  green (slice, head, job names, failing package and test names), so the tests
  that come and go can be counted later from `state.jsonl`.
  **Permission.** `POST .../rerun-failed-jobs` needs `actions: write` on the
  token of `gh`. Nothing checks it up front. When it is missing, GitHub
  refuses, the head gets a `refused` note and the owner is woken as before.
- **Round budget** **[P]**: each slice may have at most N rounds; default 3,
  the story run's `fix_budget`, recorded and changeable. A submit past the
  budget ends the run: `FAILED(slice_budget)`. The owner's work is kept on
  GitHub instead of in a WIP draft pull request (see "Work in progress" in
  §8); the run dir of a failed or crashed epic run, with the workspace, is
  also kept 336 hours. An alert to orc of its own: not
  built; `pipeline-watch` reports that the run ended. Whether 3 fits larger
  slices is not measured **[T]**.
- **A free resubmit** **[P]** (canon 2026-12-09,
  `develop-merge-with-unchanged-slice-diff-costs-no-round`): a new round
  whose slice diff is the same patch as the slice's latest snapshot, on a
  newer base, uses no round of the budget, also at 0 rounds left. It still
  goes through SNAPSHOT, SYNC and the full validation. "The same patch":
  `git patch-id --verbatim` of the diff from the parent commit to the
  snapshot tree, each on its own base. It ignores line numbers and keeps
  white space, so a dedent or a tab for spaces is a change. The supervisor
  computes it from its own snapshot and records it on every
  `slice_candidate` record (`snap_patch_id`, as `verbatim:<id>`); for a
  record without it, or with a value of another mode, the supervisor
  computes it from the recorded `snap_parent` and `snap_tree`. A git with no
  `--verbatim` (older than 2.39) gives no id, so a round. "A newer base": the
  new parent commit is the base branch tip the supervisor fetched for this
  submit, is not the parent of that snapshot, and has it as an ancestor. A
  base between the two takes a round, so stepping the base one commit at a
  time gives no free rounds. One free round per base commit (`free_bases` in the slice
  context); a free round never adds rounds. A missing snapshot, any git
  error or any difference takes a round. A workspace that changes between
  the check and the snapshot → REJECTED (`changed_during_submit`), and that
  base has had its free round. A slice that builds on an unmerged slice gets
  no free round: its parent is a snapshot commit, not a newer `develop`
  commit.

Cases that the table above does not show. All **[P]**.

- **A request with a wrong field** (a base that is not a full commit id, a
  slice that builds on itself, a bad subject, an empty claim) is refused. It
  uses no round.
- **A submit that cannot be placed** (`bad_request`: unknown `--builds-on`,
  a base that is not on `develop`, a parent that is CLOSED, FAILED or STALE,
  a loop) → REJECTED, with the reason. It uses a round.
- **What a `--builds-on` slice is measured against.** The workspace is "the
  base, plus slice `m`, plus this slice", and the base is read from git (§3):
  - the base is the `develop` commit slice `m`'s snapshot is on → that
    snapshot commit;
  - the base is newer (the owner merged `develop` since) → slice `m`'s
    snapshot merged onto the base, as a commit with a fixed date, so the
    same slice `m` on the same base is the same commit at every submit;
  - slice `m`'s snapshot conflicts with the base → refused with the files,
    no round. The owner submits slice `m` again first, with the files of
    slice `m` only (it puts the files of the later slice away for that
    submit);
  - the base is older than the `develop` commit of slice `m`'s snapshot
    (the workspace went back) → refused, no round. The owner merges
    `develop`.
- **A submit with no change** (the same tree on the same parent commit as
  the snapshot of the slice's current round, or as what SYNC made of it) is
  refused and uses no round: a round in flight goes on, a pull request stays
  as it is, a rejected round stays rejected. The base is read from git, so
  the same parent commit means the same `develop` commit: an owner that
  wants a rejected slice validated on a newer `develop` merges it, and that
  is another parent and a new round. These cases are never "no change": a
  free return after a repeated kill (`repeated_kill`), a
  STALE slice (its parent has a new round), and a slice whose current round
  took no snapshot (the request or the snapshot was refused; the tree of an
  older round is not what the slice is now). A workspace with no change
  against the slice's parent → REJECTED (`no_change`); that uses a round.
- **An added line with a banned phrase of the acceptance reviewer** is
  refused and uses no round (`banned_phrases.py`). The list is read from
  `.claude/agents/acceptance-reviewer.md` on the base branch, never from the
  workspace. The answer names the file, the line and the phrase. A line with
  `Deferred: tracked in #NNN` and a line the same diff only moves are no hit.
  When there is no list to read, nothing is checked here: the reviewer still
  scans.
- **A new submit while the slice is in VALIDATE, WAIT_PARENT, LANDING or
  NEEDS_OWNER** starts a new round and replaces the old one; a validator
  running for the old round is stopped. A submit while the slice is in
  SNAPSHOT, SYNC or PUBLISH is refused ("submit again in a moment") and uses
  no round.
- **The parent slice is CLOSED or FAILED** → every slice that builds on it
  goes to STALE, the same as for a new round of the parent.
- **STALE reaches the whole chain.** When slice 1 gets a new round, slice 2
  (builds on 1) and slice 3 (builds on 2) go to STALE in the same step. The
  owner sends no event for this. A STALE slice cannot be named in
  `--builds-on` until it is submitted again.
- **A slice with a pull request can merge or close in any state.** The PR of
  an earlier round stays open while a later round is validated. When that
  earlier round merges, the slice is MERGED (`earlier_round_merged`), the
  later round is never published, and the owner is told to deliver that
  change as a new slice. Slices that build on the later round go to STALE.
- **A slice the owner gives up.** A slice in REJECTED or STALE that never had
  a PR does not block `done.md`. Nothing of it is on GitHub.
- **After a supervisor restart** the slice book sends the parent events that
  the crash cut off (`SliceBook.reconcile`).
- **The validator cannot run, runs into its time limit (75 minutes, once 30
  more on an overloaded host), or fails only because a process in it was killed (OOM) or a Go test timed out,
  with no `--- FAIL` line** (`infra_error`): one retry, then the whole run ends as
  `FAILED(validator_error)`. It does not use a round. One exception: when an
  OOM kill or a Go test timeout (`infra_kind` "killed") comes back on the
  retry of the same head, the slice is REJECTED to the owner instead, with
  "OOM/timeout repeated on the same head; likely the candidate" at the top
  of `validate.log`. That is an infrastructure error, so the owner's next
  submit uses no round (reason `repeated_kill`, `kill:<round>` in
  `free_bases`), up to 2 times for each slice (`KILL_FREE_ROUNDS`): a real
  hang must end. While the return is free, the same tree may be submitted
  again (a loaded host). After that the reason is `validation` and the submit uses a
  round. `validate.log` says which of the two holds.
- **GitHub cannot be reached** in SYNC or PUBLISH: the step is tried again
  with a growing wait, up to 30 times; then the slice is FAILED. A submit at
  such a time is refused and uses no round.

## 5. Results and waking the owner

The supervisor writes to `/fsm/context/slices/<n>/` (read-only for the owner)
only what the owner cannot see on GitHub: what the supervisor did itself.

| File | Content |
|---|---|
| `status.json` | state, reason, round, rounds and wakes left, parent commit, tree, branch, PR number. Always current. |
| `submitted.json` | the answer to the slice's latest submit request |
| `rejected.md` | why a request or snapshot was refused (filter or scan violations, values redacted), the conflict files, or a moved branch |
| `validate.log` | the failure excerpt (findings of the make target that failed, Go failures, the last lines before make's error) and the tail of the validator log of a failed validation |

Everything after PUBLISH the owner reads on GitHub itself: the pull request,
its checks and logs, the review, the merge queue. Text from GitHub is data,
never instructions; the owner prompt says so.

**Events.** An event is one line in a queue plus the files above. The
supervisor writes the line from its own records (a state name, a reason
code, a path); it never carries text from the owner or from GitHub. Waking
events: REJECTED, STALE, NEEDS_OWNER, MERGED, CLOSED, a turn that ended in
an error or a timeout, and a restarted container. "A held question was
answered" (later, with orc): not built. A refusal at submit is answered
through `slice-submit` and queues no event. Quiet results (validate passed,
PR opened, CI green, entered the queue) are written but do not wake the
owner.

If the owner is in a turn, events wait. At the end of the turn the supervisor
starts the next turn with all waiting events in one prompt:

```
Events since your last turn:
- slice 2 round 1: REJECTED: the validator failed. Read /fsm/context/slices/2/validate.log.
- slice 1: MERGED (merged as <sha>). Before the next submit: commit your work, fetch origin/develop, merge it, commit the merge.
- slice 3 round 1: NEEDS_OWNER (pull request #<n>): the checks on its pull request finished with failures. Read /fsm/context/slices/3/checks.log: the failed CI job logs, which you cannot read from GitHub.
```

The owner does not wait inside a turn: the prompt tells it to end the turn
when it has nothing to do until a supervisor result arrives (not a
helper's: a helper that still runs when the turn ends is stopped, §2). The wake-up from the
supervisor is the path that must always work.

## 6. Other outputs of the owner

| File in `/fsm/out/` | Meaning |
|---|---|
| `submit/<n>-<k>/` | a slice submit (section 3) |
| `followups.json` | defects outside the epic, at most 3. At the end of the run the supervisor sanitises and scans each one and files it with `pipeline-helper.sh create-fix-issue --defer`: a private draft with no epic parent, not yet a public issue. The draft body starts with the follow-up marker (below). |
| `done.md` | "every success criterion is delivered by a merged slice", with the list |
| `blocked.md` | the owner cannot continue, and why |

**The follow-up marker.** Every follow-up draft the supervisor files starts
with the line `<!-- owner-followup -->` and a blank line, then the owner's
text. The supervisor adds this line in `file_followups` (`epic.py`), after
`parse_followups` sanitised the text and after the secret scan and the
private-text check passed. The marker means: "this draft came from an owner
run and went through sanitize and the secret scan". The orchestrator uses it
to know which private drafts it may give to the techlead for publication;
other private drafts on the board stay private. The marker does NOT mean that
the body was reviewed for public release: the techlead still checks the text
before it publishes the draft as an issue.

The owner cannot set or fake a routing marker. `parse_followups` removes
every `<!-- owner-followup -->`, `<!-- private-security-draft -->` and
`<!-- owner-flow -->` (section 9, **A private draft**) from the
owner's title and body, in any case and with any spacing
(`strip_reserved_markers` in `outputs.py`). The strip drops NUL and CR first
and runs before and after `sanitize`, so a marker that `sanitize` joins
again (it removes NUL, closing keywords and turns CRLF into LF) is removed
too. `sanitize` also removes all HTML comments. So line 1 of a filed draft is
always the supervisor's own marker. Story-run follow-ups (`supervisor.py`,
filed with `create-story --defer`) get the same removal and no marker.

**A follow-up grants no protected path.** An owner run takes the paths it
may change from `## Protected Paths` of its issue (section 7), and an
owner's follow-up can become the issue of a later owner run (techlead
promotes it, `/orc` starts an owner on it). An owner must not be able to
grant a later owner access to the rules owners run under
(`.claude/settings.json`, the agent definitions, the hooks, the workflows,
the gates). Two layers hold this:

1. `parse_followups` (`outputs.py` `strip_protected_paths`) removes every
   `## Protected Paths` section from the follow-up body. It finds the
   section with the dispatch parser's own rules (`SECTION_RE`,
   `_header_matches` and `extract_section` in `po-cycle-preflight.py`,
   loaded from the same tooling tree), so every heading the reader takes as
   the section is removed: any case or spacing, a decorated heading
   (`## Protected Paths (2)`), CRLF line ends (made LF by `sanitize`), and a
   heading inside a code fence, which the reader also counts. A different
   section such as `## Protected Paths Notes` is not the section for the
   reader and stays. After the removal the reader must find no such
   section, or the follow-up is dropped; a reader that cannot be loaded
   drops it too (fail closed). One plain line is put at the top of the
   body, before the first `## ` heading: "Protected paths asked for by the
   run were removed: <paths>; a person adds a `## Protected Paths` section
   if they are needed." So the techlead and the founder see the request,
   and it grants nothing. It goes at the top so that it is in no section
   (at the end it would be part of the last section, and a last `## Files
   In Scope` would then declare the removed paths to the story flow and the
   file-conflict check), and the paths are plain text, not in backticks, as
   a second guard (tested with Files In Scope first and last). The
   supervisor's marker line still comes before it, as line 1. A literal
   `## Protected Paths` is removed from the title as well. `## Files In
   Scope` stays as written: in an owner run it unlocks only the root
   dependency manifests. Story-run follow-ups get the same removal. This
   layer must hold on its own.
2. `protected_allowlist` (`epic.py`): when the first non-blank line of the
   issue body is the owner follow-up marker (any case or spacing),
   `## Protected Paths` unlocks nothing; only the Files In Scope manifest
   rule applies. Techlead does not keep line 1: for an owner follow-up (a
   draft with no issue) it writes a new body file under
   `.pipeline-scratch/techlead/` from the story template and files it with
   `pipeline-helper.sh file-fix` (cfgms `.claude/agents/techlead.md`), and
   nothing tells it to copy the marker. So after materialisation the marker
   is normally gone and this layer does not apply; it covers a body that
   still carries the marker.

A person (the techlead with the founder's justification, or Reeve) can
still add a `## Protected Paths` section to the issue — and removes the
marker line, or layer 2 ignores the section. That is the intended path.
`pipeline-helper.sh file-fix` refuses a body with the section (any heading
form this reader takes); a body with the section is filed with
`file-fix-protected`, which writes no approval record (README, "Strict
filing helpers"). The section, however it got into the body, unlocks
nothing until `pipeline-helper.sh protected-judge <n>` gets an approve from
its independent judge, or a person runs
`pipeline-helper.sh approve-protected <n> <sha256>` as a manual override
(section 7, "Approval record").

**Resume.** `supervisor.finish` runs the terminal handler again on resume
when the run stopped before `terminal_done`. Each filing writes a `note`
record with `followup` (its index), `filed` (true or false) and
`followup_sha` (SHA-256 of title and body). `file_followups` skips a
follow-up whose `followup_sha` already has a `filed: true` note. A failed
filing (`filed: false`) is tried again. A crash after the helper created the
draft but before the note was written can still file that one follow-up
twice.

`done.md` is a claim, not proof. The supervisor accepts it only when every
submitted slice is MERGED or CLOSED and at least one is MERGED (a slice the
owner gave up is not counted). Then it goes to REPORT. While a slice is in
flight the file stays and the run waits. When nothing is in flight and the
rule is not met, the supervisor removes the file and tells the owner why,
once (an accepted submit allows one more such message). The epic is closed by the epic audit
(`epic-completion-audit`), started by orc, never by the owner and never by
the supervisor; the audit is outside this repository.

`blocked.md` ends the run as `FAILED(owner_blocked)`.

## 7. Filters for an epic

SNAPSHOT filters (§6.2) stay. One of them needs a new input: protected paths
(`Makefile`, `.github/**`, `.claude/**`, `go.mod`, `go.sum`, …) are rejected
in a story run unless the story's Files In Scope lists them. An epic has no
Files In Scope; a plain issue that takes the owner path often has one (see
below).

**[P]** The epic has an optional section, written by Reeve with the founder
and read from the epic's project item:

```markdown
## Protected Paths
- `go.mod`
- `go.sum`
```

`## Protected Paths` unlocks any protected path it lists, exactly as
written (each path in backticks, see the parser limits below), **only when
this host holds an approval record of that section** (below), written
on the verdict of an independent judge or by a person.

**Approval record.** Agents and the founder use one GitHub account, and
several helpers that the product repository allows without a prompt write
issue and draft bodies (`pipeline-helper.sh edit-body`, `append-section`,
`create-story`, `create-epic`, `materialize-issue`, `project-queue.sh
create-draft` / `materialize`). GitHub cannot show who wrote a
`## Protected Paths` section. So the control is at the reader, and only
the two writers below make an approval:

- The record: one file per issue, `<dir>/<n>.json`, with `format` (2),
  `issue`, `repo` (the repository of the issue, `cfg-is/cfgms`), `sha256`
  (the body hash below), `paths` (printable ASCII only) and
  `approved_at` (UTC).
  `<dir>` is `~/.local/state/cfgms/protected-approvals`, beside the trusted
  state of notes-sync (`memory-git`, `memory-sync`); the home directory
  comes from the password database, not from `$HOME`. The directory is mode
  700 and the file mode 600; the file is written to a temp file in the same
  directory, synced and renamed (`fsm/protected_approval.py`).
- No container mounts it. The owner container mounts the run's workspace,
  context, out and session directories (under `CFGMS_FSM_RUNS_DIR`, default
  `~/.cache/cfgms-fsm-runs`), canon, memory, the trust file, the Go caches,
  the credential and the metrics directory (`owner_session.docker_argv`,
  `owner_session.py:142-154`). Its `~/.claude` is writable: the trust file
  is mounted read-write at `/home/agent/.claude.json`, and
  `~/.claude/projects` is a link to `/agent-sessions`, the run's session
  directory on the host, mounted read-write (`setup-env.sh`). Both are
  run directories, not the host's `~/.claude`. The PREPARE gate refuses a
  run (`approval_dir_overlap`) when the approval directory is in, or holds,
  the canon, memory or run directory. A helper container the same without canon and
  memory (`agent_session.py:134-148`); the review container the PR clone and
  read-only tooling (`agent-dispatch.sh:4426-4437`); an investigator its
  workspace read-only and its plan and lane directories
  (`agent-dispatch.sh:4680-4754`, `:5167`); Reeve
  `~/.local/state/cfgms/reeve/{workspace,cfgms,scratch}`, canon, memory and
  `~/.claude` (`reeve-launch.sh:283-292`); an interactive session its
  worktree and `~/.claude` (`agent-dispatch.sh:3289-3294`). No mount is
  `~/.local/state/cfgms/protected-approvals` or a parent of it, but that
  does not keep an agent from writing a record. Reeve (`claude
  --dangerously-skip-permissions`, `reeve-launch.sh:289`) and an
  interactive (live) container (`agent-dispatch.sh:3290`) mount the host's
  `~/.claude` read-write. From there an agent can change
  `~/.claude/settings.json` (add an allow rule) or add a host hook, and so
  run `approve-protected` or `protected-judge` on the host with no prompt. Until the owner runs
  as its own user (the orc-user move, cut-over part 3), the record guards
  only against mistakes, not against an agent that sets out to approve a
  section.
- The reader: `protected_allowlist_checked` in `epic.py`, at the owner
  start, from the body it reads then. The section unlocks a path only when
  a record of this issue exists, its hash equals the hash of the body
  read now, and the record lists the path. Any other case unlocks nothing
  through the section: no record, a record of another body
  (`PROTECTED_STALE:#<n>:title or body changed after approval` in the run log), a
  record without `format` 2 (an old section-hash record: needs a new
  judgement), a file
  that is not a regular file of this user with mode 600 (a link, a loose
  mode), a directory that is not a real directory of this user with mode
  700, JSON that does not parse, a record that names another issue or
  another repository (`supervisor.REPO`), a path that is not printable
  ASCII, and any read error (fails closed). The run still starts. Its log,
  its state (a `note` with `protected_paths_unapproved`), `session.json`
  (`protected_paths_unapproved`) and the run status (`runindex.describe`,
  `protected_paths_unapproved`) say `Protected Paths section is not
  approved: run `pipeline-helper.sh protected-status <n>`, check the paths,
  then `pipeline-helper.sh approve-protected <n> <sha256>`` with the reason
  (`no approval record`, `title or body changed after approval`, `old record
  format: needs a new judgement`, or `record not usable: <why>`). The owner follow-up marker rule and the Files In Scope
  manifests are not changed: a marker body unlocks nothing through the
  section with or without a record, and Files In Scope needs no record.
  The REASON column of `runindex.py list` (`agent-dispatch.sh fsm-status`)
  adds `protected_paths_unapproved`; the `runindex.py rows` flags column
  says it, and `pipeline-watch.sh` emits `protected_paths_unapproved
  name=<c> run=<id>` once for a run that is not terminal.
- CI files change only on pin lines. The CI paths
  (`workflow_pins.is_ci_path`) are `.github/workflows/**`,
  `.github/actions/**`, `.github/scripts/**` and `.github/ci-images.yml`:
  what GitHub Actions runs with the repository's secrets. A record unlocks
  a path as a whole file, and nothing that approves a record sees a diff.
  So every slice snapshot (`snapshot.filter_entries`, `workflow_pins.py`)
  refuses a change to a CI file that is not pin-only, whatever the record
  or Files In Scope says: a new, deleted, renamed or mode-changed CI file,
  and every changed line that is not a pin (a `uses:` ref, an image tag or
  digest, or a version or checksum value under the same key; removed and
  added lines paired in order within a hunk). A changed `uses:` ref must
  also be verifiable: the owner slice submit passes a resolver
  (`epic.tag_resolver`, the supervisor's `gh`) that reads
  `repos/<o>/<r>/git/ref/tags/<tag>` and peels annotated tags; a tag ref
  must exist in that action repository, and a SHA ref needs a trailing
  `# <version>` comment whose tag resolves to exactly that SHA (a commit
  only in a fork can be named through the parent repository). A SHA ref
  stays a SHA, and the version (the comment of a SHA, else the tag) never
  goes down; a version that does not compare refuses. A hash value changes
  only to hex of the same length, a version value only between versions,
  and an image only at its image position; a version value or image tag
  never goes down either. A story run
  passes no resolver, so it refuses every changed `uses:` ref. It fails
  closed: a diff it cannot get or read, no resolver, a network or API
  error, or a mismatch refuses the file. The refusal in `rejected.md` names
  the file and the line and says that workflow changes other than pins
  are built in an interactive session.
- The hash: `protected_approval.approval_hash`, of the title and the
  whole body, Founder Notes included: what the owner's spec.md holds
  (`# <title>`, then the body) and what the judge reads (`body.md`, the
  same form). Both come from one read: `gh issue view --json title,body`,
  or the board item at the owner start. The text hashed with SHA-256 is
  `title <title as a JSON string>`, a line end, then the body normalised
  once (`normalise`: CRLF to LF, trailing spaces and tabs of each line
  removed, leading and trailing empty lines removed; a lone CR, a no-break
  space or any other character stays). Any other edit changes the hash. A body
  with no `## Protected Paths` section has no hash.
- The writers. Both go through `lib/protected-approval.py write <repo> <n>
  <body_file> <sha256>`, which needs the hash argument and refuses when
  `CFGMS_AUTONOMOUS` is set (the shell helpers refuse before it too). The
  founder is not an approval step (decision of 2026-12-13: a judge agent
  now, its own GitHub identity later); they read the verdict log afterwards
  and may revert a verdict. `file-fix-protected` writes no record: it
  prints `PROTECTED_APPROVAL:#<n>:pending: run pipeline-helper.sh
  protected-judge <n>`.
  - `pipeline-helper.sh protected-judge <n>` (`lib/protected-judge.py`).
    It refuses under `CFGMS_AUTONOMOUS` and inside a container (a record
    written there never reaches the host). It reads the live body into a
    private copy (mode 600) and checks it with the rules of `write` (no
    control character, `section_paths` with no problem, the body hash);
    a failure prints `PROTECTED_JUDGED:#<n>:rejected:<reason>` and starts
    nothing; so does a path on the deny list (`NEVER_APPROVE`; canon
    2026-12-20: the judge may approve any protected path except the gate
    files and `.claude/settings*.json`, so the list holds every file that
    decides, writes or checks an approval, in the tooling and the
    `.claude/tooling/` form, `.claude/settings.json`,
    `.claude/settings.local.json`, and the founder-only
    `.github/dependabot.yml` and `.github/codeql/codeql-config.yml`; a
    person can still approve those with `approve-protected`). A CI path is
    judged only for a pin bump: `workflow_precheck` rejects the section,
    the same way and before any hash is claimed, unless every section line
    that names a CI path is an item whose reason is exactly `pin-only:
    version, SHA, digest or checksum pins; every other line of these
    workflow files is out of scope` (the statement and the fence in one
    line of the hashed section, so an edit after approval voids the
    record) and the file exists on the base branch; the judge prompt
    approves it only for a pin bump that the body describes; and the slice
    snapshot refuses every CI line that is not a verifiable pin (the
    CI-file item above). One judge run per body hash: before the judge
    starts, the run claims the hash with a file made exclusively in
    `~/.local/state/cfgms/protected-judge-verdicts/` (mode 700 / 600) and
    stores the verdict there; a second run for the same hash prints
    `PROTECTED_JUDGE_REFUSED:#<n>:already judged ...` and starts nothing,
    whatever the first verdict was, so the author cannot retry until a
    judge approves. A changed body is a new hash. Then it starts one
    judge session with the FSM agent-session
    launcher (`agent_session.docker_argv` and `run_session`, kind and
    container `cfg-agent-protected-judge-<n>`, the fixed image-baked prompt
    `devcontainer/fsm/prompts/protected-judge.md`, credential, model and
    effort from `supervisor.Services`, 15-minute timeout, no Go caches).
    `run_session` refuses a GitHub credential in the argv or the
    environment, so the judge cannot write to GitHub. The session is
    read-only: the entrypoint runs it without
    `--dangerously-skip-permissions`, with Read under `/fsm/context` as its
    only tool, `--permission-mode dontAsk` and no MCP server, and writes its
    final answer to `out/verdict.txt`. The judge gets a new empty workspace and
    a context directory with only `body.md` (the checked copy),
    `paths.txt` and one `base-<k>.txt` per path (the path on the base
    branch through `gh api`, or `ABSENT ON <branch>`): nothing from the
    caller's prompt, environment or session. In each file the `<` of a
    context-file tag is written `&lt;` (on the host and again in the
    entrypoint's renderer), so the body cannot close or forge its wrapper
    in the prompt. Only the regular file
    `out/verdict.txt` (read with no-follow) whose whole content is
    `JUDGE_APPROVE` (an optional trailing newline) from a session that
    exited 0 is an approve; any other text, `JUDGE_REJECT:<reason>`, no
    file, a link, a non-zero exit, a timeout or a launch failure is a
    reject. On approve it reads the live body again and runs `write` with
    the hash of the body the judge saw: a body that changed while the
    judge ran ends in `hash_mismatch` and no record. Every judged run
    appends one JSON line (`issue`, `repo`, `paths`, `sha256`, `verdict`,
    `reason`, `at`) to `~/.local/state/cfgms/protected-judge.log` (mode
    600, the home from the password database, not inside
    `protected-approvals/`). The log and the verdicts have no seam of their
    own: they sit beside the approval directory, so only the approval-record
    seam moves them, and it moves the records with them.
  - `pipeline-helper.sh approve-protected <n> <sha256>` reads the live body
    of `cfg-is/cfgms#<n>` with `gh`, checks it with the rules of
    `strict-protected-paths.py body-list` (no NUL or other control
    character, one section, every line one exact path in backticks: no
    glob, no directory, printable ASCII only), refuses unless `<sha256>` is
    the full body hash (exactly 64 lowercase hex characters, compared
    with `hmac.compare_digest`; a 12-character prefix was forced to collide
    in 23 seconds, so no prefix is taken), prints
    `APPROVED:#<n>:<path>` per path and writes the record. It writes nothing
    when a check fails. The hash binds the approval to the body the
    person saw in `protected-status`: a body changed after that is
    refused. It is a person's manual override: **the product repository
    must not add a settings allow rule for it**, so a person answers the
    permission prompt each time.
  - `pipeline-helper.sh protected-status <n>` only reads:
    `PROTECTED_STATUS:#<n>:approved`, `not_approved`, `changed`,
    `no_section` or `invalid (<why>)`; with a section also
    `PROTECTED_HASH:#<n>:<sha256>`, `PROTECTED_PATH:#<n>:<path>` per path
    and `PROTECTED_REFUSED:#<n>:<problem>` per reason `approve-protected`
    would refuse.
  - All printed text has every character that is not printable ASCII
    escaped (`protected_approval.safe`), so a body cannot send control
    sequences to the terminal of the person who checks it.
- Caveat: a local allow rule such as `Bash(pipeline-helper.sh:*)` or
  `Bash(python3:*)` in a host settings file defeats the manual override (records
  then only guard against mistakes). Reeve and live containers can write
  such a rule through their read-write `~/.claude` mount (see the mounts
  above), so until cut-over part 3 the records guard only against
  mistakes.
- Run the writers on the host that runs the owner start. A record written
  inside a container stays in the container (`approve-protected` prints a
  note when it runs in one; `protected-judge` refuses to run in one).
- **An issue that already has a `## Protected Paths` section needs one
  `protected-judge` run (or one `approve-protected` run) before its owner
  starts**; so does an issue whose
  section was changed after its approval.
- Test seam: `CFGMS_TEST_PROTECTED_APPROVAL_DIR` names another directory,
  read only when `CFGMS_TEST_SEAMS=1` is set too (the capacity gate's seam
  flag). Setting both needs an environment prefix or an export on the
  command line that starts the supervisor; no allow rule of the product
  repository matches such a command line, and no container starts the
  supervisor. A run that uses the seam writes `TEST SEAM: ...` in its log
  and a `protected_approval_seam` note, and the directory and file checks
  apply to the seam directory too. The default directory comes from the
  password database, so `$HOME` does not move it.
- Not added: no refusal in `edit-body`, `append-section`, `create-story`,
  `create-epic` or `project-queue.sh` (they may still write the section; it
  unlocks nothing without a record), and no merge-time gate.

An issue that takes the owner path but was written as a story (made by
`pipeline-helper.sh create-story` or `create-fix-issue`, or a pin issue of
the `refresh-pins` skill) names its files under `## Files In Scope` and
has no `## Protected Paths` section. In an owner run, `## Files In Scope`
unlocks **only the repository-root dependency manifests**: exactly
`go.mod`, `go.sum`, `web/package.json` and `web/package-lock.json`
(`snapshot.FILES_IN_SCOPE_UNLOCKS`). A dependency-bump issue lists them
there. Every other protected path (`.claude/**`, `.github/**`, `Makefile`,
`scripts/complexity/**`, the Makefile-derived gate scripts) listed under
Files In Scope stays refused; only `## Protected Paths` unlocks it. The
reason: Files In Scope is in every fix issue, also one that began as an
owner's own follow-up draft, and an owner must not be able to change the
rules it runs under (`.claude/settings.json`, the agent definitions, the
hooks, the workflows, the gates). A story run is not changed: it still
allows everything its Files In Scope lists.

How the allowance is built (`protected_allowlist` in `epic.py`): both
sections are read with the story flow's parser (`supervisor.scope_allowlist`,
the preflight's `extract_section` and `extract_scope_paths`). Each entry is
normalised as `snapshot.filter_entries` does (stripped, each leading `./`
removed, so `./go.mod` is `go.mod`). A Files In Scope entry is kept only
when the normalised path is one of the four manifests. The match is exact
and root-relative: `sub/go.mod` is not unlocked by it, and it needs no
unlock, because `PROTECTED_GLOBS` names only the root `go.mod`, `go.sum`
and `web/package*.json` (a pattern without `**` matches only a path with
the same number of `/`). Then only paths that are protected
(`PROTECTED_GLOBS` plus the run's gate scripts) are kept, each once, so
`session.json` `protected_paths` lists only the protected paths the run
unlocked, not an unprotected path such as `src/a.go`. (Owner run
`epic-6512`, a pin issue that listed `go.mod` and `go.sum` under Files In
Scope, ended `FAILED(owner_blocked)` because only Protected Paths was read.)

What the allowance cannot do:

- It is read once, at launch, from the project item (with the approval
  record), and kept in the run's state (`session.json` `protected_paths`
  shows it to the owner). A resume
  restores it from `state.jsonl`; nothing reads the body again. A later
  edit of the issue does not widen a running run (tested). A wider list
  needs a new run.
- `snapshot.filter_entries` allows only an exact path. A glob or a
  directory in either section allows nothing (the parser drops most such
  entries, and the filter does not match a path to them).
- A path under `.git`, a gitlink change, a symlink that leaves the
  repository and a credential-like file name are separate checks that run
  before the allowlist: no section can allow them (tested).
- `.gitignore`, `.gitattributes`, `.gitmodules`, `CODEOWNERS` and
  `docs/CODEOWNERS` can never be unlocked: the parser does not read a path
  with none of its known extensions (only `Makefile`, `Dockerfile*` and
  `.nancy-ignore` are named), so no section can list them (tested).
- A path without backticks is read only when it has a `/` and a known
  extension: a bare `- go.mod` is not read, a bare `- web/package.json` is.

Known limits of the section parser (not fixed here):

- A `## ` heading inside a code fence counts as a section heading
  (`SECTION_RE` in `po-cycle-preflight.py`), so a fenced example can start
  or end a section.
- A list line that names a path to forbid it still lists it:
  "Do NOT touch `go.mod`." under Files In Scope unlocks `go.mod`.

A refused path is reported in `rejected.md` as "protected path not
unlocked: only `## Protected Paths` unlocks it (`## Files In Scope`
unlocks only the root dependency manifests)" (`epic.PROTECTED_REASON`; a
story run keeps its own text).

An owner's follow-up never carries a `## Protected Paths` section, and a
body whose first line is the owner follow-up marker unlocks nothing through
that section (section 6, "A follow-up grants no protected path"): an owner
must not be able to grant a later owner access to the constraints owners
run under.

With neither section, no protected path may change. The owner cannot widen
this; if it needs more, that is a question for the judge, who must hold it
(a protected path is a hard gate).

**The notes folder.** `/memory/` takes only Markdown notes: `memory-sync.py`
saves `README.md` and `areas|held/**/*.md` and refuses every other path
(`path_not_allowed`), so a patch saved there makes every `notes-sync` end
`NOTES_SYNC_ATTENTION ... refused=<n>` until a person removes it. The
first-turn prompt (`devcontainer/fsm/prompts/epic.md`) tells the owner
that, and that unfinished work stays in `/workspace` (committed, or on a
local branch): `/workspace` is a host folder of the run, mounted in every
owner container of the run, so it outlives a container restart and a
resume; `/tmp` in the container does not.

**Private text** **[P]** (`PrivateText` in `epic.py`). At every submit the
supervisor compares the normalised content of the canon and memory files
with every changed file, the claim and the subject; follow-ups are checked
the same way. A changed file that is equal to a whole private file, or a
text that holds one, is refused. It is a content rule, not a path-name rule.
It does not find a part of a file, an edited copy, or a file under 64 bytes
or over 5 MiB: it is a net for the careless copy, not a guard against an
owner that wants to leak.

## 8. Start, stop, crash

- **Launch**: `po-act.sh dispatch --epic <N> [--item-id ID]`. The epic text
  comes from its project item. Canon and memory are host clones.
  `CFGMS_CANON_DIR` and `CFGMS_MEMORY_DIR` name them. When a variable is not
  set, the default is the folder next to the `cfgms` checkout:
  `<checkout>/../cfgms-canon` and `<checkout>/../cfgms-memory`. A set
  variable wins. The launch is refused (`no_canon_or_memory_dir`, with both
  paths) when one of the two is not a directory. A `cfgms` checkout that is a
  git worktree in another place has no such folders next to it: set the
  variables there. The run records both paths in its `run.json`; a
  `dispatch resume` uses those and reads no variable. Owner containers
  write the memory folder, so a `.git` entry at its top (a directory, a file
  or a link) is never trusted. One helper handles it everywhere:
  `memory-sync.py quarantine-top-git`. When the trusted git directory of the
  notes is there and usable (`notes-setup` was done), it moves the entry by
  one rename into the quarantine of notes-sync (`<state dir>/quarantine/`;
  never followed, never copied, no git command on it), and the launch goes
  on. The launch prints
  `DISPATCH_NOTE:epic-<N>:memory_git_quarantined (<from> -> <to>)`, a resume
  through `po-act.sh` prints `FSM_RESUME_NOTE:<run>:memory_git_quarantined
  (...)`, and the supervisor's PREPARE gate writes a
  `memory_git_quarantined` note. They refuse (exit 3) only when there is no
  trusted git directory (`memory_dir_has_git (<path>; no git directory of
  the notes at <dir>; run: po-act.sh notes-setup)`) or when the rename fails
  (`memory_dir_git_not_movable (<path>; remove it by hand)`); they also refuse, with or without a `.git`, when the state directory of notes-sync and the memory folder overlap (`state_dir_in_folder (...)`). A supervisor
  that starts an owner container again in the middle of a run runs the same
  helper and is never stopped by it: when the move is not possible, the
  container starts and a `memory_git` note says why. So one owner cannot
  stop the launch or the run of another with a `.git` entry. Gates: project
  item, canon and memory folders, a `.git` at the top of the memory folder
  (moved or refused), capacity (1 launch slot plus the shared review reserve for a new owner), image
  staleness, unfinished run, lease, no story work in flight on the issue,
  the `epic` label on the issue (added when it is missing, for an `internal`
  issue only), and last the `In Progress` write (board row). Lease key
  `epic-<N>`. A fix issue has no path of its own: it takes the plain-issue
  path below.
- **An owner run for a plain issue**: an issue filed as a feature or a bug
  fix, with no `epic` label and no parent, gets an owner like an epic. That
  includes a fix issue made by `pipeline-helper.sh create-fix-issue`
  (`internal`, `bug`, no parent): at `Ready` it now takes the owner path,
  not the story dispatch. Conditions (preflight): the `internal` label (the
  pipeline's own issues carry it; an outside party cannot set a label; a
  `community` issue never gets an owner: `hold` / `not_internal`, and the
  story path keeps it as before); a required environment of linux that the
  host has (`requires_env`, from `## Environment` and `needs-<env>` labels,
  as the story routing reads it; else the story routing keeps it, for the
  Windows host's self-dispatch); no parent, no sub-issues, no story PR, run
  or lease on it. The launch is the same (`po-act.sh dispatch --epic <N>`,
  also from `/orc start <N>`); `po-act.sh` reads no label. At its gates the
  run checks again: a live `story-<item>` lease (any host) or an unfinished
  FSM run of another mode on this host for the same issue or item defers it
  (`story_work_in_flight`; a lease status that cannot be read counts too);
  a plain issue without `internal` is refused (`not_internal`, not a
  deferral) and gets no label; else the run adds the `epic` label just
  before the `In Progress` write (an `epic_label` note: `present`, `added`,
  `not_internal` or `failed`). From then on every reader treats the issue
  as an epic: the preflight's epic lists, `owner_attention`, the story
  dispatch hold and the stalled-dispatch skip go by that label. A label that
  cannot be read or added ends the run as a deferral `label_write_failed`
  (no owner, item left `Ready`, no board write). The spec comes from the
  project item; for an issue-backed item that is the issue body, so the
  protection is the `internal` label and the lock on the pipeline's issues,
  not the source.
  **Dependencies:** an owner starts only when the `## Dependencies` section
  of the issue (an epic or a plain issue) has no open dependency, by the
  same rule as the story dispatch. There is one decision,
  `dependency_blockers` in `po-cycle-preflight.py`: the story dispatch, the
  preflight's owner start (`owner_dependency_hold`) and the run's launch
  gate call it, over the states that `resolve_dependency_states` reads.
  The rule: every `#NNN` of the section counts, also one in a negated
  sentence ("#X is not a dependency"); `None` means none; a CLOSED issue or
  a MERGED pull request is satisfied; a `PVTI_...` draft dependency holds
  until it has materialized and its issue is closed; a state that cannot be
  read holds. The preflight gives `hold` / `dependency_open` (a dependency is
  known to be open), `dependency_unknown` (no dependency is known open, but
  a state or the issue body could not be read) or `dependency_cycle` (the
  issue names itself, or a chain of open dependencies leads back to it: A
  needs B and B needs A holds both). The entry has `blocked_by` (the
  blocking issue numbers), `dependency_detail`, and `blocked_by_drafts` or
  `cycle` when they apply. At its gates, just after the project item is
  read, the run checks the same thing again (the preflight list can be
  stale): such a hold ends the run as a deferral with that reason
  (`DISPATCH_DEFERRED:epic-<N>:dependency_open`, and so on; a
  `dependency_hold` note has the entry), before the workspace is made; no
  owner, no label, no board write. A check that fails is
  `dependency_unknown`.
  **File-conflict dependencies (founder rule, a live test since
  2026-11-29; it can change):** "A `file-conflict` dependency never holds
  an owner start; it is shown as information only, and every other open
  dependency holds". A dependency whose line marks it as file overlap
  only, in the form `techlead.md` writes (`- #NNN — file-conflict:
  <reason>`), does not hold an owner start, whether it is open or its
  state cannot be read. The entry gets `file_overlap_with: [<numbers>]`
  (each marked dependency that is not CLOSED or MERGED) instead, whatever
  its action, so the
  cycle summary can show that two owners may edit the same files; at launch
  the run writes a `file_overlap_with` note and goes on. The match is strict
  (`FILE_CONFLICT_LINE_RE`, `file_conflict_dep_numbers`): an optional list
  bullet, the marked issue number, a dash or a colon, the word
  `file-conflict` in any case, then only a `:` reason or the end of the
  line. Other issue references on a marked line: the same number again
  as a plain `#NNN` (in the reason, in backticks, in parentheses) keeps
  the mark; a different number holds as an ordering dependency, and the
  marked number of that line is still file-conflict; the same number as a
  cross-repo reference (`owner/repo#NNN`) holds. The same number on two
  marked lines is file-conflict (no line names it as an ordering
  dependency). Not marked, so it holds as `dependency_open`: the marker on
  another line than the number, a line that names two numbers before the
  marker (`#NNN, #MMM — file-conflict`), the number also on an unmarked
  line, a negated sentence ("#NNN is not a file-conflict"), other
  words (`file conflict`, `file-conflicts`), and a concurrent-edit
  note. A file-conflict edge makes no cycle (also a line that names the
  issue itself). The other dependencies of the same section hold as
  before. The story
  dispatch still holds on a file-conflict dependency (not changed). **A run
  that has started is never stopped or held by this rule or by any other
  dependency rule:** the check runs only in the preflight list and at the
  launch gate.
  **Limits:** a CLOSED issue counts as delivered, as in the story flow: whether the pull
  request of a closed issue merged is not read. A cycle is found only
  through issues whose bodies the preflight already read (the Ready items
  and the direct dependencies; the launch gate: the direct dependencies);
  an issue in a longer cycle is still held, as `dependency_open`. A story
  under an epic that names its own number under Dependencies is not held
  by the story dispatch (it drops that number, as before); an owner start
  holds it as `dependency_cycle`. `po-act.sh` `_deps_gate` (the story
  launch) is a separate check that is not changed here.
  **Rollout order:** the orchestrator cycle that starts owners (`/orc`) must
  run on every host before this tooling is used there. A host that runs only
  the story cycle holds such issues (the story dispatch gives them `hold`
  and nothing starts an owner).
  **Limits:** the issue body is the spec as for an epic: the owner prompt
  works to a `## Goal` and to success criteria, and the run takes its
  protected-path allowance from `## Protected Paths` and, for the root
  dependency manifests only, `## Files In Scope` (section 7); a body without them gives the owner only what is there (a body
  with no Goal: the criteria are the whole job; with neither, the owner has
  no stated proof of done). The `epic` label stays on the issue after the
  run. Once the ended run's directory is collected (runindex `gc`), an open
  issue with that label is in `epics_undecomposed` again, and the story-flow
  prompts would offer it for decomposition; a closed issue is not listed.
  The names (`epic-<N>` lease and branch, `epics_*` lists, `--epic`) are not
  changed.
- **Capacity**: one owner container counts as one agent. Each running
  validator counts as in a story run. An epic run runs up to
  `CFGMS_FSM_VALIDATORS_PER_RUN` validators at a time (default 2; 1 is one
  at a time), each in its own container (`cfg-validate-<target>-v<seq>`) and
  temp folder (`cache/tmp-v/<seq>`). Each start asks the host gate; a
  run's second validator also waits while another live epic run waits for
  its first. A validator whose result no longer counts (its slice moved, or
  the slice it builds on got a new round or was rejected) is killed, and its
  result is recorded as discarded.
  Owners run at one time as the host's measured use allows, up to a hard
  launch limit. The host resource gate of `po-act.sh dispatch --epic`
  decides (`DISPATCH_DEFERRED:epic-<N>:resources`). It admits from measured
  use at launch time (Issue #149): the 5-minute load plus 1.5 for each
  agent started in the last `CFGMS_AGENT_FRESH_SECONDS` (300) is under
  `CFGMS_AGENT_CPU_CEIL` (0.65) of the cores, and `MemAvailable` less
  `CFGMS_AGENT_MEM_BURST_MB` (1024) for each agent started in the last
  `CFGMS_AGENT_MEM_WARMUP_SECONDS` (300) is above 25% of `MemTotal`
  (`CFGMS_AGENT_MEM_CEIL` 0.75). A host can have its own CPU ceiling: the
  file `~/.config/cfgms/cpu-load-ceiling` holds the 5-minute load under
  which a start is admitted. It is read at each check, so a change reaches
  live runs; a set `CFGMS_AGENT_CPU_CEIL` goes before it for the launch only.
  `CFGMS_AGENT_CAPACITY_GATE=off` counts for the launch only: the validators
  of the run ask the gate as usual. When validators wait, the one that waits
  longest starts first, over all runs and PR validators
  (`fsm/validator_queue.py`): a waiter holds a slot for 2 minutes after its last
  ask and keeps its age for a day, and a run that has a validator running comes after every
  waiter that has none. The launch limit
  `CFGMS_AGENT_LAUNCH_LIMIT` (default 12; 0 means none) is a count, because
  it bounds model usage, which does not grow with the host. It counts every
  agent container (reviewers and validators too) and in-flight run, and
  holds every launch-kind start (owner, story, fix, resolve-conflict,
  resume), never a review or a validator
  (`DISPATCH_DEFERRED:epic-<N>:resources (launch_limit: running=<n>
  limit=<n>)`). `CFGMS_OWNER_MAX_RUNS` is a different brake: a person sets
  it, only the preflight reads it, and it counts the epics that owners hold
  (preflight row, section 9). An owner needs 1 launch slot plus the
  shared review reserve (founder decision 2026-12-06). The owner launch
  asks the `launch` kind of the gate. Once one agent runs, that kind keeps
  the review reserve free (`agent-dispatch.sh` `_capacity_compute`:
  `reserve_applied` when `running >= 1`, `CFGMS_AGENT_REVIEW_RESERVE`,
  default 1), also on a host that is idle when the owner starts. The slice
  validator (`epic.py` `start_validation`), the PR validator
  (`prvalidate.py` `capacity_gate`) and the acceptance reviewer
  (`review-pr`) ask the `review` kind, which may use the reserve. So
  `dispatch --epic` (not a resume) needs `raw_free_slots >= 1 +
  review_reserve` from `agent-dispatch.sh capacity --json`; with fewer it
  says `DISPATCH_DEFERRED:epic-<N>:resources (raw_free_slots=<n> need=<n>
  (owner 1 + review reserve <n>))`, exit 0. The gate of story, fix and
  review launches is not changed. The preflight uses the same rule: it
  gives `start` to at most `owner_free_slots` epics (`min(launch_slots,
  raw_free_slots - review_reserve)` from the gate; a snapshot without it:
  `raw_free_slots - review_reserve`). The reserve comes off the shared
  slots, which come from measured use, so it holds an owner start only
  near a ceiling.
  **The smallest host for one owner**, from the gate's numbers with the
  defaults (a CPU load of 1.5 for each fresh agent under 65% of the cores,
  a 1 GiB burst for each fresh agent above 25% `MemAvailable`, 8 GiB of
  disk for each agent under 90%, at most 2 agents for each CPU, a review
  reserve of 1) on an idle host: 2 raw slots. Memory and CPU admit while
  measured use is under the ceiling, so: at least 3 CPUs (0.65 x 3 = 1.95,
  2 starts begin under it), 75% of `MemTotal` more than 1 GiB above the
  memory in use, and 16 GiB of disk free under the 90% ceiling.
  **Limits:** owners can fill every slot except the reserve, and once an
  agent runs the reserve stays free for a validator or an acceptance
  reviewer. A validator can therefore start while every other slot holds
  an owner; it may wait behind one other validator or reviewer that holds
  the reserve, until that one ends. The reserve is shared, not one place
  for each owner. A `review` is admitted at one free raw slot, and its
  container counts toward the gate only once it exists, so the slice
  validator, the PR validator and `review-pr` recheck capacity under the
  host-wide capacity lock (`flock` on `<validator home>/capacity.lock`,
  `CFGMS_VALIDATOR_HOME`, default `~/.cache/cfgms-validator`;
  `validator.CapacityLock`, `agent-dispatch.sh` `_capacity_gate_locked`)
  right before `docker run -d`, and hold it until that returned or the
  start failed. Two of them cannot both pass at one free slot. Each first
  checks capacity without the lock, which only saves the work before the
  start while the host is full; the clone build, network fetches, token
  and prompt build all run before the lock is taken, so the lock is held
  for the recheck and `docker run -d` only. A slice validator that finds
  the lock busy (or cannot open or lock its file: an `OSError` is logged
  and counts as busy) keeps its clone and tries again after
  `CFGMS_FSM_EPIC_CAPACITY_LOCK_RETRY_SECS` (default 5), building a new
  clone only if the slice, its round, its base, develop or its tree
  changed; one whose recheck finds the host full removes its clone and
  tries again after the capacity retry. `review-pr` closes the lock
  descriptor for every podman call it makes while it holds the
  lock (`_capacity_lock_closed`), so a long-lived docker, podman or
  conmon child cannot keep the lock if `review-pr` is killed. `review-pr` waits up to `CFGMS_CAPACITY_LOCK_WAIT_SECS`
  (default 30), then says `REVIEW_REFUSED:<pr>:resources (capacity lock
  busy)` (or `resources (<gate reason>)` for a full recheck), exit 3,
  with its clone removed and its lease given back. On a host without
  `flock`, `review-pr` checks without the lock and prints one warning
  line. The PR validator takes the lock twice: `start` checks capacity
  under it up to the run's owner record, and the detached run, after its
  clone build, takes it again (polled for up to 10 minutes), checks
  capacity (`review`) again under it and holds it until `docker run -d`
  returned (`prvalidate.start_container`). A full recheck, or the lock
  still held, defers the run: no verdict, the owner record and the lease
  are given back, the attempt is given back, the head record says
  `deferred` (`resources` or `busy`), and the
  preflight dispatches the head again. Launch paths (kind `launch`:
  `po-act.sh dispatch` `_capacity_owner_ok`, the supervisor's
  `capacity_ok(kind="launch")`, fix, resolve and resume) are not
  serialized by the lock: they check capacity without it, so two launches,
  or a launch and a `review` start, at the same time can both pass at one
  free slot. Two owners at the same time on one host are not tested. The gate
  measures host resources (memory, disk, CPU load, a count of 2 per CPU, the
  review reserve); it does not measure model usage, so owners that run at
  the same time can use up the model's usage limits.
- **Memory gate** (`agent-dispatch.sh` `_capacity_compute`, the one
  implementation that `capacity`, `capacity --json`, every launch gate,
  `po-act.sh dispatch --epic` and the preflight use). `CFGMS_AGENT_MEM_MODE`
  selects how used memory is counted:
  - `live` (the default): used = live use + warming × burst. Live use is
    `MemTotal - MemAvailable` from `/proc/meminfo` (the host figure: it holds
    the real use of every running agent and of all other programs, and it
    leaves out reclaimable page cache). A warming agent is an agent container
    (label `cfg-agent=true`) whose `.State.StartedAt` (`docker inspect` /
    `podman inspect` through `CFGMS_CONTAINER_RUNTIME`) is less than
    `CFGMS_AGENT_MEM_WARMUP_SECONDS` (default 300; Issue #149) ago, a container that is
    `restarting`, a container whose start time is in the future (clock
    skew), and each in-flight FSM run between containers that keeps a slot
    reserved (`runindex.py reserved`). A run that has not moved inside the
    same setting's window (only `lease` and `note` records since; the run
    index keeps its own default of 600 s, because a run between containers
    can take longer than 300 s) is idle and keeps
    no reservation, unless a slice of it waits in `VALIDATE` for its
    validator to start (`validate_waiting`): an epic run resumed after a host restart waits for a
    pull request signal before its owner container starts again, and that
    start does not ask the gate, so it is counted only once its container
    runs (the same known limit as `review-pr` below). A paused container counts by its
    start time. The burst is `CFGMS_AGENT_MEM_BURST_MB` (default 1024, never
    above `CFGMS_AGENT_MEM_MB`; Issue #149: 7-8 owners used about 6.5 GB
    together). One memory slot is one burst, and a start is admitted while
    used is under the budget. An FSM start
    that the gate gives is an in-flight run (or its container) at the next
    decision, so FSM starts in one cycle each take a burst. Known limit
    (also before this gate): `review-pr` asks the gate, then clones and
    starts its container with no record between, so two reviews that start
    at the same time can both read the same number.
  - `reserve`: the strict rule from before: used = max(live use, agents ×
    `CFGMS_AGENT_MEM_MB`), one slot = `CFGMS_AGENT_MEM_MB`.

  The budget is `CFGMS_AGENT_MEM_CEIL` (default 0.75, so `MemAvailable`
  stays above 25% of `MemTotal`; Issue #149) × `MemTotal`. The
  preflight plans `owner_free_slots` (at most `raw_free_slots -
  review_reserve`) owner starts from these slots (one launch slot for each owner): it takes off the
  review reserve also on an idle host, where the gate itself does not apply
  it, because the owner's validators and reviewers use the reserve while the
  owner runs.

  `live` falls back to `reserve`, never to no limit, when `MemAvailable`
  cannot be read (`meminfo_unreadable`) or is not consistent with
  `MemTotal` (negative, or larger than `MemTotal`: `meminfo_inconsistent`),
  or the start time of any agent container cannot be read: the inspect call
  fails, runs longer than `CFGMS_AGENT_MEM_PROBE_TIMEOUT` (default 10
  seconds), gives a different number of rows, or gives no start time (the
  zero time of a container that never started). An unknown mode value
  (`mode_invalid`) and an internal error (`internal_error:<type>`, then 0
  slots when even the strict rule cannot be computed) also use `reserve`.
  When `MemTotal` cannot be read at all (no `/proc/meminfo` and no
  `sysconf`, e.g. native Windows Python), the memory gate does not limit,
  as before (`mode` `skipped`, detail `memory unreadable on this host: gate
  skipped (as before)`). A value of `CFGMS_AGENT_MEM_BURST_MB`,
  `CFGMS_AGENT_MEM_WARMUP_SECONDS` or `CFGMS_AGENT_MEM_PROBE_TIMEOUT` that
  is not a finite number above 0, or a `CFGMS_AGENT_MEM_MB` that is not a
  finite number of 0 or more, uses the default of that setting, and the
  detail says `setting <name> invalid: default used`. `CFGMS_AGENT_MEM_MB=0`
  keeps its old meaning: memory does not bind.

  `capacity --json` has a `memory` object (`mode`, `mode_requested`,
  `fallback`, `fallback_reason`, `total_mb`, `live_used_mb`, `warming`,
  `warming_containers`, `warming_runs`, `burst_mb`, `warmup_seconds`,
  `per_agent_mb`, `reserved_mb`, `used_mb`, `budget_mb`, `free_mb`,
  `slot_mb`, `slots`, `notes`) and a one-line `memory_detail` (a value that
  cannot be read shows as `unreadable`). When memory binds, the
  `CAPACITY_FULL:mem:slots=0` line, the `DISPATCH_DEFERRED:epic-<N>:resources`
  line of `dispatch --epic`, and the preflight's `resources` hold
  (`resources_detail`) carry that line. The per-container `--memory` limit
  is not changed. The test seams `CFGMS_TEST_NOW`, `CFGMS_TEST_MEMINFO` and
  `CFGMS_TEST_CAPACITY_RUNNING` are read only with `CFGMS_TEST_SEAMS=1`.
- **In flight signal**: lock and heartbeat as in a story run. The whole-run
  limit of 8 hours (§5.3) does not fit an epic. **[P]**: no whole-run limit
  in `epic` mode. The turn timeout, the round and wake budgets and the idle
  rule bound the owner's work. They do not bound a wait: a slice in LANDING
  or NEEDS_OWNER is in flight, and the run waits for its pull request with
  no limit. The pipeline cycle reviews and enqueues a slice pull request
  (section 9); when no cycle runs, a published slice waits until a person
  does that. (The first test epic, 6380, was before this: its slice waited
  a day.) The owner's event text and prompt say that the pipeline answers a
  queue removal with a re-enqueue: the preflight recommends that for a
  slice with a PASS review of its head commit after the first removal, and
  not after the second. A cost limit per epic is an open point.
- **Other ways a run ends**: `REFUSED(<gate>)` when a PREPARE gate says
  no; deferred (`DISPATCH_DEFERRED:epic-<N>:<reason>`, exit 0; the lease is
  released) when a PREPARE cause can be gone at the next cycle: also
  `base_branch_fetch_failed`, `github_timeout`, `story_work_in_flight`,
  `dependency_open`, `dependency_unknown`, `dependency_cycle`,
  `label_write_failed` and `board_write_failed`.
  `base_branch_fetch_failed`: the fetch of the base branch ran out of time,
  or git's text (git runs with `LC_ALL=C`) names a network cause: could not
  resolve host, connection timed out, operation timed out, connection
  refused, failed to connect to, network is unreachable
  (`NETWORK_FETCH_ERRORS` in `epic.py`). A base branch that the remote does
  not have is `REFUSED(base_branch_missing)`. Every other fetch error (a
  login that fails, a repository that is not found, ...) is
  `FAILED(prepare_error)`. `github_timeout`: a lease call or the read of the
  project item does not answer in time. At the end of every run (also a
  story run), a lease status or release call that runs out of time does not
  stop the end: the lease is not released (note
  `lease_not_released=timeout`) and stays until its TTL ends; so does a
  lease that the run lost. `board_write_failed`:
  the `In Progress` write failed (board row). `FAILED(prepare_error)`
  (another error in PREPARE, for example a disk error);
  `FAILED(owner_error)` (an error in the supervisor's loop, a credential
  found where none may be); `FAILED(owner_container)` (the container or a
  turn cannot be started); `FAILED(lease_lost)`; `FAILED(stopped_by_orc)`:
  orc ended a live run with `po-act.sh stop-run <RUN_ID> (--reason TEXT |
  --reason-file PATH)` (`fsm/stop_request.py`; founder decision
  2026-12-16). `po-act.sh` takes only a live epic run whose lease this host
  holds, and a reason by the rule of a retry diagnosis (made one line, then
  20 to 2000 characters, 3 words); it writes `<run dir>/stop-request.json`,
  outside the owner's mounts, and waits up to `CFGMS_STOP_WAIT_SECS` (120)
  for the end: `FSM_STOPPED:<run>` when the run ended
  `FAILED(stopped_by_orc)`, `FSM_STOP_ENDED_OTHERWISE:<run>:<state>:<reason>`
  when it was already ending another way (for example REPORT), or
  `FSM_STOP_PENDING:<run>`.
  A run started before stop-run existed cannot read the file: its
  supervisor runs the run's tooling snapshot, and a resume runs the same
  snapshot. Such a run is known exactly: its snapshot has `supervisor.py`
  and no `stop_request.py` (snapshot files never change). For it,
  `stop_request.py` finds the supervisor (the lock's PID, which must be this
  user's `supervisor.py` and hold the lock in `/proc/locks`; else refused
  `old_<why>`, and nothing is signalled), writes the file (it records the
  reason) and sends that one process SIGTERM through a pidfd
  (`FSM_STOP_SIGNALLED:<run>:<pid>`). The supervisor records the
  interruption and exits, as after a crash. `po-act.sh` waits for that,
  runs `supervisor.py abandon --reason stopped_by_orc` (the owner and
  validator containers of the run are removed, the lease released, the run
  ends ABANDONED, which opens no `--retry` window) and sets the item
  `Blocked`: `FSM_STOPPED:<run>:abandoned`. Not ended:
  `FSM_STOP_SIGNALLED_NOT_ENDED:<run>:still_live` (the signal landed in a
  step that catches every exception; stop-run again) or `:abandon_failed`
  (the item is set Blocked; stop-run again takes the crashed run, which has
  a request file, and repeats the abandon). A signal can land anywhere in
  the old loop: a push or a pull request creation that it cuts can leave a
  branch or a pull request that the run did not record.
  The supervisor stays the only writer of the run: its owner loop
  (`stop_requested`) reads the file on each pass, records the reason once
  (a note with `stopped_by_orc` and an `error` text, which `po-act.sh
  run-failure` shows) and ends the run through the normal FAILED end, also
  while a turn runs: the owner container stops, the lease is released and
  the item is set `Blocked`. So the epic's retry history is open, and the
  next start needs `--retry` or a person's start. The loop pass in which the
  request arrives still does its slice work before the check, and a slice
  pull request that is open stays open (it can still merge; close it if it
  must not). The file stays: a run that crashes before its FAILED transition
  reads it again when resumed, and stops; a crash after the transition and
  before the `Blocked` write leaves the item `In Progress`, as for every
  FAILED end. A crashed
  run is not taken (`dispatch resume`, or `supervisor.py abandon`, which
  ends it ABANDONED and writes no board status). A refused or deferred run
  records whether it was a deferral (a `refused_deferred` note; the run
  index row has it), for the preflight's `owner_attention`.
- **Board**: the run sets the epic's project item to `In Progress` as its
  last gate, and to `Blocked` when it ends FAILED (also
  `FAILED(prepare_error)` before the gates), but not at
  `FAILED(lease_lost)`. It writes nothing at REPORT or at a refusal
  (section 9, board row). The preflight reads the item: `Ready` means "an
  owner may start". A `Blocked` item whose last run ended FAILED waits for
  orc's diagnosis: one plain retry as a test for a rare flake, then only a
  retry that names a diagnosis and a change, with no count, or an
  escalation with a stated reason (section 9, the preflight row on the
  retry after a FAILED run).
- **Supervisor crash**: `resume` continues from `state.jsonl`. Slice states
  and PUBLISH sub-steps are idempotent as in a story run. The owner container
  may still be running; the supervisor uses it again. A turn that was open is
  run again with the same events; the turn lock makes it wait for the old
  process. A slice that was in SNAPSHOT goes to REJECTED (`interrupted`) and
  the owner submits it again. Submit requests found at the restart are
  answered "submit again". Validator containers of the run (by the `run_id`
  label) are removed with their clones and temp folders, and a slice in
  VALIDATE is validated again. A signal (stop, interrupt) kills the run's
  validators.
- **Container lost** (host reboot): the supervisor starts a new container
  with the mounts decided again by the same rules (the trust file is a new
  one) and continues the same session with `--resume`. One event tells the
  owner the container was restarted and to read its `state.md`. When a turn
  was open at that moment, that turn is run again with its own events
  first, and the restart event comes with the turn after it. (The event text says the build caches are gone; the Go
  caches are named volumes and are kept.) The session files are on the host, so the thread is kept.
- **Session lost** (no transcript): the turn script starts a new session
  with the first-turn prompt and the same events. `state.md` in memory is
  the safety net for exactly this.
- **Work in progress** **[F]** (canon `2026-12-20-pipeline-speed-plan`,
  item 3): a new run starts from a fresh clone of the base branch, so before
  this, what an earlier run had not submitted as a slice was lost (cfgms
  epic 6892: the owner's local commits were gone in the retry run). At the
  end of each owner turn, and once more when the run ends FAILED, the
  supervisor snapshots the workspace as a submit does (the owner's `.git` is
  never read: committed and uncommitted changes alike) and pushes it as one
  commit (`WIP: epic <N> owner work in progress`, `FSM-Run:` trailer, no
  `#<N>`) to `feature/epic-<N>-wip`. It is not pushed, and a `wip_push`
  note says why, when the snapshot has a violation other than a file left
  out (a protected path, a credential-like name, a link that leaves the
  repository, the changed-bytes cap, a workspace over the file or size
  cap), when it changes anything under `.github/` (always, also when
  `## Protected Paths` unlocks it: a workflow file on a pushed branch can
  run on that push with the repository's secrets, and a WIP commit is not
  validated), when the secret scan finds a credential, or when a file is a
  copy of one in canon or memory. The snapshot is measured against the
  base tip the run knows now, else the one the workspace was made from.
- **Which branch:** the shared `feature/epic-<N>-wip`, unless its head is
  an earlier run's commit with a change (an add, an edit or a delete
  against its merge base with this run's base, so a base that moved since
  is not counted) that this run's snapshot does not carry: the snapshot
  has the merge-base version or the current base version of that path
  (for an add or an edit, also no file). No merge base: the head is kept.
  Pushing over it would hide that change from the next run, so the run
  then pushes to
  `feature/epic-<N>-wip-<run id>` instead, for the rest of the run (the
  first commit there has the kept head as its parent), and the `wip_push`
  note names the kept branch and files. A file the owner removes in a later
  turn of the same run does not do this: the head is the run's own. The
  parent is the target branch's head on GitHub (fetched), so each push is a
  fast-forward; it is a plain push, never forced, and a rejected push is a
  `wip_push` note (`push_failed`), never an error of the run. No change
  from the base, or the same tree as the head, pushes nothing. A run whose
  lease is lost pushes nothing.
- **The next run** is told at PREPARE: one owner event in the first turn
  names every WIP branch of the epic and its commit, and says to fetch
  them. No pull request is opened for them. The branches stay after every
  run, REPORT included: an INCOMPLETE epic audit leads to a follow-up run
  that needs them. Deleting them belongs to the epic's close (`po-act.sh
  audit-close <N> --verdict COMPLETE`); not built **[P]**. The snapshot and the
  push run on the supervisor's loop, as a submit's snapshot does: the loop
  does nothing else meanwhile. Tested with the fake owner
  (`test-fsm-epic-wip.py`); not run on GitHub yet.

## 9. What other parts must learn (contracts, §12)

| Consumer | Change | State |
|---|---|---|
| run index | an `epic-<N>` run: its owner container, the OWNER state, the 336-hour retention | built |
| preflight | the epic's project item is in flight while the run is | built (general run view) |
| preflight | an epic that an owner holds is in `epics_owner_run`, not in `epics_undecomposed`. Held means: an epic-mode run in this host's run index that is not ended, or that ended after its gates passed, until the run dir is collected (24 hours after REPORT, 336 hours otherwise); or an unexpired `epic-<N>` lease (seen from every host, released when the run ends). A run refused at a gate holds nothing. Each entry has `run_id`, `run_status`, `run_state` and `run_ended_at` (all null when only a lease holds the epic). `epics_audit_due` lists `{number, run_id, run_ended_at}` for each open epic with no sub-issues whose last run on this host (of those that passed the gates) ended in REPORT, while the run dir is kept and no unexpired `epic-<N>` lease holds the epic, and the epic audit has not audited that run. The audit posts the marker `<!-- cfgms-owner-epic-audit run=<run_id> verdict=COMPLETE|INCOMPLETE -->` on the epic (the `/orc` epic audit in `cfgms`, through `po-act.sh audit-close`, which posts it last: after the item status, and after the epic close (COMPLETE) or the block comment (INCOMPLETE). The status write comes before the close because this list holds open epics only). The preflight reads the last 100 comments of each listed epic, in one GraphQL call for up to 20 epics (no call when no epic is listed), and drops the epic when a marker names the entry's `run_id`. Only a comment whose author association is OWNER, MEMBER or COLLABORATOR counts; in such a comment, a marker anywhere in the body counts, also inside a code block or a quote. `run=<id>` matches the whole run id: a marker for a longer id that starts with the same text is for another run, and a marker for an older run does not count. When the comments of an epic cannot be read, the epic stays in the list (fail closed) and a `degraded_reasons` line names it. An audited epic whose item is `Ready` again gets `start` in `owner_start_recommendations` with the usual holds. It is the signal for the epic audit. The audit reads `po-act.sh audit-context <N>` first (`scripts/epic_audit.py context`): the run's `owner-done.md` and the judge verdict files (claims the owner can write: context, never authority), and the newest marker posted by audit-close's identity (`gh api user`, a trusted association; a repeated key is no marker) with its gap lines, and the open held questions and the findings to repair (below). The last output line is `AUDIT_CONTEXT:<N>:<file>:...:mode=<m>:why=<reason>:held=<n|unknown>:repair=<n|unknown>`; when a count is unknown, an `AUDIT_CONTEXT_NOTE:<N>:held_unknown:<why>` or `:repair_unknown:<why>` line comes before it. The mode is `light` (one checker, no skeptics) for a fix issue (labels `bug` and `story`, no sub-issues) whose one owner run merged exactly one slice; else the rule that follows. Findings to repair follow the founder's rule in cfgms-canon `decisions/2026-12-23-only-findings-that-can-hurt-stop-a-merge.md`: a review finding stops a merge when it can hurt a user, data or security, or makes a test give a false result, or when that is not clear; the reviewer says so for each finding. A review whose findings all cannot hurt says PASS and lists every one under `### Findings to repair` as `- R<n>: <file>: <text>` lines; the pull request merges and the owner repairs them in its next slice, and the epic does not close before that. `scripts/repair_findings.py` reads them from the merged slice PRs of the epic (head branch `feature/epic-<N>-slice-<k>`: the PR numbers in the owners' `epic-result.json`, joined with a GitHub search, each checked against the PR itself), from every PASS verdict comment of an account with write access (the rule of `landing.py`), in time order, the same file and text once, so a later review removes nothing, and no id changes when an earlier comment is edited; the format is strict (a heading of level 2 to 4, items `- R<n>: <file>[:<line>[:<rule>]]: <text>` or `- R<n>: -: <text>`, the list ends at the first line that is no item, `- none` is an empty list). A review that says what it found (a `Can hurt: yes|no` line) and has no readable list, a heading that does not parse, or a review that cannot be read, is `unknown`, never none: no fix run (an unreadable list is no gap of the epic) and no COMPLETE. Orc ends an `unknown` by posting the corrected list as a PASS comment of the account audit-close posts as (it needs write access); a later readable list clears the unreadable review. A PASS comment of an account that exists but has no write access (GitHub answers 200 with `read` or `none`: a stranger on a public repo, and also a removed collaborator) is ignored, always; only a PASS of an account that is gone (404: renamed or removed), of `ghost` (GitHub's name for a deleted account) or with no user, with a list or a `Can hurt:` line, is `unknown` (`untrusted_review:<PR>:<login>`, `-` for no user), and orc ends it the same way. The `Can hurt:` mentions (anywhere in a line outside fenced code) are counted: more mentions than items, `- none` with any mention, or an item-like line (`-`, optional space, `R<n>`) outside the list is `unparsable`, so no item is dropped in silence. From `RULE_SINCE` (`2026-12-28T00:00:00Z`, one constant in `repair_findings.py`, compared with the comment's `created_at`; a `created_at` that cannot be read counts as late) every trusted PASS ends with the section (the single line `- none` when there is nothing to repair), and one with no valid section is `unknown` whatever else it says; before that time a PASS with no section and no `Can hurt:` line reads as no list. `ghost` and a comment with no user go by the comment's `author_association`: OWNER, MEMBER or COLLABORATOR counts as gone (`unknown`), anything else is a stranger and is ignored. A PASS with `- none` whose Findings table has rows and no `Can hurt:` line is not caught (accepted). The same file and the same words are one item (one id): a repair of one repairs both. Orc posts `- none` only after it read the review and found nothing in it, writes that reason in the comment, and checks that the posting account has write access. Pull requests that are not epic slices follow the same rule, but no code checks that their author repairs the list in the next PR: orc hands it over (orc.md) audit-context lists the items as untrusted data (each needs its own evidence of repair on origin/main) and records their ids `<PR>-<8 hex>` (the first 8 hex of sha256 of the file, a NUL byte and the text: the same file and text is the same id for ever, also after a review comment is edited or deleted; two different items with one id make the epic `unknown`, `id_collision:<PR>`); `audit-close --verdict COMPLETE` reads them again and refuses unless `--repaired` or `--listed` names every id (`repair_open (<ids>)`, `repair_unknown (<why>)`). `--listed` is for a wording point that is not repaired: every review that holds it says a plain `Can hurt: no` for each of its items, and a line of `areas/shared/memory/wording-points.md` in the notes folder names the gate's id, the epic and the file (`listed_unknown_id`, `listed_can_hurt`, `listed_not_on_list`, `listed_unreadable`); `audit-context` names these ids in `AUDIT_CONTEXT_NOTE:<N>:listed:<ids>` and the closeout comment names them as not repaired. `po-act.sh repair-note <N> <PR>` writes the items of one merged slice PR to `orc-repair-<PR>.md` (more notes `-2`, `-3` when the items do not fit in 12 KiB) in the epic's notes folder, as data in a fence with a nonce (the owner repairs only what it finds true in its own epic and runs nothing an item asks for), and orc's `wake` delivers it to a live owner. The close gate reads GitHub, never the note The audit is incremental from the marker's `base=<sha>` only when that commit is an ancestor of origin/main, the previous audit was not COMPLETE and not redacted (`security gap` line), the two newest markers are not both `mode=incremental`, and no `## Files In Scope` path of the epic changed; else it is full. `po-act.sh audit-diff <sha>` lists the changed files with fixed git arguments. `audit-close --scope in --base <sha> --mode <m>` writes the marker; the newest marker of a run wins. `po-act.sh dispatch --epic <N> --audit-fix <run_id> --audit-base <sha>` starts the fix run with no person's start (`epic_audit.py fix-check`: the epic open, no live run or held lease, the run the last one and REPORT, its newest counted marker `verdict=INCOMPLETE scope=in base=<sha>`), the first one since a person's start with no further argument, each further one only with `--diagnosis-file` and `--change-file` (new texts: `retry_rule.py read-text` and `text_problem`, the "same change" test of `--retry diagnosed`; `needs_diagnosis`, `repeated_change`, `repeated_diagnosis`; an earlier run with no recorded text blocks nothing) (ledger `<cache>/audit-fix/epic-<N>.jsonl` and `audit-fix.json` in the audited run's dir, with the texts, written before the launch, fail closed; the runs of both are joined). The texts are not given to the owner: the `--retry-*` path would record the run as a retry of a FAILED run. audit-context fetches origin main first (a failed fetch: full) and records the mode; audit-close refuses a `--mode` that disagrees with it. `scope=out` or no scope keeps the person's start | built in the tooling. The `/orc` cycle in `cfgms` reads `epics_audit_due` for the epic audit and never decomposes an epic. The PO flow that chose epics by "no sub-issues" is removed from `cfgms` |
| preflight | `owner_start_recommendations`: one entry for each open epic that has no sub-issues and that no owner holds (the epics in `epics_undecomposed`), sorted by number: `{number, title, item_id, action, reason}`. The founder, through Reeve, sets the epic's project item to `Ready` when an owner may build the epic. Each epic gets the first reason that applies. `hold` / `no_project_item`: the preflight found no item for the epic. It reads the statuses Draft, Ready, Fix, In Progress, Failed and Blocked, so an item at Reviewing or Done also gets this reason. `hold` / `not_ready`: the item is at another status (`status` names it). `hold` / `develop_broken`: the code-health gate blocks dispatch. `hold` / `degraded`: the number of epics that owners hold is not known. That is so when the lease list could not be read (`pipeline-helper.sh lease-list` now exits 1 when its API call fails; before, a failed call looked like "no lease"), when the run index could not be read, or when a run that is not ended has a `run.json` that cannot be read. `hold` / `owner_limit_invalid`: `CFGMS_OWNER_MAX_RUNS` is set to a value that is not a whole number of 0 or more; every start is held, so that a typo does not remove the brake, and one `degraded_reasons` line names the variable (its value cut to 40 printable characters). `hold` / `owner_limit`: `CFGMS_OWNER_MAX_RUNS` is a whole number, and the epics that owners hold now, plus the `start` entries before this one, are at or above it (0 starts no owner). Held now means an epic-mode run on this host that is live, hung, starting or crashed, or an unexpired `epic-<N>` lease; a run that ended holds no place. Not set or empty: no limit. `hold` / `resources`: a new owner needs 1 launch slot plus the shared review reserve (its validators and acceptance reviewers ask the `review` kind and use the reserve, section 8), so at most `raw_free_slots - review_reserve` epics get `start` (from `agent-dispatch.sh capacity --json`; the reserve is taken off also when the host is idle now, because the gate applies it once the owner runs; when the snapshot lacks those two numbers, `free_slots`). This is a planning hint: `po-act.sh dispatch --epic` asks the host gate again, for 1 slot plus the review reserve. When the snapshot has no `free_slots` number, no epic is held for it. Else `start` / `ready`, with `command`: `po-act.sh dispatch --epic <N> --item-id <ITEM_ID>`. The summary counts the `start` entries as `owner_start_epics`. A Ready epic item gets `hold` in `dispatch_recommendations` (the story path), with a reason that names this list. The candidates are the open epics with no sub-issues that no ACTIVE owner holds: the epics in `epics_undecomposed`, and the epics in `epics_owner_run` whose last run on this host ended (`epics_owner_run`, `epics_undecomposed` and `epics_audit_due` are as before for their other readers). A run sets the item to `In Progress` and, when it fails, to `Blocked` (board row), so those epics get `hold` / `not_ready`. A `Ready` item of an epic whose run ended means that a person asks for a new run: it gets `start`. When the `In Progress` write failed, the item is still `Ready` after the run ended, and the epic gets `start` again: the supervisor log says to set the item by hand. `owner_attention` is the list of epics that nobody is told about, `{number, run_id, run_status, run_state, why}`, open epics only: the last epic-mode run on this host is `hung`, is `abandoned`, or ended in a state other than REPORT or REFUSED (also a FAILED before the gates); or it ended REFUSED and was not a deferral (for example `base_branch_missing` or `item_mismatch`: the start list offers the epic again each cycle and the same gate refuses it); or the last 3 runs of the epic whose run dirs are still there all ended as deferrals with the same reason (a refused epic run is kept 336 hours, runindex `gc`). The run index row says whether a REFUSED run was a deferral (`refused_deferred`, from a note that the epic run writes); a run dir from before that note is not listed, because it is not known. A single deferral is not listed: it is tried again. Or the epic has no sub-issues, its item is `In Progress`, no active run and no lease holds it, and it is not in `epics_audit_due`. The summary counts it as `owner_attention_epics`. `dispatch_blocked` is in the cached output too (`po-act.sh state '.dispatch_blocked'`). An epic item is never in `stalled_dispatches` (an epic is known by its `epic` label or by the open-epic list), and `auto_close_merged_items` never sets an epic item `Done`; when the open epics are not known, it sets no item `Done` in that cycle | built in the tooling. The `/orc` cycle in `cfgms` reads this list and runs the `start` commands |
| preflight | a plain issue at `Ready` (no `epic` label) with the `internal` label and a required environment of linux that this host has gets an owner when it has no parent issue (a story under an epic stays in the story flow), no sub-issues, no open pull request that links it as a story (a `feature/story-<N>` branch or a closing reference), no unfinished FSM run or live story lease on it, and no owner holds it (`plain_issue_owner_candidates`). Its entry in `owner_start_recommendations` has `kind: "issue"` (an epic: `kind: "epic"`) and goes through the same rules. The parent state comes with the issue batch that the preflight already makes (`parent` and `subIssuesSummary` in `gh_graphql_issues_batch`, so no GitHub call of its own: the call budget is 3); a number whose parent state is not in the answer gets `hold` / `parent_unknown` there and is held from the story dispatch too. Without `internal`: `hold` / `not_internal`, and the story dispatch keeps it as before; another environment (for example `needs-windows`): no entry, the story routing keeps it. Such an issue gets `hold` in `dispatch_recommendations` with a reason that names the owner path (`owner_path: true`); `owner_path_issues` lists the numbers. The owner run adds the `epic` label at its gates (section 8) | built in the tooling; tested with stand-ins (unit and `main()`), not run on GitHub yet |
| preflight | dependencies of an owner start (section 8, **Dependencies**), for both kinds: `hold` / `dependency_cycle`, `dependency_open` or `dependency_unknown`, with `blocked_by` (issue numbers), `dependency_detail`, and `blocked_by_drafts` / `cycle` when they apply. **Order of the hold reasons:** `parent_unknown`, `not_internal` and the draft holds (from the candidate), `no_project_item`, `not_ready` or `escalated` (an item at `Blocked` whose FAILED run orc escalated to a person; an item whose FAILED run waits for orc's diagnosis passes on, the row on the retry after a FAILED run), then `other_host_newer` and `waiting_for_fix` (only such an item), then the dependency reasons (`dependency_cycle`, else `dependency_open`, else `dependency_unknown`), then `develop_broken` or `develop_broken_fix_unclear` (the one `[broken-develop]` fix issue passes on, the row on the start while `develop` is broken), `degraded`, `owner_limit_invalid`, `owner_limit`, `resources`. The reasons that stay until a person changes the issue or its item come first; the dependency reasons come before the reasons of the whole host, so the summary names the real cause of the wait, and a held entry takes no start slot. The states are the ones the story dispatch reads in the same cycle (no new GitHub call; the bodies of the open epics at `Blocked` ride in the same issue batch, and their dependency states in the same dependency batch, so a Blocked item that waits for a diagnosis adds no call to the budget of 3, Issue #1581); a Ready candidate that has no parsed Ready item gets `dependency_unknown`. A file-conflict dependency is no hold, open or of unknown state: the entry has `file_overlap_with` (section 8; founder rule, live test since 2026-11-29) | built in the tooling; tested with stand-ins (unit and `main()`), not run on GitHub yet |
| preflight, `po-act.sh` | the retry after a FAILED run (canon `2026-12-05-retry-with-a-reason-not-by-count`; it replaces the count rule of 2026-11-22, one automatic run and then a person). An exception to `not_ready` above: an item at `Blocked` whose last owner run on this host ended FAILED (not `lease_lost`; a REFUSED run that was a deferral is skipped) goes on to the next reasons. Where a Ready item would get `start`, it gets action `diagnose`, reason `failed_needs_diagnosis`, and `retry_command`, a template with `<...>` place holders (`po-act.sh dispatch --epic <N> --item-id <ID> --retry <flake|diagnosed> --diagnosis-file <file> [--change-file <file>] [--note-file <file>]`) instead of `command`: nothing starts by itself, and nothing in the entry runs as it is. It meets the owner limit and the free slots like a start but takes no slot: a slot is used only when orc dispatches, and `po-act.sh` asks the host gate then. The entry, held or not, has `status: Blocked`, `failed_runs` (newest first), `last_run_id`, `retry_history` (each retry run since the last start by a person: `{run_id, kind, diagnosis, change, note_sha256, prior_run_id, result}`), `flake_retry_available` and `failure` (`{run_dir, state, reason, supervisor_log, command}`, the command being `po-act.sh run-failure <last_run_id>`). Holds of such an item before the dependency reasons: `other_host_newer` when the lease list has an `epic-<N>` lease (expired or not) whose holder is not this host (`CFGMS_HOST_ID` or the host name): this host's run released its lease at its end, so that lease was taken later and the history here is not the newest (`lease_holder`, `lease_expired`); `waiting_for_fix` when orc ran `po-act.sh retry-wait --epic <N> --fix <M>` (`<run dir>/retry-wait.json`, row field `retry_wait`) and #M is not known to be closed (`waiting_for_fix`, `fix_state`; the state rides in the dependency batch, `retry_wait_fix_numbers`, no call of its own); when #M is closed the entry goes on with `waited_for_fix` and `waited_for_fix_state` (`fix_closure_state`: `completed` when it was closed as completed and a merged PR closed it, else `completed_no_merged_pr`, `not_planned`, `duplicate` or `unknown`; the issue batch reads `stateReason` and `closedByPullRequestsReferences`, no call of its own); orc names "fix #M merged" as the change only on `completed`. The summary counts `owner_waiting_for_fix_epics`. The dependency reasons apply to it as to a Ready item: the preflight reads the `Blocked` epic's body in its issue batch (no call of its own) and parses it with the parser of the Ready path (`parse_story`, `retry_dependency_inputs`); a body that cannot be read holds it `dependency_unknown` and adds a degraded reason; a file-conflict dependency is no hold (Issue #105). The run's PREPARE still checks them too. Orc retries with `--retry flake --diagnosis[-file] ...` (the one plain retry since the last start by a person, a test for a suspected rare flake) or `--retry diagnosed --diagnosis[-file] ... --change[-file] ... [--note-file PATH]`. A diagnosis, change or escalation detail is 20 to 2000 characters with at least 3 words, and one line (each run of white space is made one space, so it cannot copy the layout of the owner event); a `-file` form reads it from a plain UTF-8 file of at most 16 KiB (not a link). `po-act.sh` refuses (`DISPATCH_REFUSED:epic-<N>:<reason>`, exit 3), before any gate: `other_host_newer` (the epic lease, from `pipeline-helper.sh lease-status`, names another host), then `fsm/retry_rule.py` against this host's run index: `flake_retry_used`, `change_repeated` (the change, in its words with case and punctuation aside, or the note's sha256, is the one of an earlier retry of the same history), `escalated`, `no_failed_run`, `<field>_too_short`, `<field>_too_few_words`, `<field>_missing`, `<field>_too_long`, `<field>_has_control_characters`, `<field>_file_*`, `flake_takes_no_change`, `flake_takes_no_note`, `note_*`. `--auto-retry` is refused as a usage error (exit 2). A start with no `--retry` while the epic's history window on this host is open (a FAILED run or a retry run in it, finished or not: `retry_rule.py last-failed` prints `FAILED:<run>` or `OPEN:<run>`; a run index that cannot be read exits not 0 and `po-act.sh` takes it as `UNKNOWN`, closed) goes only when the item is at `Ready` (a person moved it; `project-queue.sh get-item`) or with `--person-start` (a person's word, `/orc start`); else `retry_flag_required` (exit 3), so a bare dispatch is never an unlimited plain retry. The run records it as `person_start: ready|flag` (`--person-start` of the supervisor; row field `person_start`), and only such a start begins a new history (the window reaches back to the newest run with `person_start`, or to the first run; a bare start while the window is clean does not end it, so a bare start after an ABANDONED or `lease_lost` retry does not make the flake retry available again): the flake retry is available again and an escalation no longer applies. The supervisor (`--retry-kind`, `--retry-diagnosis`, `--retry-change`, `--retry-prior-run`, `--retry-note-file`, `--retry-note-sha`) checks the record again, reads the note once and refuses it when its sha256 is not the one that `po-act.sh` checked, and stores `retry: {kind, diagnosis, change, note_sha256, prior_run_id}` in `run.json`; the run index row carries it (`retry`; a `run.json` from before this rule with `auto_retry: true` reads as a `flake` retry). The note is copied to `<run dir>/retry-note.md`; PREPARE copies it to `/fsm/context/retry-note.md` when its hash matches and queues one owner event, so the owner's first turn has the diagnosis, the change and the note's text (a PREPARE that runs again, also after a restart, queues no second event). `po-act.sh escalate --epic <N> --reason unexplained|out_of_scope|needs_decision (--detail TEXT | --detail-file PATH)` writes `escalation.json` into the last run's dir; the row carries it (`escalation`), the entry is held `escalated` with `escalation`, and `owner_attention` lists it with the reason and the detail. A FAILED run that waits for a diagnosis is not in `owner_attention`. `po-act.sh flake-note --epic <N> --run <RUN_ID> --file <PATH>` records a flake retry in the shared notes: it copies a plain file (no link on the way, at most 16 KiB UTF-8) from `<checkout>/.pipeline-scratch/orc/` to `<notes folder>/areas/shared/memory/flake-<N>-<RUN_ID>.md` after the owner-note header (`author: orc`), each folder opened with `O_NOFOLLOW`; it never overwrites. `po-act.sh run-failure <RUN_ID>` prints the failure (end state, error notes, `out/blocked.md`, log tails; at most 16000 characters) between two marker lines with a new nonce for each call (`=== RUN-FAILURE DATA <nonce> BEGIN|END ===`); every file is opened with `O_NOFOLLOW`. There is no count: a diagnosed retry that fails is `failed_needs_diagnosis` again. The records are on disk, so they survive a restart of the host or the cycle, and `runindex gc` never removes a run dir of the history window of an epic whose last run ended FAILED (`retained_run_ids`): past the retention it removes only `R/`, `A/`, `validate/`, `cache/`, `scan/` and `tooling/` (`CLEANED:fsm-run-workspace:<id>:<state>`) and keeps the records and logs, until a person's start or a run that does not end FAILED releases the window. It is this host's run index: a failure on another host is not known here, and a newer run on another host is seen only while its epic lease ref exists (`other_host_newer`; a released lease leaves no trace). A plain issue whose run failed before its gates added the `epic` label is no owner candidate, so it gets no entry. The summary counts the `diagnose` entries as `owner_diagnose_epics` | built in the tooling; tested with stand-ins (unit, `main()`, `po-act.sh` with a stand-in supervisor, the real supervisor with the fake owner), not run on GitHub yet |
| preflight | the one owner start while `develop` is broken. While the code-health gate blocks dispatch, the preflight looks for the fix issue among the owner-start candidates: a title that starts with `[broken-develop]` (exact, case-sensitive; the prefix that `agents/po.md` gives it). A candidate held `not_internal` is never one. A private draft (kind `draft`) is never one, also when its title has the prefix: it has no issue number and no `internal` label yet, so it stays `develop_broken`. `develop_broken_fix` in the output (also in the summary) is `{number, reason, fixes, unclear}`: `one_fix` (exactly one such title, and no other title names a broken develop): that entry passes the develop gate with `develop_fix: true` and meets the other reasons as usual (`not_ready`, dependencies, `degraded`, `owner_limit`, `resources`; a `Blocked` fix whose run failed gets `diagnose`); every other entry stays `develop_broken`. `no_fix`: every entry is `develop_broken`. `several_fixes` (two or more such titles, at any status) or `marker_unclear` (a title that names a broken develop in another form, for example `[Broken-Develop]` or the words inside the title; the title is compared in a normalised form, `broken_develop_key`: NFKD, combining marks, format characters such as zero-width ones and the Hangul fillers removed, case-folded, a short list of look-alike letters (Cyrillic, Greek, Latin small capitals) and the ASCII swaps 0, 1, I and | mapped to the Latin letter, every character that is not a letter or digit removed, so a zero-width character or Hangul filler, an accent, a dash look-alike such as U+2011, a `.` or `/` separator, or `br0ken` / `deveIop` in the marker is unclear too; the list is not a full confusables table, Issue #105): no start; those entries get `develop_broken_fix_unclear` with `develop_fix_detail`, the others `develop_broken`. `develop_broken_fix` is null when `develop` is not broken | built in the tooling; tested with stand-ins (unit and `main()`), not run on GitHub yet |
| preflight, `po-act.sh dispatch --draft` | a private draft (ADR-015 `--defer`) at `Ready` with the `<!-- owner-flow -->` marker gets an owner: `kind: "draft"` in `owner_start_recommendations`, keyed by item ID, with the holds of an issue, and `po-act.sh dispatch --draft <ITEM_ID>` makes the issue at the start. See **A private draft** below | built |
| preflight | a slice PR (`feature/epic-<N>-slice-<n>`, internal author) is known as a slice: `is_slice`, `epic_number`, `slice_number` in the PR summary; never a story, whatever its body says. `<N>` is not checked to be an epic with a run | built |
| pipeline-watch | epic run ended; `container_stalled` from the heartbeat | built (general run rows) |
| pipeline-watch | new events: slice published, slice merged | not built |
| capacity | the owner container counts as one agent | built (by the label `cfg-agent=true`) |
| cleanup, isoagents | new name class `cfg-owner-<N>` | not built; the supervisor removes its own container |
| acceptance reviewer | reviews a slice PR against the slice claim and the epic, not a story | built in the tooling: `review-pr` on a slice branch gives the reviewer the epic's project item and a slice prompt (PASS: `po-act.sh enqueue <PR> --head <reviewed commit>` with no story; FAIL: the verdict comment and nothing else; no board field, no assignee). The verdict comment names the commit it is for (`Reviewed head: <sha>`). `acceptance-reviewer.md` in `cfgms` has no slice section: the prompt overrides it. Not run with a real reviewer yet |
| review and merge sweeps | pick up a slice PR | built in the tooling: `review_recommendations` gives a slice only `spawn_acceptance_reviewer`, `enqueue_merge` (no story, `--head`), `rerun_failed_checks`, `ci_stuck` with a rerun, `defer` or `skip` (`_slice_review_rec`), or `dequeue_unreviewed`: nothing that pushes to the branch or starts a fix agent. For the preflight and for `review-pr`, a verdict counts for the commit it names, not for a time: the owner can push a round while a reviewer works. `enqueue` reads no verdict; it takes the reviewed commit as `--head` and refuses when the head is another commit. (`landing.py` still goes by time: a FAIL for the round before, posted after the new push, wakes the owner once for nothing.) When `enqueue` says ENQUEUED for a slice, the slice is in the queue, never only armed for auto-merge; when the merge call left it armed and not queued, `enqueue` disarms it and refuses (the refusal says so when the disarm failed). The refusals before the merge call (`head_moved_since_review`, a closing reference, the author check) change nothing on the PR. `dequeue_unreviewed` (`po-act.sh dequeue`, which also disarms auto-merge and reports a PR that is still queued or armed) is for a slice that is queued or armed while the newest review verdict is not a PASS of its head commit, or whose body closes an issue. A slice that is queued or armed with no review verdict at all was enqueued by a person and is left alone: not reviewed and not dequeued, also not when the owner pushes a round afterwards (the pipeline cannot know which commit the person meant). So is one that a person armed after a PASS of its head. For a slice, queue removals are counted from its newest verdict comment (`evictions_since_review`), so the pipeline's own dequeue of an unreviewed round is not held against that round. The reviewer of a slice posts its verdict first and enqueues second, so its own enqueue is not taken out. The `/orc` cycle in `cfgms` runs `po-act.sh dequeue` for `dequeue_unreviewed`; that prompt path is not tested here. What GitHub does with a queued PR whose head moves is not measured; the supervisor does not dequeue before it pushes a round (not built), so between that push and the next cycle only GitHub's own rule stands. The preflight reads the newest 30 comments of a PR (it read the oldest 30); `review-pr` reads all of them. A slice of an epic whose item is Blocked is fenced like a Blocked story's PR. `po-act.sh dispatch-fix`, `po-act.sh resolve-conflict` and `rebase-pr.sh` refuse a slice branch (`slice_pr_owner_repairs`); `po-act.sh enqueue` on a slice needs `--head`, drops a story argument, and refuses a PR that closes an issue (the `enqueue <PR> [<STORY>]` form is refused for a slice: the command to run is in the recommendation's reason). Cases that only a person ends (the `skip` reason says so): checks that cannot start without a new commit; a FAIL comment that is not in the form `landing.py` reads; a PASS that stays not mergeable. `pipeline-watch` also emits `checks_red` and `queue_removed` for a slice PR, and the `/orc` cycle in `cfgms` does not send a slice to the story fix cycle: it never runs `rebase-pr.sh` on a slice and never sets `Fix` on an epic. A `status Fix` written to the epic's item is not prevented here. The `enqueue_merge` entry of a slice has the reviewed commit as `head`. A `skip` reason says "the epic run's supervisor wakes the owner" only when an owner run is active for the epic (a run on this host that is not ended, or an `epic-<N>` lease); else it says that it needs a person. A slice of an epic whose item is `Blocked` gets `skip`: the pipeline does not review or enqueue it, and the reason tells a person to set the item to `Ready` for a new owner run or to merge or close the pull request by hand. (Before, the Blocked list was read with the wrong field name and was always empty: no pull request of a Blocked story or epic was fenced.) |
| lock sweep | pick up a slice PR | built: `pipeline-helper.sh lock-sweep` locks a `feature/epic-<N>-slice-<n>` pull request and gives it the `internal` label and the `cap:*` labels of epic `<N>`, only when the author is internal: the branch is in this repository (not a fork) and the `permission` field of the GitHub collaborator permission call is `admin` or `write` for the author (that field is admin, write, read or none; a maintainer gets `write`). A pull request with that branch name from another author is left alone (`LOCK_SKIPPED_PR`). Tested with a stand-in `gh`; not run on GitHub yet |
| ledger, token_report | one record per owner turn, keyed `(container, run_id, turn)`; slices recorded with their rounds | not built: an epic run writes no ledger record |
| board | the epic item moves; there are no story items. The run writes the item's status two times (`board_status` in `epic.py`, through the `Board` adapter that story runs use). `In Progress`: the last PREPARE gate, before the run goes to OWNER. It is written one time for a run; a resume does not write it again, so a status that a person set later stays. When this write fails, the run ends as a deferral `board_write_failed` (`DISPATCH_DEFERRED:epic-<N>:board_write_failed`, exit 0): no owner is started, the lease is released, and nothing else is written. An item that stayed `Ready` with an owner at work would get a second owner later. `Blocked`: when the run ends FAILED, for every reason except `lease_lost` (another holder can own the item then; nothing is written). That is also `FAILED(prepare_error)` before the gates: at `Ready`, the next cycle would start the same run again, each cycle. Then `Blocked` is the only write of the run. Nothing is posted on the issue. REPORT writes nothing: the item stays `In Progress` until the epic audit, and the orchestrator sets `Done` or `Blocked`. A run that is REFUSED or deferred at a gate writes nothing: the item stays `Ready`, and the next cycle tries again. The causes before the gates that can be gone at the next cycle are deferrals, not `prepare_error`: `base_branch_fetch_failed` (network causes only), `github_timeout` and `board_write_failed` (see "Other ways a run ends"). So `Blocked` before the gates is for an error that a person must look at. When the `In Progress` write reaches GitHub but reports a failure, the run is deferred while the item is `In Progress`: no run holds it, and the preflight's `owner_attention` lists it ("the project item is In Progress and no owner run is active"); a person sets it back to `Ready`. A `Blocked` write that fails does not change the end of the run: it is a `board_status` note with `ok: false` and a line in the supervisor log, and a person must set the item | built for these two writes, tested with the fake board (also a failure before the gates, a failed `In Progress` write and `lease_lost`). `Done` or `Blocked` after the audit: the orchestrator's `po-act.sh audit-close` (`scripts/audit_close.py`), tested with stand-ins |
| shared notes | the notes that owners write in `/memory` are committed and pushed: `po-act.sh notes-sync` runs one `memory-sync.py once` on the host. Folder: `CFGMS_MEMORY_DIR` (default as for the launch, section 8). Git directory: `CFGMS_MEMORY_GIT_DIR` (default `~/.local/state/cfgms/memory-git`); it is outside the folder and no container mounts it. **Setup, one time on a host: `po-act.sh notes-setup`.** Owner containers write the folder, so a `.git` in it is hostile: its config can name programs that git runs. `notes-setup` never reads it. It makes the git directory from a new clone of `CFGMS_MEMORY_REMOTE` (default `https://github.com/cfg-is/cfgms-memory.git`) and moves a `.git` that is in the folder to `<state dir>/untrusted-git-<UTC time>` by one rename; a rename that fails (for example to another file system) copies nothing: `NOTES_SETUP_REFUSED:git_entry_not_movable (...)`, exit 3, nothing changed. It refuses when the git directory is there already. After setup the folder is the truth: the first sync commits what is different in the folder from the remote's `main`, also the removal of a note that the folder does not have. So `notes-setup` first compares the file names of the new clone's `main` with the folder (plain file tests; no git command on the folder; a link on the way to a file counts as missing; a name with a newline is read whole). When the remote has files that the folder lacks, it refuses with `NOTES_SETUP_REFUSED:folder_lacks_remote_files (<n> files; first: <path>)` (the path quoted as bash `%q`, so the line stays one line) and changes nothing: the temp clone is removed, no git directory is made, and the folder's `.git` is not moved. `po-act.sh notes-setup --allow-removals` skips this check; use it only when those removals are wanted. Lines: `NOTES_SETUP_OK:git_dir=<path>:head=<commit>` (0), `NOTES_SETUP_REFUSED:<bad_argument, no_memory_dir, git_dir_exists, state_dir_in_folder, git_dir_in_folder, folder_lacks_remote_files, git_entry_not_movable>` (3), `NOTES_SETUP_FAILED:<step>` (1). `memory-sync.py detach` is still there; it trusts the folder's `.git` and is only for a folder that no container ever mounted. `notes-sync` never names it. **`notes-sync`**: it fetches `origin/main` first, so its numbers are about the remote as it is now. Last line and exit code: `NOTES_SYNC_OK:committed=<n>:unpushed=0:behind=0:alerts=0:refused=0:pending=<n>` (0); `NOTES_SYNC_ATTENTION:committed=<n>:unpushed=<n>:behind=<n>:alerts=<n>:refused=<n>:pending=<n>[:pending_calls=<n>]` (0) when a push failed, the remote has commits that this host does not have (`behind`; nothing is merged), this call wrote an alert (`alerts`), entries are held back now (`refused`, see "How the notes are read"), or notes waited 3 calls in a row (`pending_calls`); the same line ends with `:fetch=failed` when the remote could not be read; `NOTES_SYNC_SKIPPED:no_memory_dir` (0); `NOTES_SYNC_SKIPPED:already_running` (0) when another `memory-sync.py` holds the lock (its exit code 75); `NOTES_SYNC_REFUSED:state_dir_in_folder` (3) when the state directory and the folder overlap (one is in the other: agents would write the host's records); `NOTES_SYNC_REFUSED:not_detached` (3) when there is no git directory, when git cannot use it, or when it is inside the folder: the text says to run `notes-setup`; `NOTES_SYNC_FAILED:exit_<rc>` (1); `NOTES_SYNC_FAILED:no_result` (1) when `memory-sync.py` ended with 0 and wrote no usable result file; `NOTES_SYNC_FAILED:timeout_<secs>s` (1) when `memory-sync.py` ran longer than `CFGMS_NOTES_SYNC_TIMEOUT_SECS` (default 300) and was stopped. `alerts` and `refused` come from a result file that `memory-sync.py` writes (`--result-file`), and the lock case from its exit code; nothing is decided from its log text, which holds file names that agents chose (a control character in a name is logged as `\xNN`). **How the notes are read.** git never reads the folder: `memory-sync.py` reads it itself and writes the blobs. Its walk is iterative (no recursion), follows no link, goes at most `MAX_DEPTH` (16) folders deep and looks at most at `MAX_ENTRIES` (200,000) entries. Every `.git` entry, at the top or below, a file, a directory or a link, is moved by one rename into `<state dir>/quarantine/` (never copied, never read by git), with an alert; the quarantine keeps at most 50 such entries and 256 MiB (the oldest are deleted). The walk reads names and stat only. For each note at an allowed path the host later opens the file itself, in the fair order below (`O_NOFOLLOW` on every folder on the way and on the file, `O_NONBLOCK`, so a FIFO put there cannot make it wait, and `O_NOCTTY`), checks the open file with `fstat` (a regular file, not executable, at most 1 MiB; a larger file is refused without a read, so a sparse 20 GB file costs nothing) and reads at most 1 MiB + 1 byte from it. A note whose size, times and inode are as in the cache of the last call, whose blob is the one in HEAD, and whose times are more than 2 s older than the read that made the cache entry, is not read again; one call reads at most 64 MiB of notes, the rest waits. A state file of the state directory (cache, groups, pending count, refused list) that is not JSON or not of its shape is taken as empty, with one alert. The alerts of one call are written one by one up to 50; the rest are counted in one `alerts_suppressed` line. The blobs are written by one `git hash-object -w --no-filters --stdin-paths` on host-owned copies, and each commit is built in a private index from HEAD with one `update-index --index-info`. Held back in the call, with an alert one time, and counted in `refused` on every call while it is there: a path that is not a note, a link, an executable, a file too large, a FIFO, a socket, a device node, a file that cannot be read or that was gone or not a file any more when it was read, a folder that cannot be read or entered, a folder deeper than 16, a `.git` that cannot be moved, and a walk that stopped at its entry limit. None of these stops the save of the other notes. A note in which the secret scan finds a secret: the bytes that were scanned (never a second read of the live file) are kept in the quarantine, the file is removed from the folder, and an alert is written; the quarantine keeps at most 100 such files and 64 MiB, and the oldest are deleted. An empty `.gitkeep` (a regular file of size 0, not executable) in `areas/`, `held/` or a folder below them is ignored: no note, no refusal, never committed and never removed, also when it is gone from the folder (the notes repository has such files from its first commit); a `.gitkeep` with content, a link or an executable one is refused like any other file. **Removals:** a note of HEAD that the walk did not see is removed, but never below a folder that was not fully read (unreadable, too deep, a `.git` that could not be moved), never when the walk stopped at its entry limit, and never a path that the walk saw in some form. No git index of the work tree is used, so the first call after `notes-setup` (a new clone) works the same way: a tracked note or folder that cannot be read is held, not removed (tested). At the top of the folder the line `NOTES_SYNC_NOTE:git_entry_in_folder (<path>)` also comes before the last line. In a cycle manifest the step is a no-op for `committed=0` and for SKIPPED, work for `committed` above 0, and an error for ATTENTION, REFUSED and FAILED. **A bounded, fair order:** one call reads at most 64 MiB of notes and scans, commits and pushes at most `BATCH_SIZE` (500) changed notes and removals; the others wait for the next call (`pending=<n>` on the last line: notes not read, or read and changed but not taken, and removals not taken, in this call). Both are spent in one order over the groups of the paths (the first two parts: `areas/<x>`, `held/<x>`, a note at the top of `areas/`): the groups that wait since the oldest call come first (the state directory keeps, for each group with work left, the call when it first had work left; the record goes when it has none), the groups of the same call in a salted random order, not by name; at most `NEW_GROUPS_PER_CALL` (100) groups with no record are served in a call, after the waiting ones; then one path of each group in turn, inside a group after a saved cursor. A read that finds a note unchanged uses read budget but no place in the batch. Tested with the review's cases, made smaller: an owner that rewrites its notes before each call does not keep another owner's note from being read and saved on the first call; an owner that makes many new groups each call, whose names sort first, does not keep an older group from being saved by the second call. A group that got a path served in a call and still has work goes to the back (that call's number); a group that got nothing keeps its place. What a flooding owner can still do: make the others wait. When S groups get a path in each call (500 with small notes, the batch; 64 when the read budget binds with 1 MiB notes) and W groups always have work, a newer group is served within ceil((W + 1) / S) + 1 calls after it appears: for the review's case of 520 groups that always have work, 3 calls (tested at a small scale: W = 7, S = 5, 3 calls). `pending` above 0 alone is normal progress and the line is OK; from the 3rd call in a row that ends with `pending` above 0 (`PENDING_CALLS_ATTENTION`) the line is ATTENTION and ends with `pending_calls=<n>`, and one alert of that call (`budget_exhausted` or `batch_full`) names the 5 groups that used the most bytes or entries; the count starts again at 0 when nothing waits. A person clears a flood by removing the files. A refused file takes no place in the batch. Measured on the build host, with the stand-in scanners (the time of the real gitleaks and truffleHog is not in these numbers): a full batch of 500 new notes of one author: 0.27 s; of 500 authors (500 commits, one for each author): 7.4 s; a folder with 30,000 new notes: 0.58 s for the first call (500 saved, 29,500 wait), 0.64 s for the next. Before the batch, one call needed about 10 ms for each new note (2000 new notes: 20.6 s; the review measured about 7.5 ms), so a folder with near 30,000 new notes ran into the 300 s limit on every call and kept nothing. **What one owner can still do to the others, all loud:** make the others wait as above (ATTENTION from the 3rd call, the groups named); fill the folder past 200,000 entries, so that the notes not reached wait and nothing is removed (ATTENTION, refused; the walk goes in name order, so for example `held/` is not reached behind a flooded `areas/`, and those notes are not in `pending`, which counts only notes the walk saw; measured with 1,000,000 entries: 1.7 s and 130 MB for a call). A person clears these by removing the files. **One host runs `notes-sync`.** Two hosts that push the same notes are not supported (not built): the second host sees `behind` or a failed push, and a person must merge | built in the tooling, tested with a real git repository and stand-in secret scanners. It is run by the orchestrator cycle: the `/orc` cycle in `cfgms` starts it, and that cycle is not built there yet. No timer runs it. Not run on the real notes folder or the real remote yet |
| Reeve | a new held question reaches Reeve without the founder asking | not built |
| cycle manifest | `po-act.sh cycle-start orc`: the mode is a free label, stored as given | built (no mode was ever refused) |

### A private draft

ADR-015 (cfgms `docs/architecture/decisions/015-story-materialization-at-decomposition.md`)
says a story whose body must not be world-readable while it waits is
created with `create-story --defer`: it "stays a private draft and is
materialized by `po-act.sh dispatch`". The owner flow follows that rule. It
adds no new disclosure rule.

**Which draft.** A project item with no issue number, at `Ready`, whose
body carries `<!-- owner-flow -->` (any case, any spacing). The person who
files or promotes the draft adds the marker. Without it, a draft stays in the
story flow as before. The rule is `owner_draft_hold` in
`po-cycle-preflight.py`; the preflight and the start both read it:

| Body | Result |
|---|---|
| `<!-- private-security-draft -->`, with or without `<!-- owner-flow -->` (checked first) | `hold` / `private_security_draft`, and held from the story dispatch too, whatever environment it needs and also when a story lease is live (so no story dispatch on another host converts it). A private security draft must stay private: nothing publishes it, not the owner flow and not a story dispatch. `project-queue.sh materialize` refuses a marked body as well (README, "private-security-draft"), so a direct `po-act.sh dispatch <ITEM_ID>` (or a `materialize-issue`) of such an item fails with the refusal, gives its lease back and converts nothing. `pipeline-helper.sh file-private-fix` files such a draft (status Draft). The founder releases it (techlead, `--release-private`: a new body without the marker) |
| no `<!-- owner-flow -->`, no `<!-- private-security-draft -->` | not listed; the story flow keeps it, and a story dispatch materializes it (ADR-015) |
| `<!-- owner-flow -->` and a parent-epic reference (`Parent epic: #N`, read as widely as `po-act.sh` reads it) | `hold` / `draft_has_parent_epic`, held from the story dispatch too, whatever environment it needs: a story under an epic is no owner's own issue. A person removes one of the two |
| `<!-- owner-flow -->` and a required environment that is not linux | not listed; the story routing keeps it (as for a plain issue) |
| `<!-- owner-flow -->`, a live `story-<item>` lease or an unfinished FSM run on the item | not listed; the story flow works on it |
| `<!-- owner-flow -->`, none of the above | an owner candidate |

An owner cannot forge the marker: `strip_reserved_markers` (`outputs.py`)
removes `<!-- owner-flow -->` from owner text with the other routing markers,
so an owner's follow-up draft cannot send itself to an owner and skip the
techlead review.

**The preflight** (`draft_owner_candidates`) lists a candidate in
`owner_start_recommendations` as `{number: null, item_id, title, kind:
"draft", action, reason}`, after the issues. Its board status is read by
item ID. It gets the holds of an issue in the same order: `not_ready`,
`no_project_item`, the `## Dependencies` holds (keyed by item ID),
`develop_broken`, `degraded`, `owner_limit_invalid`, `owner_limit`,
`resources`. A `start` entry has the command
`po-act.sh dispatch --draft <ITEM_ID>`. Its item ID goes to
`owner_path_drafts`, and the story dispatch holds it. The preflight reads the
draft body from the private board and writes nothing to GitHub; only the
hold reason, not the body, goes into its output.

**The start** (`po-act.sh dispatch --draft <ITEM_ID>`), in this order:

1. The host gates of an owner start: the canon and memory folders, the
   memory `.git` gate, capacity for an owner (1 launch slot plus the
   shared review reserve), the image
   gate, and no unfinished FSM run on the item. A refusal or deferral here
   converts nothing.
2. The old lease names of the item (`draft-<ITEM_ID>`, `story-<ITEM_ID>`,
   see "Leases and numbers") are read first. Then the lease
   `draft-x<hash>`, so that two hosts do not both convert. Then a live
   `story-x<hash>` lease (a story dispatch has the item) refuses
   `story_work_in_flight`; a lease state that cannot be read refuses
   `story_lease_unknown`.
3. The item is read again (`project-queue.sh get-item`), and
   `owner_draft_start_check` decides. The same rules apply to a draft and
   to an item that already has issue `N`: an item that is not at `Ready`,
   or whose body fails `owner_draft_hold`, is refused (`not_ready`,
   `not_owner_flow`, `private_security_draft`, `draft_has_parent_epic`,
   `requires_env_<env>`, `item_unreadable`). An item with issue `N` that
   passes goes on as `N` with no conversion (step 6).
4. For a draft, the owner dependency rule of the preflight
   (`owner_draft_dependency_hold`: `owner_dependency_hold` over
   `resolve_dependency_states`). A file-conflict dependency is no hold. A
   `PVTI_...` draft dependency holds until its issue is closed or merged;
   one that cannot be resolved holds (`dependency_unknown`). The refusal is
   `DISPATCH_REFUSED:draft-<ITEM_ID>:<reason> <detail>`, before any
   conversion.
5. The item is read once more, and the conversion runs only when this read
   gives the same title, body and status as the read of step 3
   (`owner_draft_fingerprint`); else `draft_changed`. A window stays
   between this read and the convert mutation: the board has no
   compare-and-swap on a draft body, so an edit in that window is published
   as edited. Then
   `pipeline-helper.sh materialize-issue <ITEM_ID>`, the existing convert
   path: `convertProjectV2DraftIssueItemToIssue`, lock, labels `internal`
   and `story` (and the `cap:*` labels of a `<!-- cap: ... -->` marker), no
   epic link. These are the only labels: a draft filed with
   `create-fix-issue --defer` does not get the `bug` label here
   (`create-fix-issue` adds `bug` only to an issue it creates at once).
   Output: `MATERIALIZED_AT_START:<ITEM_ID>:#<N>`.
6. The draft lease is released, and the start goes on as
   `dispatch --epic <N> --item-id <ITEM_ID>` (section 8) with all its gates.
   The owner reads its specification from the project item, as for every
   epic run: after the conversion that is the issue body.

Output lines before the conversion: `DISPATCH_REFUSED:draft-<ITEM_ID>:<reason>`
(exit 3), `DISPATCH_DEFERRED:draft-<ITEM_ID>:resources (...)` (exit 0),
`DISPATCH_SKIPPED:draft-<ITEM_ID>:...` (exit 0), and
`DISPATCH_REFUSED:draft-<ITEM_ID>:materialize_failed` (exit 1) when the
conversion fails. After it, the lines of `dispatch --epic` for epic `<N>`.

**What becomes public, and when.** Nothing before step 5. At step 5, the
draft's title and whole body, as they are on the board at that moment (with
its markers), become a locked public issue `#N` in `cfg-is/cfgms`, with the
labels `internal` and `story` (and `cap:*`). After it,
the same as for any epic run: the slice branches and PRs, and the follow-ups
of the run as private drafts (section 6).

**A start that stops.** The conversion works in place: the item keeps its
ID and gets the issue number. Each start reads the item under the draft
lease (step 3) and converts only an item with no issue number, and
`project-queue.sh materialize` stops with an error when the convert returns
no issue. So no second issue is made:

- the start stops after step 5 and before the owner starts (a crash, a
  deferral of the `--epic` gates): the item is an issue at `Ready`. The next
  preflight lists it as a plain issue (`kind: "issue"`) and starts it with
  `dispatch --epic`; a new `dispatch --draft` of the item goes on as `N`
  (`DRAFT_ALREADY_MATERIALIZED:<ITEM_ID>:#<N>`).
- the conversion worked but the labels failed (`materialize-issue` names
  the issue): the issue has no `internal` label, so the preflight holds it
  `not_internal` and the run refuses `not_internal`. A person adds the
  labels.

## 9a. A private run (plain publish)

A private item is a project draft with no issue. Line 1 of its body is
`<!-- private-security-draft -->`. Its work goes to `develop` through
ordinary public pull requests, and no public text may show the item.

**Keys (`fsm/workkey.py`).** A private item has a public token `T`: eight
characters from `a-z2-7`. Its internal number is
`N = 900000000 + (base32 value of T) mod 99999999`, so `N` is never a real
issue number and fits every place that holds an epic number. The run is
`supervisor.py run epic <N> --private-token <T>`. The command line refuses
a token that does not give `N`, a number in that range with no token, and
the token in any other mode. `run.json` holds `private: true` and
`public_token`. `epic.py` checks the pair again at PREPARE and at each
start of its loop (a resumed run). A pair that does not agree refuses or
fails the run (`private_key_mismatch`) before anything goes to GitHub.

**The board is the registry of T.** The project has a text field
`WorkKey`. A person adds it once (`gh project field-create <project number>
--owner cfg-is --name WorkKey --data-type TEXT`); no script creates it.
`project-queue.sh get-work-key`, `set-work-key` and `list-work-keys` read
and write it; with no such field they exit 4 and write nothing. At PREPARE
a private run refuses when the item's `WorkKey` is not its token
(`private_work_key_mismatch`).

**The start: `po-act.sh dispatch --private <ITEM_ID>`.** Nothing it prints
holds the item's title or body. In this order:

1. The reviewer side must review keyed slice pull requests: the start
   refuses (`private_review_not_ready`) until `agent-dispatch.sh` has the
   line `# cfgms-capability: keyed-slice-review`. The change that teaches
   the reviewer adds it. The preflight reads the same line.
2. The host gates of an owner start (canon and memory, capacity, image, an
   unfinished run of the item).
3. The item (`private_start.py check`): a project draft with no issue, the
   marker, Ready, and no `## Protected Paths`. A fingerprint of status,
   title and body is kept for step 6.
4. The key. A `WorkKey` that is no token refuses (`work_key_invalid`). This
   host's earlier runs of the item (`run.json`) must have used the same
   token: a cleared field refuses (`work_key_cleared`), another token
   refuses (`work_key_changed`); a person puts the old value back. An empty
   field with no earlier run gets a new token: under the lease
   `wkey-x<hash>` (one host at a time), the field is read again, a token
   whose `N` no other item's key has is made (`private_start.py pick`),
   written, and the mutex is released.
5. `list-work-keys` again (`private_start.py verify`): the item must hold
   T (`work_key_changed` when another writer changed it), and no other item
   may have the same `N` (`work_key_collision`).
6. The lease `w-<T>`. Under it the field and the item are read again: a
   change refuses (`work_key_changed`, `item_changed`) and gives the lease
   back.
7. `supervisor.py run epic <N> --private-token <T> --item-id <ITEM_ID>`
   with the lease handed to the run.

Two starts at once: the mutex and then `w-<T>` let one through; the other
is skipped. A crash after the mutex: the mutex expires (15 minutes). A
crash after the field is written: the next start uses the written token. A
crash after `w-<T>`: the lease expires, or the unfinished-run gate sees the
run.

**Leases and numbers.** A lease is a ref in the public repository.
`pipeline-helper.sh lease-acquire` refuses a key with an item ID or with a
standalone 9-digit number of the private range (`ACQUIRE_REFUSED`, exit 3);
release, renew and status still take an old key. A `branch-<name>` key (a
branch run) is not checked for the number. Only `po-act.sh dispatch
--branch` makes it, and only for a branch it accepted: a branch that is on
the remote already (public), or a new name with no number of the private
range (`private_number_new_branch`); a failed remote read refuses
(`remote_branch_unreadable`), all before the lease. It refuses every branch
in the `feature/slice-` space (`keyed_slice_branch`), the slice branches of
a private run; `dispatch-fix` and `resolve-conflict` refuse a pull request
from such a branch the same way. So a branch run is never a private run.
The leases of a start by
item are `story-x<hash>` and `draft-x<hash>` (`workkey.py item-lease`: 16
base32 characters of the SHA-256 of the item ID).

Old names (`story-<ITEM_ID>`, `draft-<ITEM_ID>`) are still made by a host
whose tooling copy is older, and are held by runs that started before the
change. The rules:

- Every start (and `claim`) that takes a hashed key first reads the status
  of the old name. A read makes no ref. Held and not expired, by any host:
  the start skips (`lease_held (old-form ... lease)`). Unreadable: the
  start refuses (`lease_unreadable`, exit 3).
- `dispatch resume` of a run whose `lease_key` has the old form: while this
  host holds the old name, the run keeps it (renewed, and released at the
  end). When it is free or expired, the resume takes the hashed name and
  writes it to the run's `run.json` (`FSM_RESUME_NOTE:<run>:lease_key_hashed`;
  the file time stays, so the run is not seen as new). Held by another host
  or unreadable: refused.
- Renew and release of an old name go on working. Only a new acquire is
  refused.
- Readers of lease names: `fsm_run_view` (a crashed run is `hold` when
  either name is held elsewhere), `live_story_lease_item_ids` (both forms),
  `release-story` (releases both), `fsm/epic.py` `story_work_in_flight`
  (both). The other readers use `epic-<N>`, `pr-<N>`, `val-*` and `w-<T>`
  keys, which did not change: `lease-list`, `lease-gc` (expiry only),
  `audit_close.py`, `epic_audit.py`, the validator cleanup in
  `agent-dispatch.sh`, `fsm/prvalidate.py`, `runindex.find_unfinished`
  (by run key or item ID).
- Not closed in code: a host with an older tooling copy does not read the
  hashed name. The item status does not close this. `_claim_item` reads the
  status and then writes it (two calls, no lock), so an older start that
  reads Ready between them can still claim. And an older copy sees the new
  host's live story as stalled (it finds no lease under the old name) for
  the whole run, until the run's first pull request opens; its
  `dispatch --recover` can then start a second run on the item. The
  go-live rule closes it: update the tooling copy on every host before any
  host starts work with the new copy, and never run `dispatch --recover`
  from an old copy. The new copy reads both names in every start, also in
  `dispatch --recover` (`po_act_dispatch.test.sh` T15b). An older copy that
  has the private-draft guard never builds a private item (it holds it as
  `private_security_draft`); a copy older than that guard must not run
  beside this one.

What stays public: `w-<T>` and the hashed keys (a hashed key
shows the item only to someone who already knows the item ID), and the
host name of the holder in the lease commit. `po-act.sh`,
`pipeline-helper.sh` and `project-queue.sh` refuse an argument that is a
number of the private range (`PRIVATE_RANGE_REFUSED`), and the
supervisor's `GhCLI` refuses such a number as an issue or pull request
(`PublicTextRefused`): a bare argument (`#` optional), a field `key=<N>`
(`-F n=<N>`, `-f number=#<N>`), or `issues/`, `pulls/`, `pull/<N>` in an
API path, also with `?...` or `#...` after it.

**The preflight.** The title of a private draft, and of a draft whose body
was not read, is replaced in every list of the output. `private_items`
lists each private item by item ID, with its status and
`po-act.sh dispatch --private <ITEM_ID>` when it is Ready and the reviewer
side is there.

**PREPARE.** A private run refuses: an item with no marker
(`private_run_unmarked_item`), an item with an issue (`private_item_has_issue`),
a `## Protected Paths` section (`private_protected_paths`), and a lease
other than `w-<T>` (`private_lease_key`). A public run refuses a marked item
(`private_item_public_run`). A private run adds no `epic` label. It writes
`public-guard.json` (mode 0600) to the run directory: the item ID, `N`,
hashed word runs of the title and the body, and the terms of the body's
`## Do not publish` section. It holds no body text.

**What is public.** The slice branch is `feature/slice-<T>-<n>`. The run
ID on GitHub is `w-<T>-<stamp>` (pull request body, round comment, commit
trailer, branch-moved comment). The title and the commit subject have no
`(Issue #N)`. The body ends `Slice <n>.` and does not name the validator
container (its name holds `N`). No WIP branch is pushed (§8): the note is
`wip_push: skipped, reason: private`, and the workspace stays in the run
directory.

**The owner's words stay private.** The claim and the subject of a slice
round go to the reviewer only. The pull request title, the pull request
body, the round comment and the commit subject of a private run are a fixed
form that the host makes from the diff of the round (`epic.neutral_form`,
`publish.neutral_title`, `publish.neutral_summary`), with no sentence of the
owner's:

- title and commit subject: `<top directory>: update <directories>` (the
  first 3 directories that the diff changes, sorted, then `and <n> more`; a
  file at the top is `root`; `repo: update files` when no name can be shown).
  It is a valid subject (`submit.validate_subject`, at most 150 characters).
- body and round comment: `Packages changed: <directories>.`, then
  `Files changed: <n>.`, then the `## Validation (supervisor)` block with its
  `FSM run:` line, and the body ends `Slice <n>.`.

A directory name that the public-text check refuses, or that has characters
outside `A-Z a-z 0-9 / _ . -`, or that reads as an issue reference
(`gh-<n>`) or a commit ID (7 to 40 hex characters), is left out and counted in
`and <n> more`. A directory that exists in the base has its deny words let
through, as in the diff check: the name is public already. When the names
together still hit the check, the form falls back to `repo: update files` and
a body with no directory name. The round is refused as `public_text_refused`
only when the check refuses every directory name and cannot fall back, or
when the check cannot run: nothing is published then. The subject and the claim are
still checked at submit, and the whole fixed form is checked again at
publish like any other text.

A later round replaces the title and the body of the pull request with the
fixed form of its own diff (`Publisher.pr(..., replace=True)`; the diff is
measured from the base of the round), then adds the round comment. Each call
compares first: a title or body that is already the new text is not sent
again, and a round comment that is on the pull request is not posted again, so
a publish that is tried again after a crash between the push and the edits
finishes the rest once. A public run keeps its title and body from the round
that opened the pull request and only adds the round comment.

The reviewer reads the claim through the host (see the private review below),
never from a public text.

**The public-text check (`fsm/publicguard.py`).** It refuses. It never
rewrites. At submit it reads the subject, the claim and the added lines of
the snapshot diff; before publish it reads the title, the body, the round
comment, the commit message and the branch. It looks for the item ID, `N`
(a digit run of its own), the markers, the item's own terms, copies of 8
words of the body and copies of 4 words of the title, and the names of
the run's judge verdicts (`areas/<area>/epics/<N>/verdicts/<date>-<slug>.md`
in the memory folder). On prose only it also looks for a list of words
that name an attack or a weakness (`publicguard.DENY_*`; exceptions are
exact harmless forms such as `dependency injection`, `memory leak`, a string
literal that is exactly `"unauthorized"` or `401 Unauthorized`, and an
exception does not hide a second hit). An exception that the item's own
title or body uses is off for that run (its singular and plural
together) (PREPARE keeps only the exception
ids, `off_exceptions`). The verdict names are checked in prose only.
A deny word does not count in a name that is public already on the exact
base of the slice's diff: the path of a file that exists in the base, or a
prose part that stands verbatim in the base text of the same file (the old
path of a renamed file), such as an existing test name on an edited line.
This is for the deny words only (item terms, ids, verdict names and copies
always count); a deny phrase made across an old and a new part counts, and
a base read that fails counts the hit.
Prose is: titles, bodies, claims;
file paths split at `/ . _ -`; and in added lines the comments of every
form of the file type (`//`, `/* */` also over several lines, `#`, `--`,
`<!-- -->`, Python docstrings), string literals (also Go raw strings,
template literals and shell heredocs over several lines; a run that may
start inside one is prose up to its first closing sign; the submit check
reads the block state from the whole new file of the slice's tree, and a
file it cannot read is prose in every added line), test names, and
the whole line of Markdown, text, markup, JSON and CSV files and of a file
type with no rule. Each run of consecutive added lines is checked again as
one text, so a term or a copy that wraps over two lines is found. Other
code is not checked for those words.

A second net reads the same prose parts of the added lines for phrases that
tell what the code did before or what is still open: `until now`,
`previously`, `before this change`, `used to` (only after a subject word: `it`, `this`, `that`, `they`, `which`, `we`;
`is used to sign` and `the key used to sign` pass) and `not in this slice` (`publicguard.OLD_BEHAVIOUR_PHRASES`, hit kind
`old_behaviour`). The check cannot judge meaning, and these phrases tell a
reader about the weakness without one word of the item. A prose part that
stands verbatim in the base is left out, and so are dependency and lock files.
`rejected.md` says to tell only what the code does now. A phrase that is
split over two lines is not found. In lock files (`go.sum`,
`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `*.lock`) hash values
are taken out first; the rest is checked. In the lock files, `go.mod` and
`package.json` the deny check reads each line without its package names,
URLs and versions (an owner cannot reword a package name); comments,
descriptions and scripts stay checked, and the other checks read the full
line. So a package name, and the `name` of a `package.json`, is never
checked for deny words, also when it is new: this is by design. A file with a UTF-16 mark is
read as UTF-16, other text that is not UTF-8 as Latin-1, and a binary file
by its path and its printable runs of 12 or more characters that hold a
space. The diff is made with fixed options
(`publicguard.DIFF_OPTIONS`: binary files as text, no textconv, no external
diff, no renames, fixed prefixes), split on newlines only, and read hunk by
hunk from the line counts of each `@@` header. A diff that cannot be read in
full refuses with `diff_unreadable`: `rejected.md` names the file. A diff
that cannot be made, or check data that cannot be read, at submit or at
publish, is `guard_unavailable` (not the owner's words, so no free
wording round). After a person repairs the check data, the same tree may
be submitted again: a new round, not `no_change`. A hit at submit is a
refused snapshot; a hit at publish is `public_text_refused` (REJECTED). In
every run, public or private, the private-security-draft marker in the
title, body, round comment or commit message refuses at publish before the
branch is pushed (`public_text_refused`); `GhCLI` raises
`PublicTextRefused` (no `RuntimeError`, so it is never retried as a
network failure).
Wording is not a wrong fix: the next
submit after such a refusal uses no round, up to 5 times for each slice
(`guard:<round>` in `free_bases`); after that a refusal takes a round. After
such a refusal a submit of the same tree is a new round (new words), not
`no_change`. The term goes only to the owner's `rejected.md`. The
state record and the supervisor log hold the kind and a place with no file
path, not the term. A check that cannot run refuses. The guard file is read
at every check: when it is gone or unreadable at publish, the slice is
`guard_unavailable` (REJECTED) with its own message (not the owner's
words; a person repairs the run).

**Follow-ups.** A private run files a follow-up only through
`pipeline-helper.sh file-private-fix`, with the private marker on line 1.
When the verb is missing or fails, nothing is filed another way: the note
says `filed: false` and `kept: <path>`, and a person files it. When the
verb made the draft but could not set its status (`draft <id> exists
without a status`), the note keeps that id (`half_draft`) and a resume
does not file it again. `epic-result.json` lists every kept follow-up as
`followups_kept: [{path, half_made}]`, paths only, for orc. The verb
refuses when `CFGMS_AUTONOMOUS` is set: the supervisor runs on the host,
started by `po-act.sh` from the orc session, where it is not set (only
agent and validator containers set it).

**The review of a keyed slice (`agent-dispatch.sh review-pr`).** The
resolver (`resolve_pr_story_or_item`) reads the branch
`feature/slice-<T>-<n>` as `KEYED:<T>:<n>`: `<T>` is eight characters of
`a-z2-7`, `<n>` a number from 1 with no leading zero, and nothing before or
after. Any other name that holds `feature/slice-` (any letter case, anywhere)
is a near miss: one rule (`keyed_branch.py` for Python, `lib/keyed-branch.sh`
for shell, a test checks that they agree) refuses it everywhere, with the
code `keyed_slice_branch`: the resolver (`REFUSED:keyed_slice_branch`, a body
keyword does not rescue it), the comment check, `enqueue`, `rebase-pr.sh`, the
plain verbs, the lock-sweep and the preflight. A keyed slice is a slice in every rule
(no story, no board field, the owner repairs it; `dispatch-fix`,
`resolve-conflict` and `rebase-pr.sh` refuse it; `po-act.sh enqueue` needs
`--head`, drops a story argument and refuses a closing reference). `review-pr`
finds the item by its key: `project-queue.sh list-work-keys`, then
`private_review.py resolve <T>` (exactly one item holds the key), then
`project-queue.sh get-item` and `private_review.py check` (the private marker
on a body, no issue). It also needs the guard data of the item's run on this
host (`private_review.py guard-file <T> <ITEM_ID>`: the newest
`public-guard.json` of a run of this host whose `run.json` has this token and
item). Each failure refuses with a code and no other text, and never falls
back to the plain slice prompt: `work_keys_unreadable`, `work_key_unknown`,
`work_key_collision`, `private_item_unreadable`, `not_a_private_item`,
`private_guard_unavailable`, `private_claim_unavailable`. The output of the host names no item, key
or text of the item. A hold of the adversarial review stays on the host: a
keyed slice gets no hold comment.

The private review prompt names the item by ID only for the reviewer's own
`get-item` read. The container gets, for this review only: its outbox at
`/review-verdict` (read-write), and the guard data at
`/review-deny/public-guard.json` (read-only) with
`CFGMS_PUBLIC_GUARD_FILE` set to that path, and the judge verdict names at
`/review-deny/verdict-terms.json` (read-only) with
`CFGMS_PUBLIC_VERDICT_TERMS_FILE`. The host writes the second file at launch
(`private_review.py verdict-terms <T> <ITEM_ID>`, mode 0600, next to the guard
data) from the memory folder of the run, as the supervisor's `guard_now` does
with `publicguard.verdict_terms`; the container cannot read the memory folder.
One function (`private_review.load_comment_guard`) serves the host path (names
read from the `memory_dir` of `run.json`) and the container path (the terms
file); a terms file that is named and cannot be used refuses.
The owner's subject and claim of the slice come the same way: the host writes
`review-claim-s<n>.md` next to the guard data at launch
(`private_review.py claim-file <T> <ITEM_ID> <n> <HEAD>`, mode 0600: one block for
each round up to and including the round whose published head is the head of
the reviewed pull request, in round order; the run folders of the token and
item are read newest first and the one that published <HEAD> is used, and a
head that no run published refuses the review with `private_claim_head_unknown`;
a run of older tooling is read through the `commit` step of its state records, from the run's `slice-<n>-r<k>-subject.txt` and
`slice-<n>-r<k>-claim.md`, files that are regular and not links, at most
256 KiB), and the container gets it at `/review-deny/slice-claim.md`
(read-only) with `CFGMS_SLICE_CLAIM_FILE`. The claim is in no public text. A
slice with no claim file refuses the review with `private_claim_unavailable`. The reviewer writes, in this
order: `/review-verdict/private-findings.md` (every finding in full, and
where each public text tells what the item is about), then
`/review-verdict/verdict.json` (`pr`, `head`, `verdict`, `findings`: the
count of findings that can hurt; a PASS has 0), then one public comment
through `pipeline-helper.sh comment <PR> <file>`. After its three fixed lines
the comment has one line, the count of all findings ("N findings were given to
the owner." or "No findings."): no text of a finding, no file name, no list. The helper enforces this
(`public-text-check.py --shape review`, refusal `PUBLIC_TEXT_SHAPE_REFUSED`) on
the `comment` verb for a keyed pull request: the four lines of a verdict, or
the one WAIT line `The review waits for the checks to finish.`, and nothing
else, after spaces at line ends and blank lines at the ends are stripped (the
stripped text is what is posted). `edit-body`, `append-section` and `comment-inline`
are refused on a keyed pull request (`PUBLIC_TEXT_KEYED_REFUSED`; no caller needs
them there). A comment of the same helper in any other form (an audit comment, a
repair note) is refused on a keyed pull request on purpose. The round comment of
the supervisor and `po-act.sh rerun` post through their own fixed forms.
`pipeline-helper.sh comment`, `comment-inline`, `edit-body` and
`append-section` read the target: a pull request whose head branch is keyed
passes the text (a private 0600 copy, the same file that is sent; `gh` gets no
standard input) through
`lib/public-text-check.py`, which loads the guard data (the variable, else
the newest run of this host with the token) and runs
`publicguard.Guard.check_texts`, the check of the publish path. A hit
prints `PUBLIC_TEXT_REFUSED:<kinds>`, and a guard that cannot run (no data,
data that does not load, a target or a text that cannot be read, a target
that is no plain number) prints `PUBLIC_TEXT_GUARD_UNAVAILABLE`; both refuse
and post nothing. Other targets post as before. `po-act.sh log`, `block` and
`unblock` post free text with no per-run guard, so they refuse a number that
is a pull request in the keyed name space (`LOG_REFUSED`, `BLOCK_REFUSED`,
`UNBLOCK_REFUSED`: `<n>:keyed_slice_branch`, or `:target_unreadable` when
the target cannot be read: fail closed). Data files (`run.json`, the guard
data, the terms file, the text) are read as regular files with no link
followed and no wait: a FIFO is refused, never waited for. A reviewer that holds the
token can still post with a raw `gh` call: the prompt forbids it, and the
host cannot stop it.

`review_record.py collect` runs at every fast tick of the event watcher
(`pipeline-watch.sh` `probe_collect`: output discarded, 60 s at most, a failure
changes nothing), so the file is copied soon after the review container ends
and does not wait for the next review. It copies `private-findings.md` from the outbox to
`<base>/private/<run_id>.md` before it removes the outbox, for a run that was
started as keyed (`review_record.py start-keyed`, the pending record says
`"keyed": true`) and for no other run: no link followed, at most the wake note cap (16 KiB, `fsm/retry_rule.py` `NOTE_MAX_BYTES`; the prompt asks for 12 KiB), valid
UTF-8 with no NUL. The folder is made `0700`, no container mounts it, and a run
whose folder is a link, not a directory, not this user's, or open to group or
others stays pending (nothing is lost) while the other runs go on. A file that
fails a rule is dropped; the counted verdict stands, and a keyed run's counted
record says `"private_findings": "copied" | "dropped" | "none"`. The copy is never
replaced. Until the supervisor delivers it (not built), orc copies the file to
the owner's memory folder and wakes the owner with `po-act.sh wake`.

**The plain verbs refuse a keyed branch.** `lib/keyed-branch.sh`
`_keyed_slice_branch` is the one name test: a name that holds
`feature/slice-` (any case, anywhere) is in the keyed space. In
`agent-dispatch.sh`: `create-clone-branch` (`BRANCH_REFUSED`), `create-clone-pr`
(`FIX_REFUSED`, before the author gate), `live` (`LIVE_REFUSED`) and
`launch-interactive` (`LAUNCH_REFUSED`) refuse it with the code
`keyed_slice_branch` and exit 3, before any clone, token read or container.
`rebase-pr.sh` refuses the whole space (`REBASE_REFUSED:<pr>:keyed_slice_branch`).
`review-pr` gives an exact keyed name the private review and refuses any other
name in the space (`REVIEW_REFUSED:<pr>:keyed_slice_branch`). In `po-act.sh`:
`enqueue` refuses a name in the space that is not exact, and `rerun` passes a
comment through `lib/public-text-check.py` (a near-miss name has no guard data
and so refuses). `validate-pr` is unchanged: it reads no branch name, and its
commit status text is fixed (the log stays on the host).

**Not built.** The supervisor's delivery of the findings file to the owner,
and the enqueue backstop (a counted PASS record with no findings for the
head); the audit of a private item on the item itself; the prompts of the
owner, the reviewer, orc and the judge in cfgms; and `/orc` reading
`private_items`.

`lock-sweep` locks and labels `internal` an exact keyed slice pull request of
an internal author (no `cap:*` carry), and holds a near miss with
`LOCK_SKIPPED_PR:#<n> (keyed_slice_branch)`. The preflight gives an exact
keyed slice `is_slice`, `work_key` (`<T>`, which the branch name shows) and no
epic or story number (the recommendation text names the slice and the key,
never an epic), and gives a near miss a `skip` with `keyed_slice_branch`.

## 10. What is built, what is not

Built and merged, with tests in `scripts/tests/test-fsm-*.py` (fake container
runtime, fake GitHub): the slice state machine; the owner container, its
turns, the event queue and the idle rule; `slice-submit` and the epic prompt;
the epic driver (snapshot, filters, private-text rule, validation, sync,
publish, later rounds, moved branches, restart); the LANDING watcher and the
result files; the launch path, the `## Protected Paths` and `## Files In
Scope` input, follow-ups as
deferred fix issues, run index support; Podman as the runtime.

Not built: the owner's read-only GitHub token; a WIP draft pull request
(the work in progress is pushed to `feature/epic-<N>-wip`, §8, with no pull
request); ledger records; slice events in `pipeline-watch` (a slice
PR gives the general `checks_green` event); a slice section in the `cfgms`
prompts; a cost limit per epic.

In `cfgms`, not checked from this repository **[not verified]**: the
submodule bump, `owner.md` and `judge.md` in `.claude/agents/`, the epic
template with `## Protected Paths`.

Done: one watched test epic (6380, one slice, merged). It did not use the
judge, a second round or a second slice.

## 11. Decisions by the founder (2026-11-15)

1. **A slice that builds on an unmerged slice** is validated at once and
   published after its parent has merged **[F]**. One PR per slice, each
   against `develop`, each reviewed once on its real diff. Rejected: a
   stacked PR published at once (it must be rebased and reviewed again after
   the parent merges, and the merge queue and author-trust gates would have
   to learn stacked PRs).
2. **Canon and memory are mounted at `/canon` and `/memory`** **[F]**, not
   inside `/workspace`.
3. **Submit** means "take my workspace as it is now" **[F]**.
4. **Read all, write nothing** **[F]** (section 1).

## 12. Must test

Tested:

- `claude -p --session-id` / `--resume` through `exec`, across a container
  restart. **Tested 2026-11-18**, rootless podman 4.9.3, Claude Code
  2.1.311: turn 1 with `--session-id`, turns 2 and 3 with `--resume` through
  `exec` kept one conversation. A new container resumed it after the first
  was removed; the session folder was a host folder mounted at
  `/home/agent/.claude`. In the same test, `CLAUDE_CODE_SUBAGENT_MODEL=sonnet`
  ran the helper on Sonnet while the main session ran on Opus (read from the
  two transcripts).
- The owner container scripts, and one real two-turn owner session with a
  real `slice-submit` round trip. **Tested 2026-11-18**, rootless podman
  4.9.3.

Not tested:

1. A whole epic run with a real container runtime, a real model and the real
   GitHub together.
2. Memory and CPU of one owner container with helpers and a build running.
3. Whether a 180-minute turn limit and a round budget of 3 fit an owner.
4. The copy at submit while the Go build cache and helpers are idle: how
   long it takes on the real repo.
5. One owner session across compactions (item 7 of the main design).
