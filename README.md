# cfgms-tooling

Development tooling for [cfgms](https://github.com/cfg-is/cfgms). It is not
part of the cfgms product.

- `scripts/`: the autonomous pipeline (owner runs, `/orc` helpers, watcher, board helpers)
- `devcontainer/`: the isolated agent image and its entrypoints
- `security-review/`: the multi-lane security-review harness
- `metrics/`, `bench/`: usage reporting and agent model benchmarks
- `testcell/`: the test-cell deploy agent, signal queries and alert sink

## How cfgms uses it

cfgms mounts this repository as a git submodule at `.claude/tooling`, pinned
to one commit. Every path in this repository is written as cfgms sees it
(`.claude/tooling/scripts/po-act.sh`), and the scripts operate on the cfgms
checkout that contains them.

The cfgms-specific prompts and config stay in cfgms: agent definitions,
slash commands, skill instructions, `.claude/settings.json`,
`.claude/pipeline.yaml` and `.claude/model-routing.yaml`.

Clone cfgms with the tooling:

```bash
git clone --recurse-submodules https://github.com/cfg-is/cfgms.git
# or, in an existing clone:
git submodule update --init
```

## Base branch

The cfgms branch the pipeline merges into is one value, `CFGMS_BASE_BRANCH`
(default `main`; `develop` is retired, frozen and read-only, and is used only
when set explicitly). Every script that clones, fetches, rebases onto, checks
the base of, or queries the merge queue of that branch reads it from:

- `scripts/lib/base-branch.sh` for the shell scripts (`agent-dispatch.sh`,
  `po-act.sh`, `pipeline-watch.sh`, `rebase-pr.sh`, `reeve-launch.sh`,
  `pr-review-helper.sh`, `cleanup-stale-branch/cleanup-stale-branch.sh`);
- `scripts/fsm/basebranch.py` for the Python ones (the FSM,
  `po-cycle-preflight.py`, `adr_publish.py`, `testcell/config.py`). The two
  files accept the same values.

The value must be a plain branch name (letters, digits, `.`, `_`, `-` in
components joined by `/`, at most 100 characters, no `..`, not ending in
`.lock` or `.`, not `HEAD`). Anything else stops the script before it acts
(exit 2, or `InvalidBaseBranch` in Python). GraphQL queries take the branch as
a variable; it is never written into the query text. `agent-dispatch.sh`
passes the checked value into the live, interactive and review-pr containers
as `CFGMS_BASE_BRANCH`, and the review-pr prompt names it as the base.
`po-act.sh enqueue`, `rebase-pr.sh` and `create-clone-pr` refuse a PR whose
base is not this branch, and a protected head (`develop`, `main`, the base,
`release/*`) whatever the base.

The FSM:

- A new run takes `CFGMS_FSM_BASE_BRANCH` if it is set (the older FSM-only
  override), else `CFGMS_BASE_BRANCH`, else `main`, and writes it into its
  `run.json`. A resumed run keeps the base it started with.
- The workspace and validator clones name the fetched base
  `refs/remotes/origin/<base>`. The run's base also goes into the agent,
  owner and validator containers as `CFGMS_BASE_BRANCH`. `slice-submit` reads
  `origin/$CFGMS_BASE_BRANCH`, and the validator entrypoint keeps the value
  (checked) in the scrubbed environment that `make` sees. The entrypoint and
  `slice-submit` are baked into the agent image, so an image built before
  `main` became the default falls back to `develop` when `CFGMS_BASE_BRANCH`
  is unset: rebuild the image.
- `slice-check` (`devcontainer/fsm/slice-check`, baked into the agent image next
  to `slice-submit`) runs the cheap validator checks in the owner container and
  writes a stamp for the tree id of `/workspace` (tracked and untracked files,
  not ignored ones) under `$CFGMS_SLICE_CHECK_DIR` (default `/tmp/slice-check`).
  `slice-submit` computes the same id and sends nothing (exit 2) without a
  stamp; `--unchecked "<why>"` is the way out and goes into `request.json`.
  Rebuild the image to get both commands.

Tooling CI checks out cfgms at the repository variable `CFGMS_BASE_BRANCH`
(default `main`) and runs the suite with it.

The cfgms `Makefile` (the complexity and duplication gates, `test-frontend`)
and `scripts/complexity/gittree.go` read `CFGMS_BASE_BRANCH`, but on the cfgms
side they still default to `develop` (`CFGMS_BASE_BRANCH ?= develop`,
`defaultBaseBranch = "develop"`); a cfgms change to make `main` their default
is being filed. Until it lands, a host or interactive run of those targets
must have `CFGMS_BASE_BRANCH=main` set. The validator container passes the
run's `CFGMS_BASE_BRANCH` to `make`, so the validator clone (which holds only
`origin/<base>`) gates against the run's base.

## Changing the tooling

1. Open a PR here. CI runs the suite against the cfgms base branch.
2. After it merges, open a cfgms PR that moves the submodule pointer:
   `git -C .claude/tooling pull origin main && git add .claude/tooling`.
   Two independent agent reviews of its head must PASS; then the pipeline
   merges it (class claude_dir, below).
3. After that merges, the host still runs the old tools until a person runs
   `git submodule update --init` in the cfgms checkout. The preflight reports
   this as `tooling_pointer_behind`.

The step 2 PR has no story: no story argument, no story or item branch, and
no issue that GitHub would close (`closingIssuesReferences`, any keyword form;
a PR with one is that issue's story PR). Every agent container holds the
host's GitHub token, so an internal author does not prove that a person wrote
the change. The rule: a no-story PR merges with no person only when a mistake
in it cannot change what agents run or what the founder decided. One function,
`scripts/no_story_class.py`, gives its class; `agent-dispatch.sh review-pr`,
`po-act.sh enqueue` and the preflight all use it.

- **auto**: only `docs/` outside the three approval folders below. The agent
  review is the only check: a PASS enqueues. What this guarantees: such a PR
  cannot change a hook, a setting, an agent definition, a command, the tools,
  an ADR, product intent or a development procedure. It does not guarantee that no agent reads the file: other docs
  (for example `docs/architecture/`) can still be reference material.
- **claude_dir**: the `.claude/tooling` pointer and body-only changes to
  `.md` files under `.claude/` (agent definitions, commands, skill
  instructions), with or without auto paths. Both conditions must hold: (a)
  every changed path under `.claude/` other than the `.claude/tooling`
  gitlink is a `.md` file that is under no `hooks/` folder at any depth; (b)
  the frontmatter block of each such file is the same, byte for byte, at the
  PR's base commit and its head. The frontmatter (`tools`, `hooks`,
  `permissionMode` and the other keys that bound what an agent may run) is
  compared, not parsed, so any frontmatter edit, a description edit too, is
  approval. The block runs from line 1, exactly `---`, to the next line that
  is exactly `---`. A file that starts with a BOM or a blank line, or has a
  `---` line in its first 50 lines without starting with one, is approval. An
  added file, or one renamed in from outside `.claude/`, has an empty base:
  any frontmatter in it is approval. A deleted file with frontmatter is
  approval. The check reads each file in full from GitHub at the base and the
  head; a read that fails is approval (fail closed). It merges with no person after **two independent clean agent
  reviews of the same head**, counted from host records that no container can
  write (see "Two clean reviews" below). A FAIL of that head blocks it until a
  new commit.
- **approval**: anything else under `.claude/`: scripts, JSON, YAML and other
  files that are not `.md` (for example `.claude/pipeline.yaml` or
  `.claude/skills/a/hooks/b.sh`), any file under a `hooks/` folder at any
  depth, the permission settings (a path segment `settings.json` or
  `settings.local.json`, at any depth), and a `.md` file whose frontmatter
  block changed, is unclear or cannot be read (above). Also ADRs
  (`docs/architecture/decisions/`), product intent (`docs/product/`) and
  development procedures (`docs/development/`). The settings, hooks, scripts
  and frontmatter limits decide what agents may run, so an agent that changes
  them changes its own rules; agent definitions and CLAUDE.md tell agents to
  follow the files in `docs/development/`; ADRs and product intent are the
  founder's decisions. All are compared without case and with trailing dots
  and spaces cut from each path segment, so a look-alike such as
  `docs/Architecture/decisions/`, `.claude/Settings.json` or `.claude/Hooks/`
  is approval too. The agent still reviews it, but its PASS is advice: a
  person lets it merge.
- **dependency**: every path (and every old name of a rename) is a
  `go.mod`, `go.sum`, `package.json` or `package-lock.json` file outside
  `docs/` and `.claude/`. It merges only from the Dependabot app (see
  "Dependabot pull requests" below); from any other author the same paths
  are product code, so an agent cannot open its own no-story `go.mod` PR and
  merge it this way. The host records each review run as for claude_dir; ONE
  clean agent review of the head lets `po-act.sh enqueue --head <sha>`
  enqueue it (`dependency_needs_one_clean_review (have <N> at <sha7>, <M>
  FAILED)`, `dependency_review_records_unknown`). That reviewer is isolated
  from everything but the model:
  - no GitHub token and no lease key. Claude runs only with the long-lived
    token: when it is absent or does not decrypt, review-pr refuses
    (`review_token_unavailable`) rather than mount the credentials file. A
    detached host process waits for the container (`docker wait`) and
    releases the `pr-<N>` lease only when the wait returns 0 or the runtime
    shows the container exited or gone ("no such", any case); on another
    wait error the lease stays and TTL reclaim is the backstop. That process
    is handed the runtime binary (podman), since it does not
    inherit the dispatch script's `docker()` shim;
  - no checkout: `/workspace` holds only the prompt (no `.git`, so no commit
    messages) and is mounted read-only, and there are no Go cache volumes;
  - its input is `/review-input/` (read-only, fetched by the host): `pr.diff`
    (merge base to head) and the base and head copy of each changed manifest;
  - egress reaches only `api.anthropic.com`: `CFGMS_REVIEW_EGRESS=model-only`
    makes `review-entrypoint.sh` start the firewall with
    `devcontainer/dnsmasq-allowlist-model-only.conf` as its base and
    `devcontainer/dnsmasq-allowlist-model-only.d/` as its fragment folder, so
    only `api.anthropic.com` resolves (no GitHub, Go proxy, registry,
    `sentry.io` or `claude.ai`). Still as root, it checks that `github.com`
    does not resolve, then replaces the blanket tcp/443 ACCEPT with one
    ACCEPT per address `api.anthropic.com` resolves to at start, so 443 to a
    literal IP is blocked. If those addresses change during a run, the review
    fails and counts as no verdict. DNS to 9.9.9.9 is allowed only for
    dnsmasq's own uid (read with ps at start; `nobody` in the image), so no
    other process can tunnel data out through DNS, and IPv6 output must be
    dropped by ip6tables or IPv6 disabled, else the container refuses to
    start. Claude's nonessential traffic, error
    reporting and telemetry are off; measured with Claude Code 2.1.334 in
    token mode through a logging proxy, it then contacts only
    `api.anthropic.com`. All of this is in the mounted `review-entrypoint.sh`
    and uses iptables, dig and dnsmasq, which the image already has. The
    build-inputs staleness gate rebuilds the image on the next launch
    because `devcontainer/` changed, but nothing here depends on that
    rebuild;
  - claude gets only the Read, Grep, Glob and Write tools (`--tools`), with
    Bash, WebFetch, WebSearch, NotebookEdit and sub agents also denied and no
    MCP server (`--strict-mcp-config`). It runs with `--restricted
    --permission-mode acceptEdits --permission-prompts none`, never
    `--dangerously-skip-permissions`: the file tools reach only `/workspace`
    (the prompt alone), `/review-input` and `/review-verdict`, user and
    project settings files are ignored, and anything that would need a
    prompt is denied. So it cannot plant a `.pth` file, a `~/.claude` hook or
    a skill for a later step: a real run in the image wrote the verdict and
    was refused writes to `~/.local`, `~/.claude` and `/tmp`. The token
    never sits in a lasting process environment: the root part takes it
    out of the environment before dnsmasq starts and hands it over as a
    0400 file in a 0700 folder of `agent`'s; the agent part reads it into
    an unexported shell variable, deletes the file, and only the claude
    process gets it. A real run found no process whose
    `/proc/<pid>/environ` held it after claude exited. Every python after
    the session runs with `-I`;
  - the prompt forbids reading the PR title, body, commits and comments
    (upstream text), running a package manager or a build, and any network
    fetch. It judges only the diff: downgrades, added or removed packages,
    major jumps, a manifest and lock file that disagree.
  Required checks and the merge queue apply as for every PR.
- **product code**: anything else (code, `scripts/`, workflows, `Makefile`,
  `go.mod` next to any other path, top-level files). Refused
  (`REVIEW_REFUSED:<PR>:no_story_product_code`); it needs an issue.

Before a container starts, review-pr refuses a no-story PR that is a draft,
that is external and not released, whose file list cannot be read in full
(`no_story_files_unknown`: GitHub lists at most 3000 files, and the list must
match the PR's `changed_files`), or that adds a symlink or a gitlink other
than `.claude/tooling` (`no_story_bad_mode`). For a rename both the old and
the new name count, so moving a file out of a stricter class keeps that
class. A moved tooling pointer is checked in code, by review-pr and again by
`po-act.sh enqueue`: the old and new commits come from GitHub's contents API
at the base and the head, the tooling repository from `.gitmodules` on the
base; the new commit must be on `main` (`tooling_pointer_not_on_main`) and
come after the old one (`tooling_pointer_not_forward`). The reviewer then gets
the no-story prompt (class dependency has its own; see "Dependabot pull
requests"): the PR title and body are the specification, the
repository rules apply, and the required checks must be green. Its verdict
names the commit it judged (`Reviewed head: <sha>`); an enqueue names that
commit too (`po-act.sh enqueue <PR> --head <sha>`, else
`no_story_pr_needs_reviewed_head`). Enqueue checks the class again at that
head and refuses an approval-class PR without a valid release
(`ENQUEUE_REFUSED:<PR>:no_story_needs_human_release (<path>)`).

### Dependabot pull requests

The author gate (`agent-dispatch.sh _check_author_permission`, used by
`check-pr-author`, review-pr, the fix launch and the branch gate) trusts
push/maintain/admin collaborators, a PR released with `human-reviewed:ok`,
and a Dependabot PR that passes the deterministic gate,
`scripts/dependabot_gate.py`. It is one definition: `_dependabot_pr_trusted`
runs it, and `po-cycle-preflight.py` imports it. Every check must hold, and
any lookup, parse or tool error refuses:

1. **Author:** REST login `dependabot[bot]`, user id 49699333, type `Bot`
   (gh shows it as `app/dependabot`).
2. **Repository:** the head is a `dependabot/` branch of cfg-is/cfgms (not a
   fork), and the base repository is cfg-is/cfgms.
3. **Pushes:** the branch's push history
   (`GET repos/cfg-is/cfgms/activity?ref=refs/heads/<branch>`, every page)
   is not empty and starts at the `branch_creation` (else it may be cut
   short). It is one chain: each event's `before` is the next older event's
   `after` (a creation's `before` is all zeros), and timestamps never go up
   down the list. Every `push`, `force_push` and `branch_creation` has actor
   `dependabot[bot]` with id 49699333. A `branch_deletion` may only be
   followed by a new `branch_creation`; any other activity type refuses. The
   newest event is a push whose `after` is the head. Commit author and
   committer ids come from emails and can be forged, and anyone with the
   token could push an old genuine Dependabot commit back onto the branch;
   who pushed cannot be forged. A push ruleset on `refs/heads/dependabot/**`
   that lets only Dependabot push would be a stronger second layer. That is
   a repository setting for the founder, not set here.
4. **Commits:** every commit in `pulls/<n>/commits` has author id 49699333,
   committer id 19864447 (web-flow) and a verified signature. The list must
   be whole: its length equals the PR's `commits`, at most 250.
5. **Files:** every changed file is `modified`; an added, removed, renamed or
   copied file refuses. Each has basename `go.mod`, `go.sum`, `package.json`
   or `package-lock.json`. The list must be whole (equal to
   `changed_files`, at most 3000). At the head each file is a regular file
   by its git tree mode (100644/100755), not a symlink or gitlink.
6. **Content, merge base against head:**
   - `package.json`: only the version strings of packages that already exist
     in `dependencies`, `devDependencies`, `optionalDependencies` or
     `peerDependencies` may change. The new value is `^x.y.z`, `~x.y.z` or
     `x.y.z` (optional `-prerelease`); a dist-tag such as `latest` or any
     other range form refuses, and so does a version below the old one's
     lowest. Duplicate keys refuse.
   - `package-lock.json`: every package entry other than the root has
     `resolved` equal to
     `https://registry.npmjs.org/<name>/-/<basename>-<version>.tgz` (name
     from the entry's `name`, else the path after the last `node_modules/`;
     the basename of `@scope/pkg` is `pkg`) and an `integrity` starting
     `sha512-`; no `link` entry.
   - `go.mod`: in `go mod edit -json` only Require, Go and Toolchain may
     differ. Require keeps the same module paths (a new one refuses, also as
     `// indirect`), no version goes down (semver order, pseudo-versions
     included), and the only comment allowed is `// indirect`. Because go 1.23
     to 1.25 leave `godebug` out of that JSON (1.26 and later emit it), the text of every directive other than
     require, go and toolchain must also be equal.
   - `go.sum`: no content check.
   - The go binary is `CFGMS_GO`, else `/usr/local/go/bin/go`, else `go` on
     PATH, and its `go env GOVERSION` must be go1.24 or later (an older go
     cannot parse `tool` or `godebug` lines); otherwise the gate refuses.
7. **Head:** the head equals the caller's head when one is given, and it does
   not move while the gate reads.

A Dependabot PR is always a no-story PR of class dependency. Its body and
closing references are upstream text, so review-pr reads no story or item
from them. `po-act.sh enqueue` refuses a story argument
(`dependabot_pr_takes_no_story`) and a Dependabot PR of any other class
(`dependabot_pr_not_dependency_class`). The preflight gives it no story
number.

Comment authors are checked without a PR number, so a Dependabot comment is
never a trusted review comment. The preflight runs the gate for each PR whose
GraphQL fields look like a Dependabot PR (author, branch, MODIFIED manifests)
before it builds the summaries. The FSM supervisor's own author check is
unchanged: it refuses a Dependabot PR for a fix or a conflict run
(`untrusted_author`).

### Two clean reviews (class claude_dir)

Agents and people share one GitHub account, so a PASS comment proves nothing:
any container could post it. The count comes from host records instead
(`scripts/review_record.py`), under `CFGMS_REVIEW_RECORD_DIR`, default
`${XDG_STATE_HOME:-~/.local/state}/cfgms/review-verdicts` (folders mode 700,
files mode 600):

1. `agent-dispatch.sh review-pr` starts a review run: the host writes
   `pending/<run_id>.json` (PR, head, the body hash of the PR body, start
   time) and makes `outbox/<run_id>/`. Only that folder is mounted,
   read-write, into that one container, at `/review-verdict`. `runs/` and
   `pending/` are never mounted. (review-pr records every review run of a
   slice and of a no-story PR of any class the same way, with the container
   label; only claude_dir and dependency get the `/review-verdict` mount. A
   run without it is closed as NONE: its record only says which body the
   run saw.)
2. The reviewer writes `/review-verdict/verdict.json`
   (`{"pr", "head", "verdict": "PASS"|"FAIL", "findings"}`) and posts its
   comment. It never enqueues.
3. After the container is gone (podman shows no live container with label
   `review_run=<run_id>`; with no container at all, after 5 minutes), the host
   writes the counted record `runs/<run_id>.json`. A verdict counts only when
   the review container exited with code 0: then PASS for verdict PASS with 0
   findings naming the PR and head of the host's pending record, and FAIL for
   a FAIL or a PASS with findings. NONE for anything else, including a
   non-zero exit code and a container that was removed before the host read
   its exit code. `review_record.py count` does this collect step first. One
   collect runs at a time (a lock on `<base>/.collect.lock`), and a counted
   record is never replaced: a later NONE cannot overwrite a FAIL or a PASS.
4. `po-act.sh enqueue <PR> --head <sha>` counts distinct runs at that head
   that were started with the current PR body: any FAIL refuses, and fewer
   than two PASS refuses, with
   `ENQUEUE_REFUSED:<PR>:claude_dir_needs_two_clean_reviews (have <N> at <sha7>)`.
   A folder or record that cannot be trusted (a link, another owner, group or
   other write, a record with group or other bits) refuses with
   `claude_dir_review_records_unknown`; a body that cannot be read with
   `pr_body_unknown`. Records of an older head, of an older body, or with no
   body hash do not count.

review-pr starts a second run after one clean run of the head, and refuses a
third (`head_already_reviewed`) once two are clean, or
(`head_and_body_already_reviewed`) once one FAILED with the current body. The
preflight recommends the next review or the enqueue from the same records.

The body hash is the lowercase hex sha256 of the PR body in UTF-8, with NUL
characters and trailing newlines removed and a lone surrogate read as U+FFFD.
It has one implementation, `review_record.py body_sha256`; bash callers pipe
the body into `review_record.py hash`. A
FAIL that is only about the PR body is repaired by a body edit, without a new
commit: for class claude_dir and dependency the runs of the older body no
longer count, and for a slice or a no-story PR of another class review-pr and
the preflight ask `review_record.py body-changed <pr> <head> <body_sha256>`.
When the newest trusted review comment FAILED the head and the host's newest
review run of that head saw another body (`yes`), the head is reviewed again;
when it saw the same body (`no`), review-pr refuses
`head_and_body_already_reviewed`; with no record of the head, a record from
before body hashes, or a folder that cannot be trusted (`unknown`) it refuses
`head_already_reviewed`. For a slice or a no-story PR of another class, a PASS
is never reviewed again for a body edit.

Limit: host sessions share the user account, so the record folder guards
against containers and mistakes, not against a host session (until cut-over
part 3).

How an approval-class PR merges, in one of two ways:

1. A maintainer with **another** GitHub account (push+) applies the
   `human-reviewed:ok` label and approves that exact head commit. Then
   `./.claude/tooling/scripts/po-act.sh enqueue <PR> --head <sha>` enqueues
   it, or the next cycle does: the preflight recommends that enqueue once the
   head is released and its checks are green, also with an agent FAIL present.
   A release by the account of the pipeline's token does not count, because
   every agent holds that token and could label and approve with it; when that
   account cannot be read, no release counts. A new push voids the release.
2. The repository owner reads it and merges it in GitHub (or types
   `gh pr merge` themselves). This works for a PR whose agent review PASSed
   that head, or that has no review yet.

Today the founder and every agent use the same GitHub account, and GitHub
does not let an author approve their own PR, so way 2 is the working path
for now. This gate is a pipeline rule, not a GitHub rule: `develop` requires
no approval, so it holds only for callers that go through `po-act.sh` and the
preflight. It becomes a GitHub rule only once agents have their own GitHub
identity and `develop` requires an approval. (An external PR's release still
accepts the token's account: the founder releases external PRs with it.)

A no-story PR in the merge queue or armed for auto-merge, of any class:

- released for its current head (by an account that counts): left alone;
- no review verdict at all (a person enqueued it before any review): left
  alone;
- a PASS of its current head: left alone, except a product-code PR, which is
  taken out;
- anything else (a FAIL, or a PASS of another commit): taken out
  (`po-act.sh dequeue <PR>`), whatever its class. So a push after the
  pipeline armed a PR, which may also change its class, never rides on the
  old review.

So while one account exists, the owner cannot override an agent FAIL by
merging in GitHub: the queue entry is taken out while the FAIL stands. The
owner pushes a fix (the new head is reviewed again) or a second account
releases the head. There is no fix cycle. Tested with stand-ins only; not run yet with a real reviewer.

## Strict filing helpers

A Claude Code permission rule matches a command line by prefix, so a rule
for `gh issue create --repo <repo>` also admits a later `--repo`, and a rule
for `pipeline-helper.sh create-fix-issue` also admits `--defer` and
`--skip-validation`. These two `scripts/pipeline-helper.sh` subcommands accept
no argument that widens what they do, so they are safe to allow by prefix:

- `create-tooling-issue <title> <body_file>`: exactly two arguments, no flags;
  creates an issue in `cfg-is/cfgms-tooling` (a constant) and locks it.
  Output: `CREATED_TOOLING_ISSUE:<number>:<url>`.
- `file-fix <title> <body_file> [--cap <tag>]... [--pin]`: `create-fix-issue`
  with body validation always on; only `--cap` (one tag from the cap
  vocabulary each) and `--pin` are accepted. `--pin` files a dependency pin
  bump: the title must start with `deps:`, and the issue gets the
  `dependencies` label. Output: as `create-fix-issue`
  (`CREATED_ISSUE:<item>:#<number>`).

- `file-private-fix <title> <body_file> [--cap <tag>]...` files a private
  security fix as a project draft, never as an issue. It runs the `file-fix`
  checks (not `--pin`), and the first line of the body must be exactly
  `<!-- private-security-draft -->`. The body must not have an
  `<!-- owner-flow -->` or `<!-- owner-followup -->` marker, or a
  `## Protected Paths` section. The draft stays at status Draft, and the
  preflight holds it (`private_security_draft`). Output:
  `CREATED_DRAFT:<item id>`. No message holds the title or the body.

These paths refuse a body or text that has the `<!-- private-security-draft -->`
marker, before they create or write anything:

- `pipeline-helper.sh`: `create-story` and `create-fix-issue` (a marked body
  only with `--defer`), `file-fix`, `file-fix-protected`, `create-epic`,
  `create-community-issue`, `create-tooling-issue`, `file-adr`,
  `materialize-issue`, `edit-body`, `append-section`, `comment` and
  `comment-inline`. The verbs that read a body file check one private copy
  and send that copy.
- `po-act.sh`: `log`, `rerun <pr> <comment>`, `block` (before the status
  changes) and `unblock`.
- `fsm/adapters.py`: every `gh` call of the supervisor (PR title, PR body,
  comments).
- `project-queue.sh materialize`, the one place a draft becomes an issue: it
  reads the draft body first, and refuses a marked body, a body it cannot
  read, and an item that is not a draft.

Not guarded, because no private text reaches them: the fixed quarantine
comment in `agent-dispatch.sh` and the ADR publish PR in `adr_publish.py`
(its text comes from a public issue). A path that is not listed has no check.
The marker is found in any case and with any spacing. If the text cannot be
checked, the path refuses. There is no bypass flag and no environment
variable. The founder's release files a new body without the marker and
deletes the old draft. To name the marker in public text, write
`private-security-draft` without the comment signs.

`file-fix` refuses a body that has a `## Protected Paths` section. That
section lets an owner run change protected paths (`epic.protected_allowlist`,
`scripts/fsm/EPIC-DESIGN.md`), but only after an independent judge (or a
person, as a manual override) approved it on the host:

- `file-fix-protected <title> <body_file> [--cap <tag>]...` files a body
  that has the section, and only such a body. It runs every `file-fix`
  check (not `--pin`). The section must name exact repository-relative file
  paths, one list item each, in backticks (a ` — reason` after the path is
  allowed): no glob, no directory, no `.`/`..`, and only paths the section
  parser reads, because the owner run unlocks exact paths only. It prints
  `PROTECTED_PATHS:#<number>:<path>` for each path after the issue line,
  then `PROTECTED_APPROVAL:#<number>:pending: run pipeline-helper.sh
  protected-judge <number>`. It writes no approval record. A rule
  `pipeline-helper.sh file-fix *` does not match it (the rule needs a space
  after `file-fix`).
- `protected-judge <issue_num>` judges the live section and, on approve,
  writes this host's approval record. The founder is not an approval step;
  they read the verdict log afterwards and may revert a verdict.
  - It refuses when `CFGMS_AUTONOMOUS` is set and inside a container (a
    record written there never reaches the host). It reads the live body
    with `gh` into a private copy and checks it with the `approve-protected`
    rules (no control character, exact ASCII paths); a failure prints
    `PROTECTED_JUDGED:#<n>:rejected:<reason>` and starts nothing. A path on
    the deny list (`NEVER_APPROVE` in `scripts/lib/protected-judge.py`) is
    rejected the same way. Canon 2026-12-20: the judge may approve any
    protected path except the gate files, `.claude/settings*.json`, the
    Dependabot configuration (`.github/dependabot.yml`) and the CodeQL
    configuration (`.github/codeql/codeql-config.yml`); those two are
    founder-only and built in an interactive session. The CodeQL extension
    pack (`.github/codeql/extensions/**`, where false-positive fixes go)
    stays judgeable. The
    list holds every file that decides, writes or checks a protected-path
    approval (the judge prompt, the agent entrypoint and
    `devcontainer/Dockerfile`, `protected-judge.py`,
    `protected-approval.py`, `strict-protected-paths.py`,
    `fsm/protected_approval.py`, `fsm/agent_session.py`, `fsm/epic.py`,
    `fsm/outputs.py`, `fsm/snapshot.py`, `fsm/workflow_pins.py`,
    `fsm/adapters.py`, `fsm/gitops.py` (the blobs and the diff the pin
    check reads), `fsm/supervisor.py` (runs the story-run snapshot),
    `po-cycle-preflight.py` and `pipeline-helper.sh`), each also under
    `.claude/tooling/`, plus `.claude/settings.json` and
    `.claude/settings.local.json`. Only `approve-protected` (a person) can
    approve those.
  - A CI path is judged only for a pin bump. The CI paths are
    `.github/workflows/**`, `.github/actions/**` (composite actions),
    `.github/scripts/**` (scripts that workflow steps run) and
    `.github/ci-images.yml` (the image list a `packages: write` workflow
    mirrors). Before any judge starts (and before a hash is claimed), the
    section is rejected unless every line of the section that names a CI
    path is an item that reads exactly (the separator may be ` -- `, ` — `,
    ` – ` or ` - `; a second item for the same path in any other form
    rejects):

    ```
    - `<path>` -- pin-only: version, SHA, digest or checksum pins; every other line of these workflow files is out of scope
    ```

    The statement and the fence are one line inside the hashed section, so
    an edit of either after an approval voids the record. The file must
    also exist on the base branch. The judge prompt then approves a CI path
    only when the body describes a version, SHA, digest or checksum pin
    bump. Whatever the verdict, every slice snapshot refuses a CI change
    that is not pin-only (`scripts/fsm/workflow_pins.py`), and an owner
    slice verifies each changed `uses:` ref against GitHub with the
    supervisor's credential: a tag must be a tag of that action
    repository, and a SHA needs a trailing `# <version>` comment whose tag
    resolves (annotated tags peeled) to that SHA. A SHA ref stays a SHA
    (never a movable tag), and the version (the comment of a SHA, else the
    tag) never goes down; a version that does not compare is refused. A
    hash value changes only to hex of the same length, a version value only
    between versions (`0`, `1`, `true`, `false` are not versions), and an
    image only at its image position (an `image:`/`container:` value, the
    image argument of `docker|podman run|create|pull` at a command start
    after known options only, `build --from`), never an option value, a
    registry port or a URL. A version value or image tag never goes down
    either (the same suffix, numbers compared; a pair that does not compare
    is refused). Every other CI change is
    built in an interactive session.
  - One judge run per body hash. Before the judge starts, the run claims
    the hash in `~/.local/state/cfgms/protected-judge-verdicts/` (a file
    made exclusively, mode 600) and stores the verdict there. A second run
    for the same hash, whatever the first verdict was, prints
    `PROTECTED_JUDGE_REFUSED:#<n>:already judged ...` and starts nothing, so
    the author cannot ask again until a judge approves. A changed body is
    a new hash. `approve-protected` stays the person's override.
  - It starts one new judge session with the FSM agent-session launcher
    (`scripts/fsm/agent_session.py`, container
    `cfg-agent-protected-judge-<n>`, 15-minute timeout, no GitHub
    credential, no Go caches) and the fixed prompt
    `devcontainer/fsm/prompts/protected-judge.md`. The judge gets an empty
    workspace and a context directory with only `body.md`, `paths.txt` and
    one `base-<k>.txt` per path (the path's content on the base branch, or
    `ABSENT ON <branch>`). In each file the `<` of a context-file tag is
    written `&lt;` (on the host, and again by the entrypoint for every
    session kind), so the issue body cannot close or forge the wrapper
    around it. Nothing comes from the caller's prompt, environment or
    session. Logic: `scripts/lib/protected-judge.py`.
  - The judge session is read-only: no `--dangerously-skip-permissions`;
    its only tool is Read under `/fsm/context`, with `--permission-mode
    dontAsk` and no MCP server. Its final answer is the verdict, which the
    entrypoint writes to `out/verdict.txt`.
  - Only the regular file `out/verdict.txt` whose whole content is
    `JUDGE_APPROVE` (an optional trailing newline) from a session that
    exited 0 is an approve. Then it reads the body again and runs the
    record writer with the hash of the body the judge saw: a body
    that changed meanwhile ends in `hash_mismatch` and no record. Output:
    `PROTECTED_JUDGED:#<n>:approved:<sha256>` and the writer's
    `APPROVED:` / `APPROVAL_RECORD:` lines (exit 0), or
    `PROTECTED_JUDGED:#<n>:rejected:<reason>` (exit 1).
  - Every judged run appends one JSON line (`issue`, `repo`, `paths`,
    `sha256`, `verdict`, `reason`, `at`) to
    `~/.local/state/cfgms/protected-judge.log` (mode 600). The log and the
    verdicts sit beside the approval directory and have no seam of their
    own: only the approval-record test seam moves them, together with the
    records.
- Approval record. GitHub cannot show who wrote a section (agents and the
  founder use one account, and `edit-body`, `append-section`,
  `create-story`, `create-epic`, `materialize-issue` and `project-queue.sh`
  can write one without a prompt). So the owner start honours
  `## Protected Paths` only when the host holds a record for that issue and
  repository whose hash equals the hash of the body it reads now (the
  title and whole body, Founder Notes included; any edit voids it, and an old
  section-hash record needs a new judgement):
  `~/.local/state/cfgms/protected-approvals/<n>.json` (directory 700, file
  600, written atomically; no container mounts it). Without a matching
  record the section unlocks nothing, the run still starts, and its log and
  status say `Protected Paths section is not approved: run
  `pipeline-helper.sh protected-status <n>`, check the paths, then
  `pipeline-helper.sh approve-protected <n> <sha256>``; the REASON column
  of `agent-dispatch.sh fsm-status` and the `pipeline-watch.sh` events say
  `protected_paths_unapproved`. Details: `scripts/fsm/EPIC-DESIGN.md`
  section 7, "Approval record".
  - `protected-status <issue_num>` only reads: `approved`, `not_approved`,
    `changed` (the title or body changed after approval), `needs_new_judgement`
    (an old section-hash record), `no_section` or `invalid (<why>)`; with a section it also prints
    `PROTECTED_HASH:#<n>:<sha256>` and `PROTECTED_PATH:#<n>:<path>` per
    path.
  - `approve-protected <issue_num> <sha256>` is a person's manual
    override. It reads the live issue body with `gh`, checks the section
    with the `file-fix-protected` rules (exact ASCII paths, no control
    characters), refuses unless `<sha256>` is the full body hash (64
    lowercase hex characters; no prefix), prints `APPROVED:#<n>:<path>` per
    path and writes the record.
  - The writers are `protected-judge` and `approve-protected`, both
    through `scripts/lib/protected-approval.py write`. Run one of them once
    for every issue that has a `## Protected Paths` section before its owner
    starts, and again after any edit of its body.
  - Output escapes every character that is not printable ASCII.
  - **No settings allow rule may cover `approve-protected`.** Both writers
    refuse when `CFGMS_AUTONOMOUS` is set. Run them on the host that runs
    the owner. A local allow rule such as `Bash(pipeline-helper.sh:*)` or
    `Bash(python3:*)` in a host settings file defeats the manual override
    (records then only guard against mistakes). Reeve and live containers
    mount the host's `~/.claude` read-write and can add such a rule or a
    host hook, so until the owner runs as its own user (cut-over part 3)
    the records guard only against mistakes.
- Both verbs find the section with the owner run's reader
  (`scripts/lib/strict-protected-paths.py` calls `extract_section` and the
  heading predicate of `outputs.strip_protected_paths`, which use
  `SECTION_RE` and `_header_matches` in `scripts/po-cycle-preflight.py`).
  So every heading the owner run reads is refused by `file-fix`: any case,
  any spacing after `##`, a decorated heading (`## Protected Paths (2)`,
  `## protected paths:`), CRLF line ends, and a heading inside a code fence
  (the reader counts it). A `### Protected Paths` heading is not read by the
  owner run, so it is not refused.
- `file-fix` also refuses a section that shows only after a text change the
  owner run does not make today: CR-only line ends; invisible characters
  removed (BOM, zero-width, soft hyphen, format and C1 control characters,
  variation selectors, fillers); U+2028, U+2029 and U+0085 read as line
  ends; Unicode NFKC form. Both verbs refuse a body with a NUL, another
  control character other than tab, LF and CR, or DEL.
- The check and the owner run read a body alike only when both use the same
  tooling revision.

All three refuse, before any network call:

- any run with `CFGMS_AUTONOMOUS` set to anything other than empty, `0`,
  `false` or `no` (any case): autonomous agents may not create issues through
  them (the cfgms hook blocks raw `gh issue create` for them);
- a title that is empty, starts with `-`, holds a control character, a Unicode
  bidi control (U+202A-U+202E, U+2066-U+2069) or U+2028/U+2029, or is longer
  than 256 characters;
- a body file whose resolved path (realpath, so a symbolic link in a parent
  folder does not escape) is not under `<repo>/.pipeline-scratch/`, or whose
  name does not end in `.md`. `<repo>` is the cfgms checkout that holds the
  helper (`<repo>/.claude/tooling/scripts/`), accepted only when git names it
  as its work-tree top level; `.pipeline-scratch` must be a real directory.
  It is not under `.claude/` because Claude Code treats `.claude/` as a
  protected path: a settings allow rule cannot pre-approve a write there.
  `.claude/scratch/` is not accepted.
  Also refused: a body file that starts with `-`, is a symbolic link, is not a
  regular readable file, is empty, is larger than 65536 bytes, or whose name
  is on the credential-name list of `scripts/fsm/secrets_scan.py`;
- The body is read once (`scripts/lib/strict-body-read.py`: from the scratch
  folder down, no symbolic link followed on the way) into a mode-600 file
  made with `mktemp` in the system temp dir. Every later check and the
  publish use that copy, and it is removed on exit, so a file changed after
  the checks does not change what is published;
- a body that matches a known credential shape (private key block, PGP
  private key block, GitHub token or fine-grained PAT, AWS access key id,
  Slack token, Anthropic API key, OpenAI project key, Google API key, GitLab
  PAT, Stripe live key, npm token, JWT). The message
  names the rule, never the text. This gate catches known token shapes and
  stray files, not confidential prose;
- for `file-fix` and `file-fix-protected`, a body with a `<!-- cap: -->`
  marker (tags come from `--cap` only).

A body can still @mention users and cross-reference issues; the Tech Lead's
body rules cover that.

## ADR publish

The founder approves an ADR's text with Reeve. Reeve puts the text, word for
word, in a cfgms issue, in one marked block (below). The `/orc` cycle on the
host publishes an issue that Reeve filed with `file-adr` (`po-act.sh
adr-publish-sweep`, below); a person can also run
`scripts/adr-publish.sh <issue>`. It copies the text to
the path in the block, byte for byte, and opens the pull request. No agent
writes or changes the text, and no owner run is started. The founder's merge
of that pull request is the approval.

### ADR publish block

One block per issue. The start line, the text, the end line, each marker on a
line of its own and exactly as shown (no spaces before or after, LF line
ends):

```text
<!-- adr-publish begin path="docs/architecture/decisions/NNN-<slug>.md" -->
# ADR-NNN: <title>

<the approved text, word for word>
<!-- adr-publish end -->
```

- The path is `docs/architecture/decisions/` + three digits + `-` + lowercase
  ASCII words (`a-z`, `0-9`) joined by single `-` + `.md`; at most 120
  characters. The file must not exist on develop, and no other ADR may have
  the same number.
- To change an ADR that exists, the start line ends in ` replace`:
  `<!-- adr-publish begin path="docs/architecture/decisions/NNN-<slug>.md" replace -->`.
  The file must then exist on develop.
- The text is every line between the two marker lines. The file gets those
  lines, each ending in LF (so the file ends in one LF). Its first line is
  `# ADR-NNN: <title>`, with the NNN of the path. The title must not hold a
  GitHub closing keyword (`close`, `closes`, `closed`, `fix`, `fixes`,
  `fixed`, `resolve`, `resolves`, `resolved`, any case, an optional colon,
  then `#N`, `owner/repo#N` or an issue URL).
- The text is valid UTF-8 with no control character other than tab and LF
  (no CR) and no character of the Unicode classes Cf (format: bidirectional
  controls, zero-width characters, the byte order mark), Zl, Zp (line and
  paragraph separators), Co (private use) or Cn (unassigned).
- No other line of the body contains `<!-- adr-publish`.
- The issue is filed by Reeve (its GitHub App, GraphQL `author` Bot
  `cfg-reeve`) and locked. Every edit of the body is by Reeve's App too: one
  edit by any other account refuses the issue. To change the text, Reeve
  edits the body (or files a new issue); a person never edits it.
- The issue body can hold other text around the block; only the block is
  copied. GitHub keeps an issue body under 65536 characters.

### Filing the issue: file-adr

Reeve files the issue with
`pipeline-helper.sh file-adr "<title>" <body_file>`. It takes exactly these
two arguments (no flag) and:

- refuses when `CFGMS_AUTONOMOUS` is set (not empty, `0`, `false` or `no`).
  No rule names Reeve's container: it runs with the variable unset, as
  `file-fix` needs;
- checks the title and the body file with the `file-fix` rules (one line, no
  control or bidi character; the file under `<repo>/.pipeline-scratch/`, ends
  in `.md`, read once into a private copy, no known credential shape);
- before any network call, checks the copy with `adr_publish.py` itself (an
  import, not a second parser): valid UTF-8, `parse_block` (exactly one
  block, the path rules, the heading, the characters, no closing keyword in
  the ADR title), no white space at the start or end of the issue title
  (GitHub trims it, so the read-back compare would fail), no closing keyword
  (`CLOSING_RE`) in the issue title, and `check_body_characters` on the whole
  body (the block's character rule, `_REFUSED_CATEGORIES`, tab and LF
  allowed: no control character, CR included, no format character such as a
  bidi control, a zero-width character or a tag character, no line or
  paragraph separator, no private-use or unassigned code point; the text
  around the block is not published, but the issue page shows it);
- unsets `GH_REPO`, `GH_HOST` and the enterprise tokens before the first
  network call, so a caller's settings cannot point any call elsewhere;
- then, before the create, runs `check_develop_target`, the target check
  `adr-publish.sh verify` runs: it reads the decisions folder on develop with
  the git trees API and refuses an ADR number another file holds, a path that
  exists without `replace` (`path_exists_on_develop`) and a missing file with
  `replace`;
- makes the issue with one REST call (`POST repos/cfg-is/cfgms/issues`,
  labels `internal` only), the body the bytes of the copy, then locks it
  (one retry);
- reads the issue back with `adr_publish.read_issue` and refuses unless
  `check_issue` passes (author and every body edit: Reeve's App; locked),
  the body equals the copy byte for byte, the title is the title given, the
  `internal` label is on it (GitHub drops a label without an error when the
  token lacks triage or push rights), and `parse_block` passes.

It prints `CREATED_ADR_ISSUE:<n>:<url>` and
`ADR_CHECKED:#<n>:<path>:<sha256>`. The issue has no `story` or `bug` label
and no project item, so no board status that the Draft drain, the Tech Lead
or the owner start reads. When the create call fails or its output has no
issue number, the issue may still exist: the message says to find it by its
title and close it before filing again. When the number is known and the
node id is missing, the lock or a check after the create fails, the issue
stays and the message ends with
`NEXT: close issue #<n> before you file again` (a rerun makes a second
issue). The verb does not close it. The author is the account the token acts
as: in Reeve's container, Reeve's App.

Second guard: the preflight (`po-cycle-preflight.py`) holds every item whose
body has a line that starts with an `<!-- adr-publish` marker (after
optional spaces or tabs; any case and spacing after `<!--`), reason
`adr_publish_issue`. A body that only quotes the marker inside a line is not
held. A Draft item is left out of `pipeline_state.drafts` (the Draft drain's
input; a Draft body that cannot be read is left out as
`adr_publish_unknown`); a Ready issue, epic or private draft gets an owner
start hold and a story dispatch hold. Each one is listed in
`adr_publish_held` (`number`, `item_id`, `title`, `status`, `reason`), in the
cache file and in the default summary that `/orc` reads (with the count
`counts.adr_publish_held`).

### What it does

`adr-publish.sh <issue>` (refused when `CFGMS_AUTONOMOUS` is set) checks the
rules above, makes a fresh clone of develop (`gh repo clone`, a temporary
folder), refuses when a folder on the way to the path is not a real folder,
writes the text without following a link, commits
`docs: add ADR NNN <title> (Issue #N)` (`replace` for a replace block) with
the account gh acts as (`gh api user`) as author and committer (its
`<id>+<login>@users.noreply.github.com` address), pushes branch
`adr/issue-<N>` and opens a pull request to develop whose body gives the
text's sha256. When a pull request from that branch of cfg-is/cfgms (any
state) or the branch exists, it says so and changes nothing. A pull request
from a fork's branch of the same name does not count.

The `CFGMS_AUTONOMOUS` refusal is advisory: every agent container holds the
host's GitHub token, and an agent that unsets the variable, or makes the same
commit by hand, is not stopped by it. The real control is the founder's
release: the pull request is class approval, and only a person lets it merge.

The commit and the body say `Refs #N`, not `Fixes #N`: GitHub links a closing
keyword in a body or a commit message, and a pull request that closes an
issue takes the story path, where an agent's PASS enqueues it. With no closing
reference the pull request is a no-story pull request of class approval (an
ADR): a person reads and merges it. Close the issue by hand after the merge.

### The sweep: po-act.sh adr-publish-sweep

The `/orc` cycle runs `po-act.sh adr-publish-sweep` (no argument) on the
host, as the founder's gh account (`orc.md`, step 3). It is refused when
`CFGMS_AUTONOMOUS` is set (`ADR_PUBLISH_SWEEP_REFUSED:autonomous`, exit 3).
It:

- reads the open issues with the label `internal` that Reeve's App
  (`cfg-reeve[bot]`, type Bot) filed, with REST, in pages of 100 (at most 20
  pages; more gives `ADR_PUBLISH_SWEEP_NOTE:list_truncated`). It keeps only
  an issue whose one label is `internal` (as `file-adr` makes it; Reeve's
  stories, bugs and epics have more labels) and that the preflight holds as
  `adr_publish_issue` (its own `adr_publish_hold`). An issue the preflight
  holds that has other labels too prints
  `ADR_PUBLISH_SKIPPED:<N>:labels <names>` and is not published. Pull requests
  are skipped;
- for each issue N, in number order: when a pull request from
  `cfg-is:adr/issue-<N>` exists (any state; a fork's PR does not count) it
  prints `ADR_PUBLISH_EXISTS:<N>:pr:<pr>:<open|closed|merged>:<url>`; when
  only the branch exists, `ADR_PUBLISH_EXISTS:<N>:branch_no_pr:adr/issue-<N>`
  (a publish that stopped after the push: a person looks at it);
- else runs the read-only checks of `adr_publish.py` in its own process, with
  no clone: `issue_block` (author, edit history, lock and block rules) and
  `check_develop_target` (the ADR number and the path on develop, read with
  the git trees API). A refusal there prints
  `ADR_PUBLISH_REFUSED:<N>:<reason> <detail>` and does not count as a run. A
  crash of a check prints `ADR_PUBLISH_ERROR:<N>:check_crashed <type>`;
- else runs `adr_publish.py <N>`, with all of the checks above, and prints
  `ADR_PUBLISHED:<N>:<url>`, `ADR_PUBLISH_EXISTS:<N>:<what>` or
  `ADR_PUBLISH_REFUSED:<N>:<reason> <detail>` (the reason and detail of
  `ADR_PUBLISH:refused:`). A run with no result line prints
  `ADR_PUBLISH_REFUSED:<N>:no_result exit_<rc> <last stderr line>`. A run
  that takes more than 900 seconds is stopped with its process group:
  `ADR_PUBLISH_ERROR:<N>:timeout 900s`. Each run gets its own temporary
  folder (`TMPDIR`), removed after the run, so a killed run leaves no clone;
- does at most 3 runs per sweep (an `exists` result does not count); the
  rest wait for the next cycle: `ADR_PUBLISH_DEFERRED:<N>:cap_3`;
- prints `ADR_PUBLISH_ERROR:<N>:pr_read_failed` or `:branch_read_failed` when
  a read for one issue fails, and goes on.

A refusal does not stop the other issues. The issue stays open, so the next
cycle prints the refusal again until Reeve fixes or closes the issue.

The last line is `ADR_PUBLISH_SWEEP:none` (no ADR issue) or
`ADR_PUBLISH_SWEEP:done:published=<n>:exists=<n>:refused=<n>:deferred=<n>:error=<n>`
(exit 0). At the first rate-limit answer it stops with
`ADR_PUBLISH_SWEEP_ABORTED:rate_limited` (exit 75), as `lock-sweep` does: a
rate-limit text in a gh read's error, in the error text of a gh or git
failure (a refusal reason that ends in `_failed` or `_unreadable`) or in a
run's stderr. The detail of another refusal (a file name, for example) is
not read for it. A failed list read gives `ADR_PUBLISH_SWEEP_FAILED:list_read`
and a failed import of `adr_publish.py` or of the preflight gives
`ADR_PUBLISH_SWEEP_FAILED:config` (exit 1). An invalid `CFGMS_BASE_BRANCH`
stops `po-act.sh` before the sweep starts (its `ERROR: CFGMS_BASE_BRANCH ...`
line, exit 2).

`adr-publish.sh verify <pr> [--head <sha>]` is the check that the pull
request's text equals the issue's text. It passes only when:

- the head is branch `adr/issue-<N>` of cfg-is/cfgms (not a fork), the base is
  develop, and the pull request has no closing issue reference;
- the pull request has exactly one commit, the head; its author and committer
  are the account gh acts as; its message has no closing keyword; its one
  parent is the merge base with develop;
- it changes exactly one file (one row, and the PR's `changed_files` is 1),
  the block's path (`added`, or `modified` for `replace`; no rename);
- on develop, no other ADR has the number NNN, and the path is absent (or,
  for `replace`, present);
- at the head, read from the git trees API (no link followed), every folder
  on the way is a real folder and the path is a regular file (mode 100644)
  whose blob bytes equal the block;
- issue N still passes the author, edit, lock and block rules.

It prints `ADR_VERIFY:PASS ...` or `ADR_VERIFY:FAIL:<reason> ...`.

### The ADR rule in review-pr and enqueue

A pull request from an `adr/` branch (compared in lower case, so `ADR/...`
counts too) is reviewed and merged only as a no-story pull request of class
approval (`agent-dispatch.sh _adr_guard`, used by `review-pr` and
`po-act.sh enqueue` on every way, before the story, item and slice arms act).
A story or item branch, a slice, a story argument or a closing reference
refuses it (`adr_change_needs_no_story_approval`), as does another class
(`adr_change_not_approval_class`), a name other than exactly `adr/issue-<N>`
(`adr_branch_malformed`) and a file list that cannot be read whole: the read
fails, the rows are not exactly the PR's `changed_files`, or `changed_files`
is 3000 or more (`adr_files_unknown`). The file list is read only for an
`adr/` branch. Enqueue reads the head again after the file read and refuses
when it moved (`head_moved_during_adr_check`): the merge is bound to the head
it read first.

Any other branch keeps its normal way: a story, slice or item pull request
may change files under `docs/architecture/decisions/` (owner and story work
does), and a no-story pull request that does is class approval by
`no_story_class.py`, as before.

For an `adr/issue-<N>` pull request, `review-pr` runs `verify` on the host,
bound to the reviewed head, and puts the line in the review prompt; the
reviewer reports it in the verdict comment.

## PR validator

`agent-dispatch.sh validate-pr <PR> --head <sha>` runs the validator
(`make test-agent-complete` in the firewalled validator container, no
credential inside) on a PR head and posts the commit status `validator`
with the host's GitHub token: `pending`, then `success`, `failure` or
`error`. The description is short and holds no log text. The log stays on
the host under `~/.cache/cfgms-validator/logs/`.

- Internal PRs run with a validator-only shared build cache
  (`~/.cache/cfgms-validator/shared/`, new each day and for each image). Fork
  and external PRs run only after a person released the exact head, and then
  with caches made for that run. Dependabot PRs also use run caches.
- A passing `(base branch, merge base, tree, image id)` is not run again:
  `VALIDATE_CACHED` posts `success` again.
- At most `CFGMS_PR_VALIDATE_MAX` (default 2) PR validator runs at once (a
  run counts from its start, before its container), and only when the host
  capacity gate has room (`VALIDATE_DEFERRED:resources`). A stale image
  defers (`image_stale`); `validate-pr` never rebuilds it.
- `validate-develop --sha <sha>` does the same for the base branch tip.
- The `/orc` preflight lists `validate_head` and `validate_develop` in
  `validator_recommendations`. An FSM publish posts `success` on the head it
  validated, so a slice needs no second run.
- The gate is the host file `~/.config/cfgms/validator-gate` (first word of
  the first non-blank line `on`; `CFGMS_VALIDATOR_GATE=1|0` overrides). Live, the status counts: in the
  CI verdict, in the slice LANDING signal, in `po-act.sh enqueue` (refused
  without `validator` = success on the head) and in the broken-develop check.
  Off (the default) it is reported only.

See `scripts/fsm/DESIGN.md` §7.1.

## Waking a live owner: po-act.sh wake

An owner cannot read CI job logs from its container (GitHub serves them
only to a signed-in request). When its checks fail, the
supervisor copies the failed CI job logs to `/fsm/context/slices/<n>/checks.log`
for it (`scripts/fsm/cilog.py`). Before that, for a failure that looks like a
flake (every failure is a failing Go test in a package the slice does not
change, a test an open `flaky`+`internal` issue names, or a runner fault), the
supervisor runs the failed jobs again once for the head, with no model, wake or
round, and wakes the owner only if they fail again; `checks.log` then says
which tests failed both times (`scripts/fsm/ciflake.py`, `EPIC-DESIGN.md`
§LANDING; `CFGMS_FSM_CI_RERUN=0` turns it off). When orc finds more (a develop defect, a
cause outside the log), it writes what it found as a note in the epic's own folder of the memory clone,
`<memory_dir>/areas/<area>/epics/<epic>/orc-*.md`. Then:

```bash
./.claude/tooling/scripts/po-act.sh wake <RUN_ID> --slice <N> --note-file <path>
```

asks the supervisor for one owner turn about the note. The command is
asynchronous: it only queues a request. The result is a line in the run's
`logs/supervisor.log`: `FSM_WAKE_DELIVERED` or `FSM_WAKE_DROPPED`.

- `po-act.sh` checks the run and the note, then writes one request file
  (slice, the slice's round from its `status.json`, the note's path relative
  to the memory folder, its SHA-256) into `<run dir>/wake-requests/`, outside
  the folders the owner container mounts: `FSM_WAKE_QUEUED:<RUN_ID>:<N>`
  (exit 0).
- It refuses with one `FSM_WAKE_REFUSED:<RUN_ID>:<reason>` line (exit 3, no
  request written): `invalid_run_id`, `unknown_run`, `not_epic`,
  `not_live:<status>`, `lease_not_held` (this host does not hold the run's
  lease), `invalid_slice`, `unknown_slice` (no status.json for the slice),
  `no_memory_dir` (run.json has no memory_dir or epic), `note_not_in_memory`
  (not a regular file below the run's `memory_dir`, or a symlink in any
  part), `note_path_invalid` (longer than 200 characters, a character outside
  `[A-Za-z0-9._/-]`, a `..` part, or a base name that is not `orc-*.md`),
  `note_not_in_epic_folder` (not directly in `areas/<area>/epics/<epic>/`),
  and the note reasons of `retry_rule._read_bounded` (`note_too_large` above
  16 KiB, `note_not_text`, `note_empty`, `note_not_a_file` (for example a
  FIFO), `note_has_control_characters`, `note_unreadable`).
- The supervisor takes the request in its owner loop and removes it. It
  delivers it when the slice waits for the owner (`REJECTED`, `STALE` or
  `NEEDS_OWNER`) in the round the request recorded, fewer than 2 orc wakes
  (`ORC_WAKE_LIMIT`) reached that slice in that round, the note still has the same SHA-256, and the run's secret scan
  finds nothing in it. It copies the checked bytes to
  `<run dir>/context/orc-notes/<sha256>.md`, which the owner has read-only at
  `/fsm/context/orc-notes/`, and queues the event "slice N round R (pull
  request #P): orc wrote a note for you. Read
  /fsm/context/orc-notes/<sha256>.md.". Every owner container mounts the
  memory clone read-write, so the owner is pointed at the copy, not at the
  memory file. The event holds only numbers and the SHA-256, never note text.
  An owner turn that is open gets the event in its next turn.
- Else it drops it: `FSM_WAKE_DROPPED:<RUN_ID>:<N>:<reason>` with
  `slice_not_waiting`, `round_changed`, `orc_wake_limit`, `note_changed`,
  `note_secret_detected` (the finding is not logged),
  `note_not_in_epic_folder`, `bad_request` (a request file that is not well
  formed; slice 0), `not_removable` (a request file that could not be
  removed: recorded once, never read again), `internal_error` (an error
  while delivering, for example a full disk; no wake is spent),
  `stale_at_start` (a request written before the current supervisor took
  the run lock, so meant for an earlier one) or `run_ended` (the run ended,
  was stopped by a signal, or was abandoned). The line is on stdout and in
  `supervisor.log`, and an `orc_wake_dropped` or `orc_wake` record is in
  `state.jsonl`. The supervisor takes requests one at a time, so a request
  it has not taken yet stays on disk if it stops; a log file it cannot write
  does not stop the wake handling.
- A signal (SIGTERM, SIGHUP, SIGINT) drops every request left with
  `run_ended`, also when the run is resumed later: send the wake again
  after the resume. `supervisor.py abandon` drops the requests left in an
  abandoned run with `run_ended`.
- Each request gets at most one result line (`FSM_WAKE_DELIVERED` or
  `FSM_WAKE_DROPPED`). It gets exactly one, except in these known limits:
  - A signal in the short window after the supervisor removes the request
    file and before it starts to handle that request: that request gets no
    line and no record.
  - A signal in the short window after the supervisor marks the request as
    answered and before the line is written: that request gets no line.
  - A second signal while the supervisor drops the requests left after the
    first: the request in hand can get no line; the rest stay on disk and
    get a line at the next start (`stale_at_start`) or at an abandon
    (`run_ended`).
  - A kill that Python cannot catch (SIGKILL, a power loss): the request in
    hand gets no line; the rest stay on disk as above.
  - stdout cannot be written: the line is lost (it is then not written to
    `supervisor.log` either). A `supervisor.log` that cannot be written
    alone loses only that copy.
  In each case the wake is delivered at most once. When orc finds no line
  for a request, it can send the wake again.
- A wake sent while a resumed run is still restoring (it is live, but its
  owner loop has not started) is queued and handled when the loop starts.
- A wake is counted only after its event is queued. The count is read back
  from `state.jsonl` at a resume.
- A wake changes no slice state, round, round budget or wake budget.

## GitHub API usage log

Every host pipeline helper uses the same GitHub login. The host counts the
`gh` commands its helpers run, so that a rate-limit block can be traced to a
tool.

- **What is counted.** The shell entries (`pipeline-helper.sh`,
  `project-queue.sh`, `po-act.sh`, `pipeline-watch.sh`, `agent-dispatch.sh`,
  `pr-review-helper.sh`, `pr-security-findings.sh`, `rebase-pr.sh`,
  `refresh-pipeline-fields.sh`, `adr-publish.sh`) source
  `scripts/lib/gh-usage.sh`; `po-cycle-preflight.py` and `fsm/supervisor.py`
  call `gh_usage.activate()`. Each puts `scripts/lib/gh-shim` first on `PATH`
  and sets `CFGMS_GH_TOOL` (the innermost helper) and `CFGMS_GH_TOOL_ROOT`
  (the first helper in the chain). Their children (Python helpers, the
  supervisor's `gh` calls for owner containers) inherit both. One `gh`
  command is one count.
- **Host only.** Nothing is counted inside a container: the lib and
  `activate()` do nothing when `/.dockerenv` or `/run/.containerenv`
  exists, and `agent-dispatch.sh` passes no new variable, mount or `PATH`
  into a container. Calls from containers, from a Claude session's own Bash
  tool and from scripts outside `scripts/` are measured only as one total
  (the estimate below).
- **The shim** runs the next `gh` on `PATH` with stdin and stdout passed
  straight through (never read) and copies stderr through as it arrives,
  keeping only its last 4 KiB to classify a rate-limit failure. The caller
  gets gh's exact bytes on each stream and its exit status; when a caller
  merges the two streams (`2>&1`), their order can differ from a direct
  call. The shim waits for `gh` to exit, then reads what is left on stderr
  for at most about 1 s, so a child of `gh` that keeps stderr open does not
  hold the caller. SIGTERM, SIGINT and SIGHUP are
  forwarded, and on Linux `gh` gets SIGTERM when the shim dies. A log write
  that fails changes nothing.
- **Log directory**:
  `${CFGMS_GH_USAGE_DIR:-${XDG_STATE_HOME:-~/.local/state}/cfgms/gh-usage}`
  (mode 700, files 600; not mounted into any container). Files older than 14
  days are deleted at each snapshot.
  - `calls-<UTC date>.jsonl`, one line per command: `ts`, `tool`, `root`,
    `kind` (`graphql`, `rate_limit`, `rest` for any other `gh api`, `local`
    for `gh auth token`, else `cli:<subcommand>`), `exit`, and `rate_limit`
    (`primary` or `secondary`) only when a failed command hit a rate limit.
    No arguments, no output text.
  - `snapshots-<UTC date>.jsonl`: `ts` and `core` / `graphql` with `limit`,
    `used`, `remaining`, `reset`, from `gh api rate_limit` (which does not
    count against the budget).
- **Snapshots.** `pipeline-helper.sh gh-usage snapshot` writes one; the
  watcher (`pipeline-watch.sh`) runs it once per slow tick (default 300 s,
  `PIPELINE_WATCH_SLOW`) and prints no event for it. Snapshots exist only
  while the watcher runs.
- **Report.** `pipeline-helper.sh gh-usage report [--since <N>m|<N>h]`
  (default `1h`) prints the commands per tool and per root, the rate-limit
  failures per tool, the host-logged commands (all except kinds `rate_limit`
  and `local`), the snapshot span (the first and the last snapshot in the
  window), the budget used per resource over that span (the sum of increases
  of `used` between snapshots with the same `reset`; across a reset the later
  `used` counts and the total is marked a lower bound) and **other callers
  (estimate)** = core used + graphql used − the host-logged commands in the
  same span (after the first snapshot, up to the last). That one number is
  everything else on the login (containers, interactive sessions, unlisted
  scripts); it is an estimate, printed unclamped: a negative value means host
  commands cost less than one point each on average (commands that use no
  budget, such as local or config commands, calls refused while rate-limited,
  or calls that never reached the API). With fewer than two snapshots in the
  window it reports no budget.
- **Tests.** `run-tooling-tests.sh` exports `CFGMS_GH_USAGE_DIR` to a temp
  dir, so a tooling run leaves the host log unchanged;
  `CFGMS_GH_USAGE_CONTAINER_FILES` (colon-separated paths) replaces the two
  container marker files in tests.

## Orchestrator host scripts: scripts/orc

The long-running helpers of the orchestrator (orc). They run on the host, from any
folder, and call the public commands of this repository; the gates stay in those commands.

| Script | What it does | How orc starts it |
|---|---|---|
| `starts.sh` | starts owners in the order of `start-list.txt`, after the checks in `prestart-lib.sh` | background job, one instance |
| `autoreview.sh` | reviews each open slice PR once its head is green, one at a time; not while its epic is Blocked | background job, one instance |
| `prtests.sh` | runs the PR validator for each `<PR> <head>` line of `pr-tests.txt` until it has a result | background job, one instance |
| `balance.sh` | sets CPU quotas, CPU shares and load ceilings by the number of running validators | background job, one instance |
| `wait-event.sh` | ends at the next event that needs orc; handles slice merges and disk cleanup itself | background job, again after each wake |
| `two-reviews.sh <PR> <head> [--second-only]` | two reviews of one head, for class claude_dir | background job per PR |
| `audit-done.py <output> [run id] [--repaired=] [--listed=] [--full]` | reads an epic audit result: prints the gaps, or closes the epic with `audit-close` | once per audit |
| `test-complete-facts.sh <PR>...` | prints the check results that an audit context needs | by hand |
| `owner-asks.sh` | prints new requests from owners in the notes folder | from `wait-event.sh`, or by hand |
| `ready-not-listed.sh` | prints issues at Ready that no list of orc knows | by hand |

State files are in `<cfgms checkout>/.pipeline-scratch/orc/` (`CFGMS_ORC_STATE_DIR`).
Change a job by editing its list file, not by stopping the job. The header of each
script names its files; the numbers are environment variables with defaults in the
script. Example:

```bash
CAP=11 ./.claude/tooling/scripts/orc/starts.sh
```

## Tests

From a cfgms checkout:

```bash
./.claude/tooling/scripts/tests/run-tooling-tests.sh [--group claude-tooling,security-review,devinfra] [--shard K/N]
```

`--shard K/N` runs shard K of N; every test unit runs in exactly one shard. The workflow runs 4 shards, and the `tooling-tests` check is green only when all four are `success`. The last job compares the units that each shard ran with `run-tooling-tests.sh --list-units` (`scripts/tests/shard-compare.sh`): a missing, doubled or unreported unit makes it red. With no option, everything runs.

## License

AGPL-3.0, the same as cfgms.
