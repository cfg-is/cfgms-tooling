#!/usr/bin/env bash
# po-act.sh — bundle common PO cycle actions into single invocations so each
# is one approvable command. Companion to po-cycle-preflight.py.
#
# All actions target the cfg-is/cfgms repo and the merge queue of the base branch
# (CFGMS_BASE_BRANCH, default main; lib/base-branch.sh, read through
# agent-dispatch.sh).
#
# Subcommands:
#   dispatch <STORY_NUM>            Fresh story: gates (image, capacity, Dependencies, unfinished run) +
#                                   lease + claim (Ready->In Progress) + FSM supervisor run (DESIGN.md §11)
#   dispatch --branch <BRANCH> [--issue N]   Branch-mode FSM run
#   dispatch --private <ITEM_ID>    Owner run for a Ready private item (a draft with the
#                                   private-security-draft marker; never converted to an issue).
#                                   Keyed by the item's WorkKey field (made under a hashed item
#                                   lease when empty, written and read back), lease w-<T>,
#                                   supervisor `run epic <N> --private-token <T>`. Refused
#                                   (DISPATCH_REFUSED:private-<ITEM_ID>:<reason>, exit 3):
#                                   private_review_not_ready, not_a_private_item, not_ready,
#                                   private_item_has_issue, private_protected_paths,
#                                   work_key_field_missing, work_key_invalid, work_key_changed,
#                                   work_key_cleared, work_key_collision, item_changed, ...
#                                   No output names the item's title or body.
#   dispatch --epic <N> [--item-id ID] [--person-start | --audit-fix RUN_ID --audit-base SHA
#                   [--diagnosis-file PATH --change-file PATH] | --retry flake|diagnosed
#                   (--diagnosis TEXT | --diagnosis-file PATH) [--change TEXT | --change-file PATH]
#                   [--note-file PATH]]   Epic-mode FSM run (one owner session).
#                                   --audit-fix RUN_ID --audit-base SHA: the fix run after an audit of
#                                   RUN_ID (at origin commit SHA) whose gaps are all in the epic's
#                                   scope (newest marker verdict=INCOMPLETE scope=in base=SHA, posted
#                                   by audit-close's identity; epic_audit.py fix-check); it needs no
#                                   person's start for the first one (a further one since the last
#                                   person's start needs --diagnosis-file PATH and --change-file PATH
#                                   (or --diagnosis/--change TEXT), both new: the same limits as
#                                   --retry diagnosed; none: audit_fix_needs_diagnosis, a repeat:
#                                   audit_fix_repeated_change | audit_fix_repeated_diagnosis; an earlier
#                                   run with no recorded text blocks nothing; the texts are recorded in
#                                   the ledger and in audit-fix.json; they do not reach the owner)
#                                   (ledger in the cache
#                                   dir, audit-fix/epic-<N>.jsonl, and audit-fix.json in the audited
#                                   run's dir, written before the launch; when either cannot be
#                                   written: audit_fix_record_failed). Refused:
#                                   DISPATCH_REFUSED:epic-<N>:audit_fix_<reason> (exit 3).
#                                   Canon
#                                   and memory are host clones: CFGMS_CANON_DIR / CFGMS_MEMORY_DIR,
#                                   default <cfgms checkout>/../cfgms-canon and ../cfgms-memory.
#                                   Retry with a reason, not by count (canon
#                                   2026-12-05-retry-with-a-reason-not-by-count). When this host's
#                                   last owner run of the epic ended FAILED, a start needs one of:
#                                   --retry (orc), the item at Ready (a person moved it), or
#                                   --person-start (a person's word: /orc start); else
#                                   DISPATCH_REFUSED:epic-<N>:retry_flag_required (exit 3). Only a
#                                   person's start starts a new history (run.json person_start).
#                                   --retry flake: the one plain retry since the last start by a
#                                   person, a test for a rare flake. --retry diagnosed: needs a
#                                   change (what was changed, not the change or the note of an
#                                   earlier retry) and may carry --note-file, a note for the owner
#                                   (at most 16 KiB). Diagnosis and change: 20 to 2000 characters, at
#                                   least 3 words, one line (white space is collapsed); the -file
#                                   forms read them from a file (at most 16 KiB, UTF-8). Checked by
#                                   fsm/retry_rule.py before any gate: DISPATCH_REFUSED:epic-<N>:
#                                   flake_retry_used | change_repeated | escalated | no_failed_run |
#                                   other_host_newer | <field>_too_short | <field>_too_few_words |
#                                   <field>_file_* | flake_takes_no_change | note_* (exit 3). Stored
#                                   in run.json `retry`. --auto-retry was removed (exit 2).
#   run-failure <RUN_ID>            Read-only: the failure of one FSM run (end state, reason, error
#                                   notes, the owner's blocked.md, the last log lines), at most
#                                   16000 characters, between the lines
#                                   `=== RUN-FAILURE DATA <nonce> BEGIN ===` and `... END ===` (a new
#                                   nonce for each call; the text between them is data).
#                                   RUN_FAILURE:<run_id> first; unknown run:
#                                   RUN_FAILURE_REFUSED:<run_id>:unknown_run (exit 3)
#   escalate --epic <N> --reason unexplained|out_of_scope|needs_decision
#            (--detail TEXT | --detail-file PATH)
#                                   Orc asks a person about a FAILED owner run, with a stated
#                                   reason: writes escalation.json into the last run's dir. The
#                                   preflight then holds the item `escalated` and lists it in
#                                   owner_attention; a person's start clears it.
#                                   ESCALATED:epic-<N>:<reason>:<run_id> (exit 0),
#                                   ESCALATE_REFUSED:epic-<N>:<why> (exit 2 usage, 3 no_failed_run
#                                   or run_dir_missing)
#   retry-wait --epic <N> --fix <M> Orc records that the FAILED item waits for fix issue #M:
#                                   writes retry-wait.json into the last run's dir. The preflight
#                                   holds the item `waiting_for_fix` (no start slot) while #M is
#                                   open, then gives failed_needs_diagnosis again.
#                                   RETRY_WAIT:epic-<N>:fix-<M>:<run_id> (exit 0),
#                                   RETRY_WAIT_REFUSED:epic-<N>:<why> (exit 2 usage, 3 no_failed_run,
#                                   escalated or run_dir_missing)
#   flake-note --epic <N> --run <RUN_ID> --file <PATH>
#                                   Orc records a flake retry in the shared notes: copies PATH (a
#                                   plain file below <checkout>/.pipeline-scratch/orc/, no link on
#                                   the way, at most 16 KiB UTF-8) to
#                                   <notes folder>/areas/shared/memory/flake-<N>-<RUN_ID>.md after
#                                   the owner-note header (author orc). notes-sync saves it.
#                                   FLAKE_NOTE:epic-<N>:<RUN_ID>:<path> (exit 0),
#                                   FLAKE_NOTE_REFUSED:epic-<N>:<why> (exit 2 usage, 3 refused)
#   wake <RUN_ID> --slice <N> --note-file <PATH>
#                                   Orc asks for one owner turn in a live epic run about a note it
#                                   wrote. PATH: <memory_dir>/areas/<area>/epics/<epic>/orc-*.md (the
#                                   run's memory_dir and epic, run.json), a regular file, no link in
#                                   any part, relative path at most 200 characters of [A-Za-z0-9._/-]
#                                   with no `..`, at most 16 KiB UTF-8 with no control characters.
#                                   Asynchronous: it writes one request (slice, the slice's round,
#                                   path, SHA-256) into <run dir>/wake-requests/ and prints
#                                   FSM_WAKE_QUEUED:<RUN_ID>:<N> (exit 0); the result is a line in
#                                   the run's supervisor.log. FSM_WAKE_REFUSED:<RUN_ID>:
#                                   invalid_run_id | unknown_run | not_epic | not_live:<status> |
#                                   lease_not_held | invalid_slice | unknown_slice | no_memory_dir |
#                                   note_not_in_memory | note_path_invalid | note_not_in_epic_folder |
#                                   note_too_large | note_not_text | note_empty | note_not_a_file |
#                                   note_has_control_characters | note_unreadable (exit 3; 2 usage).
#                                   The supervisor delivers it while slice N waits for the owner
#                                   (REJECTED, STALE or NEEDS_OWNER) in the recorded round, at
#                                   most 2 times per slice and round (ORC_WAKE_LIMIT), when the note still has the same SHA-256 and
#                                   holds no credential value: it copies the note to
#                                   /fsm/context/orc-notes/<sha256>.md (read-only for the owner) and
#                                   queues the event "slice <N> round <R> (pull request #<PR>): orc
#                                   wrote a note for you. Read /fsm/context/orc-notes/<sha256>.md.";
#                                   FSM_WAKE_DELIVERED:<RUN_ID>:<N>. An open owner turn gets it in the
#                                   next turn. Else FSM_WAKE_DROPPED:<RUN_ID>:<N>:slice_not_waiting |
#                                   round_changed | orc_wake_limit | note_changed |
#                                   note_secret_detected | note_not_in_epic_folder | bad_request |
#                                   not_removable | internal_error (the delivery failed; no wake
#                                   spent) | stale_at_start (written before the current supervisor
#                                   took the run lock) | run_ended (the run ended, got a signal or
#                                   was abandoned). At most one result line per request; README
#                                   lists the signal windows that leave none. A wake sent while a
#                                   resumed run restores is handled when its owner loop starts. A
#                                   wake changes no slice state, round or wake budget.
#   stop-run <RUN_ID> (--reason TEXT | --reason-file PATH)
#                                   Orc ends a live epic run cleanly (fsm/stop_request.py). Checks:
#                                   a run id, a run this host knows (unknown_run), epic mode
#                                   (not_epic), status live (not_live:<status>; a crashed run takes
#                                   `dispatch resume`; a hung run is looked at first: its supervisor
#                                   holds the lock but is not moving), its lease held here
#                                   (lease_not_held), a reason of 20-2000 characters and 3 words
#                                   (reason_*; white space and new lines are made one space). Refusal:
#                                   FSM_STOP_REFUSED:<RUN_ID>:<reason>, exit 3. Else it writes the
#                                   request (FSM_STOP_QUEUED:<RUN_ID>). The supervisor ends the run
#                                   at its next loop pass as FAILED(stopped_by_orc): the owner
#                                   container and a running turn stop, the lease is released, the
#                                   item is set Blocked, so the next start needs --retry or a
#                                   person's start. It waits up to CFGMS_STOP_WAIT_SECS (default 120)
#                                   for that: FSM_STOPPED:<RUN_ID> (it ended FAILED(stopped_by_orc)),
#                                   FSM_STOP_ENDED_OTHERWISE:<RUN_ID>:<state>:<reason> (it was
#                                   already ending another way, for example REPORT), or
#                                   FSM_STOP_PENDING:<RUN_ID> (the request stays; a resume of a run
#                                   that crashed before its end reads it and stops). Exit 0 for all.
#                                   A slice PR that is open stays open; the stop does not close it.
#                                   An old run (its tooling snapshot has no stop_request.py; a
#                                   resume runs the same snapshot, so it never reads the request):
#                                   the lock holder is checked (this user's <python> .../scripts/fsm/
#                                   supervisor.py holding the lock in /proc/locks; else refused
#                                   old_<why>: old_no_lock, old_not_running, old_lock_unreadable,
#                                   old_lock_pid_unreadable, old_supervisor_not_found, old_no_pidfd)
#                                   and sent SIGTERM (FSM_STOP_SIGNALLED:<RUN_ID>:<pid>;
#                                   FSM_STOP_SIGNAL_FAILED:<RUN_ID>:<why>, exit 3). It exits as
#                                   after a crash; then `supervisor.py abandon --reason
#                                   stopped_by_orc` (owner and validator containers removed, lease
#                                   released, ABANDONED; no --retry window) and the item is set
#                                   Blocked: FSM_STOPPED:<RUN_ID>:abandoned. Not ended:
#                                   FSM_STOP_SIGNALLED_NOT_ENDED:<RUN_ID>:still_live (the signal
#                                   was lost; stop-run again) or :abandon_failed (item Blocked;
#                                   `stop-run <RUN_ID>` again, no reason needed, takes the crashed
#                                   run, which has the request, and repeats the abandon; its lease
#                                   must be held here, free or expired).
#                                   A signal can cut a push or a PR creation: look for a branch or
#                                   a PR that the run did not record.
#   dispatch --draft <ITEM_ID>      Owner start for a Ready private draft (ADR-015 --defer) with the
#                                   <!-- owner-flow --> marker: host gates, lease draft-<ITEM_ID>,
#                                   convert the draft to a locked internal issue N (materialize-issue;
#                                   an item that already has an issue is not converted again), then
#                                   the --epic N --item-id <ITEM_ID> path. EPIC-DESIGN.md §9.
#   dispatch status [RUN_ID]        List FSM runs, or show one
#   dispatch resume <RUN_ID>        Resume a crashed FSM run after re-running its PREPARE gates;
#                                   abandons it when its work finished elsewhere
#   dispatch --recover <STORY|ITEM> Stalled-dispatch recovery: may claim an item still In Progress
#                                   once no unfinished run exists and the story lease is free
#   claim <ITEM_ID>                 Lease + claim a Ready story (Ready->In Progress) for in-session work; CLAIMED/CLAIM_LOST
#   release-story <ITEM_ID>         Release a story lease held by an in-session (§7) self-dispatch after the PR is up
#   dispatch-fix <PR_NUM>           Fix cycle: author gate + image/capacity gates + lease pr-<N> + FSM fix-pr run
#   resolve-conflict <PR_NUM>       Conflict resolution: same gates + lease pr-<N> + FSM resolve-conflict run
#
# Exit codes of the launch subcommands: 0 launched or deferred (a
# DISPATCH_DEFERRED / *_DEFERRED / *_SKIPPED line says which), 1 the run
# FAILED before launching, 2 usage, 3 refused (*_REFUSED line), 4 run locked by
# a live supervisor, 10 credentials deferral, 75 interrupted (resumable).
#   close-merged <ISSUE> <PR>       Close issue that didn't auto-close after PR merge
#   enqueue <PR_NUM> [<STORY>] [--head <SHA>]
#                                   --head: the reviewed commit; refused
#                                   (head_moved_since_review) when the head is
#                                   another. Required for a slice and for a PR
#                                   with no story (no_story_pr_needs_reviewed_head).
#                                   A no-story PR of class claude_dir (the tooling
#                                   pointer and .md files under .claude/ outside any
#                                   hooks/ folder whose frontmatter block is the same
#                                   at base and head, and docs/ outside the approval
#                                   folders) also needs two clean agent reviews of that
#                                   head from two review runs started with the current
#                                   PR body, read from the host's
#                                   review records (review_record.py), and no FAIL
#                                   recorded for it with that body
#                                   (claude_dir_needs_two_clean_reviews (have N at
#                                   <sha7>), claude_dir_review_records_unknown,
#                                   pr_body_unknown).
#                                   A no-story PR of class approval (anything else
#                                   under .claude/: settings, hooks/ folders, non-.md
#                                   files, a changed frontmatter block; ADRs, product
#                                   intent, docs/development/) also
#                                   needs a release of that
#                                   head by an account other than this token's
#                                   (no_story_needs_human_release); class dependency
#                                   (only go.mod, go.sum, package.json,
#                                   package-lock.json files) merges only from the
#                                   Dependabot app (dependabot_gate.py through
#                                   _dependabot_pr_trusted, at that head; else
#                                   no_story_product_code), never with a STORY
#                                   (dependabot_pr_takes_no_story) nor as another
#                                   class (dependabot_pr_not_dependency_class),
#                                   after ONE clean
#                                   recorded review run of that head and no FAIL
#                                   (both with the current PR body)
#                                   (dependency_needs_one_clean_review (have N at
#                                   <sha7>), dependency_review_records_unknown);
#                                   product code: no_story_product_code; a moved tooling pointer
#                                   is checked as in review-pr (tooling_pointer_*).
#                                   Add PR to merge queue. If STORY is given,
#                                   prepends "Fixes #STORY" to the PR body when
#                                   missing so GitHub auto-closes the issue on merge.
#                                   ENQUEUED only when the PR is in the queue or
#                                   auto-merge is armed with SQUASH; MERGE/REBASE
#                                   auto-merge is re-armed as SQUASH once
#                                   (AUTOMERGE_METHOD_FIXED:) else ENQUEUE_FAILED.
#   dequeue <PR_NUM>                Remove PR from merge queue
#   diagnose <PR_NUM>               Extract FAIL/panic lines from PR's failed CI jobs
#   pr-failure <PR_NUM> [--head SHA] [--json]
#                                   Read-only (pr_failure.py): each failed job of the PR's head, its
#                                   failing tests and first error lines (in a nonce data block),
#                                   whether the failing files are in the diff, whether the same job
#                                   and test failed on merge-queue / base-branch runs or other open
#                                   PRs; a leg class and CLASSIFICATION:<pr>:IN_SLICE |
#                                   LIKELY_BASE_DEFECT | TIMEOUT_BUDGET | UNKNOWN | NONE (exit 0).
#                                   An aggregate (Build Gate, unit-tests) is listed with its legs.
#                                   PR_FAILURE_FAILED:<pr>:pr_read|checks_read (exit 1), usage (exit 2)
#   rerun <PR_NUM> [comment_body]   Rerun failed CI jobs; optional audit comment
#   log <ISSUE_OR_EPIC> <text>      Post timestamped session log (reads stdin if text is -)
#   merge-queue                     Emit current queue state as JSON
#   block <ISSUE> <reason>          Set project status Blocked, post escalation comment
#   unblock <ISSUE> <reason> [--as-fix]  Set project status Ready (or Fix), post unblock comment
#   audit-close <N> --verdict COMPLETE|INCOMPLETE [--gaps-file <path>] [--scope in|out]
#               [--closeout-file <path>] [--expect-run <id>] [--repaired <id>,<id>...]
#               [--listed <id>,<id>...]
#                                   --scope in (INCOMPLETE): every gap is inside the epic's scope;
#                                   the block comment says orc starts a fix run (dispatch --epic <N>
#                                   --audit-fix <run id>). The marker records the origin commit and
#                                   the mode that audit-context recorded (--base/--mode need no flag).
#                                   COMPLETE closes only after a full (or light) audit:
#                                   AUDIT_CLOSE_REFUSED:<N>:complete_needs_full_audit, and the next
#                                   audit-context is full. --closeout-file: posted before the close.
#                                   --expect-run manual-<UTC yyyymmddThhmm>: an audit the founder asked
#                                   for. A later audit at a newer origin commit replaces an INCOMPLETE
#                                   of the same run; a COMPLETE is never replaced.
#                                   Close out the epic audit of the epic's last owner run on this
#                                   host (found here; refused while a run of it is not ended or its
#                                   lease is held, or when the last run did not end in REPORT).
#                                   COMPLETE: item Done, then close the epic if open, marker comment.
#                                   INCOMPLETE: item Blocked, block comment naming the run, marker +
#                                   the gap lines of --gaps-file. Comments are REST; the marker is
#                                   last; with the marker there, no status is written again. Repeat
#                                   safe. One line per step, last AUDIT_CLOSED:<N>:
#                                   <verdict>:run=<id> (or AUDIT_CLOSED_ALREADY: nothing new),
#                                   AUDIT_CLOSE_FAILED:<N>:<step>:<why> (exit 1, 75 rate limited),
#                                   AUDIT_CLOSE_REFUSED:... (exit 2 usage, 3). Records a step only
#                                   in an open cycle, so it needs no cycle-end. See audit_close.py.
#                                   COMPLETE is refused while a held question of the epic is open
#                                   (neither a canon decision nor a Reeve-written epic body line
#                                   `Settled held question: <file>` names its held/ file):
#                                   AUDIT_CLOSE_REFUSED:<N>:held_open.
#                                   COMPLETE is also refused while a finding to repair is open (a PASS review of
#                                   a merged slice PR of the epic listed it under `### Findings to repair`;
#                                   ids `<PR>-<8 hex>`; canon 2026-12-23-only-findings-that-can-hurt-stop-a-merge): every id must be named in --repaired
#                                   (read again at close, joined with the audit-context record):
#                                   AUDIT_CLOSE_REFUSED:<N>:repair_open (<ids>) | :repair_unknown (<why>).
#                                   --listed: a finding that is only about words and is not repaired:
#                                   its review says `Can hurt: no` and a line of the notes folder's
#                                   areas/shared/memory/wording-points.md names its id, epic and file;
#                                   else :listed_unknown_id | :listed_can_hurt | :listed_not_on_list
#                                   (<ids>) | :listed_unreadable (<why>). The id in the line is the gate's
#                                   `<PR>-<8 hex>`, not `<PR>-R1`. The closeout names it as open.
#   audit-context <N> [--run manual-<UTC>]  What the epic audit reads (epic_audit.py context): the last owner
#                                   run's owner-done.md, the judge verdicts of the epic in the notes
#                                   folder, the previous audit marker (verdict, scope, base) and its
#                                   gaps, fenced with a nonce, written to
#                                   .pipeline-scratch/audit/context-<N>.md. Last line
#                                   AUDIT_CONTEXT:<N>:<file>:run=<id|none>:since=<sha|none>:prev=<run|none>:
#                                   verdicts=<n>:done=<yes|no>:...:held=<n|unknown>:repair=<n|unknown> (open held questions,
#                                   listed in the file; any means INCOMPLETE; unknown: AUDIT_CONTEXT_NOTE:<N>:held_unknown:<why>
#                                   comes before it; the same for AUDIT_CONTEXT_NOTE:<N>:repair_unknown:<why>;
#                                   AUDIT_CONTEXT_NOTE:<N>:listed:<ids> = the ones on the wording list, no gap;
#                                   repair = the findings to repair, listed in the file; another unrepaired one means
#                                   INCOMPLETE, unknown means no COMPLETE and no fix run);
#                                   AUDIT_CONTEXT_FAILED:<N>:comments_read
#                                   (exit 1); the audit mode is light (a fix issue, one merged slice),
#                                   incremental (the previous audit was INCOMPLETE with a base that
#                                   origin main descends from), else full (`:mode=<m>:why=<reason>`).
#                                   Records the mode and origin commit for audit-close (cache dir,
#                                   audit-context/epic-<N>.json); fetches, else read-only.
#   repair-note <N> <PR> [--area <area>]  Write the findings to repair of merged slice PR <PR> of epic <N> as a note
#                                   for the owner: <notes folder>/areas/<area>/epics/<N>/orc-repair-<PR>.md
#                                   (the one area with an epic folder, else --area), after the owner-note
#                                   header (author orc). The items are review text, fenced as data in
#                                   the note. The reviews are read as audit-context reads them (every
#                                   trusted PASS, strict lines); the same findings are not written
#                                   twice. More than 12 KiB: more notes, orc-repair-<PR>-2.md and so on,
#                                   one output line each. Then orc runs `wake <RUN_ID> --slice <S>
#                                   --note-file <that path>` for each. REPAIR_NOTE:<N>:<PR>:<path>:items=<k> | REPAIR_NOTE_EXISTS:...
#                                   | REPAIR_NOTE_NONE:<N>:<PR> (no heading) | REPAIR_NOTE_UNKNOWN:<N>:<PR>:<why>
#                                   (exit 1: unreadable or unparsable, never none) | REPAIR_NOTE_REFUSED:<why>
#                                   (exit 2 usage, 3: not_a_merged_slice, ambiguous_area, no_epic_folder,
#                                   memory_dir_unusable, note_not_plain, note_too_large).
#   audit-diff <sha>                The files changed from <sha> (exactly 40 hex, a commit, an
#                                   ancestor of origin/main) to origin/main, then AUDIT_DIFF:<n>;
#                                   git runs with fixed arguments. AUDIT_DIFF_REFUSED:<why> (exit 3).
#   adr-publish-sweep               Publish the ADR issues Reeve filed (README "ADR publish"). Reads the
#                                   open issues by cfg-reeve[bot] (type Bot) with label `internal`
#                                   (REST, pages of 100, at most 20); keeps those whose only label is
#                                   `internal` and that the preflight holds as adr_publish_issue (held
#                                   with other labels: ADR_PUBLISH_SKIPPED:<N>:labels <names>). For
#                                   each: a PR from cfg-is:adr/issue-<N> (any state) or that branch ->
#                                   ADR_PUBLISH_EXISTS:<N>:pr:<pr>:<open|closed|merged>:<url> or
#                                   ADR_PUBLISH_EXISTS:<N>:branch_no_pr:adr/issue-<N>. Else the read-only
#                                   checks of adr_publish.py (issue_block, check_develop_target; no
#                                   clone); a refusal there -> ADR_PUBLISH_REFUSED:<N>:<reason> <detail>
#                                   and takes no run (a crash: ADR_PUBLISH_ERROR:<N>:check_crashed
#                                   <type>). Else one
#                                   run of adr_publish.py <N> -> ADR_PUBLISHED:<N>:<url>,
#                                   ADR_PUBLISH_EXISTS:<N>:<what> (no run spent),
#                                   ADR_PUBLISH_REFUSED:<N>:<reason> <detail>,
#                                   ADR_PUBLISH_REFUSED:<N>:no_result exit_<rc> <last stderr line> or
#                                   ADR_PUBLISH_ERROR:<N>:timeout <s>s (process group killed). A refusal
#                                   does not stop the others. At most 3 runs per sweep; the rest:
#                                   ADR_PUBLISH_DEFERRED:<N>:cap_3. A failed read for one issue:
#                                   ADR_PUBLISH_ERROR:<N>:pr_read_failed|branch_read_failed.
#                                   Last line ADR_PUBLISH_SWEEP:none or
#                                   ADR_PUBLISH_SWEEP:done:published=<n>:exists=<n>:refused=<n>:
#                                   deferred=<n>:error=<n> (exit 0); ADR_PUBLISH_SWEEP_NOTE:list_truncated
#                                   before it when 20 full pages were read. ADR_PUBLISH_SWEEP_ABORTED:
#                                   rate_limited (exit 75) at the first rate-limit answer (a gh read, or
#                                   a gh/git failure inside a check or a publish); ADR_PUBLISH_SWEEP_FAILED:
#                                   list_read or :config (an import failed) (exit 1);
#                                   ADR_PUBLISH_SWEEP_REFUSED:autonomous
#                                   (exit 3) when CFGMS_AUTONOMOUS is set (not empty/0/false/no)
#   sync                            Fast-forward local base-branch checkout (keeps cron scripts current)
#   notes-sync                      Commit and push the shared notes folder: one `memory-sync.py once`.
#                                   Folder CFGMS_MEMORY_DIR (default as for dispatch --epic), git dir
#                                   CFGMS_MEMORY_GIT_DIR (default ~/.local/state/cfgms/memory-git).
#                                   Last line: NOTES_SYNC_OK / NOTES_SYNC_ATTENTION
#                                   :committed=<n>:unpushed=<n>:behind=<n>:alerts=<n>:refused=<n>:pending=<n>
#                                   [:pending_calls=<n>][:fetch=failed]
#                                   (exit 0), NOTES_SYNC_SKIPPED (exit 0), NOTES_SYNC_REFUSED:not_detached
#                                   (exit 3; run notes-setup), NOTES_SYNC_FAILED:exit_<rc> or
#                                   :timeout_<secs>s (exit 1; CFGMS_NOTES_SYNC_TIMEOUT_SECS, default 300)
#   notes-setup [--allow-removals]  One time on a host: make the git dir of the notes folder from a new
#                                   clone of CFGMS_MEMORY_REMOTE (default
#                                   https://github.com/cfg-is/cfgms-memory.git). A .git in the folder is
#                                   never read: it is moved away. If the remote's main has files that
#                                   the folder lacks, it refuses (the first notes-sync would remove
#                                   them): NOTES_SETUP_REFUSED:folder_lacks_remote_files; --allow-removals
#                                   skips that check. NOTES_SETUP_OK (exit 0),
#                                   NOTES_SETUP_REFUSED:<reason> (exit 3), NOTES_SETUP_FAILED:<step> (exit 1)
#   preflight                       Run preflight (writes ~/.cache/cfgms-po/preflight.json, prints summary)
#   state [jq_filter]               Read cached preflight and apply optional jq filter
#   cycle-start [MODE]              Open a per-cycle manifest (Issue #3053). MODE is a free label
#                                   that is stored in the manifest (cron, cycle, pipeline, orc;
#                                   default cron); every other subcommand
#                                   below auto-records a step into it -- with its work/no-op/error
#                                   outcome -- until cycle-end closes it
#   cycle-end                       Close the current cycle: correlate measured cost per step via
#                                   token_report.py, record the nested agents spawned with their
#                                   roles, fold in this cycle's dispatch-ledger launches
#   cycle-report [N]                Average cost per cycle step across the last N completed cycles

set -euo pipefail

REPO="cfg-is/cfgms"
DISPATCH="${CFGMS_TEST_DISPATCH:-$(dirname "$0")/agent-dispatch.sh}"

# Reuse helpers and config from agent-dispatch.sh: the image build-inputs
# hash, branch validation, PR story-link resolution, the ledger/cycle lock
# helper and REPO_ROOT. Sourcing (not shelling out) is required to reach those
# function definitions. agent-dispatch.sh guards its own command dispatch
# behind a BASH_SOURCE[0]==$0 check, so sourcing it only defines functions/vars
# and does not execute its case statement against our args. Deliberately
# sources the REAL file, not "$DISPATCH": tests set CFGMS_TEST_DISPATCH to a
# throwaway mock with no such guard, and sourcing that would run the mock's
# case statement against po-act.sh's own args instead. Source BEFORE setting
# WORKTREE_BASE below so this script's own value (not agent-dispatch.sh's) wins.
# shellcheck source=agent-dispatch.sh
source "$(dirname "$0")/agent-dispatch.sh"
# The PR validator gate (validator_gate_live; scripts/fsm/DESIGN.md §7.1).
# shellcheck source=lib/validator-gate.sh
source "$(dirname "$0")/lib/validator-gate.sh"
# Count this helper's gh commands in the host usage log (host only; #172).
# agent-dispatch.sh activates only when it runs directly, so sourcing it above
# does not make it the root of po-act.sh's own commands.
# shellcheck source=lib/gh-usage.sh
_gh_usage_lib="$(dirname "$0")/lib/gh-usage.sh"
if [[ -f "$_gh_usage_lib" ]]; then source "$_gh_usage_lib" po-act; fi

WORKTREE_BASE="${CFGMS_TEST_WORKTREE_BASE:-}"
if [[ -z "$WORKTREE_BASE" ]]; then
  WORKTREE_BASE="$(cd "$(dirname "$0")/../../.." && pwd)/../worktrees"
  WORKTREE_BASE="$(cd "$WORKTREE_BASE" 2>/dev/null && pwd || echo "/home/jrdn/git/cfg.is/worktrees")"
fi
PREFLIGHT="$(dirname "$0")/po-cycle-preflight.py"

# _host_clone_dir <canon|memory>
#   The host clone of cfgms-canon or cfgms-memory, for an epic run (canon is
#   mounted read-only, memory read-write) and for notes-sync. CFGMS_CANON_DIR
#   / CFGMS_MEMORY_DIR when set; else the folder next to the cfgms checkout,
#   <checkout>/../cfgms-<name> (the layout reeve-launch.sh uses). Prints the
#   path; the caller checks that it is a directory. A cfgms checkout that is
#   a git worktree in another place has no such folder next to it: set the
#   variables there.
_host_clone_dir() {
  local name="$1" explicit="" parent
  case "$name" in
    canon)  explicit="${CFGMS_CANON_DIR:-}" ;;
    memory) explicit="${CFGMS_MEMORY_DIR:-}" ;;
    *) return 2 ;;
  esac
  if [[ -n "$explicit" ]]; then
    printf '%s\n' "$explicit"
    return 0
  fi
  parent="$(cd "${REPO_ROOT}/.." 2>/dev/null && pwd)" || parent="${REPO_ROOT}/.."
  printf '%s/cfgms-%s\n' "$parent" "$name"
}

# _path_inside <path> <dir>: true when <path> is <dir> or below it (real
# paths; neither has to exist).
_path_inside() {
  local c d
  c="$(realpath -m -- "$1" 2>/dev/null)" || return 1
  d="$(realpath -m -- "$2" 2>/dev/null)" || return 1
  [[ "$c" == "$d" || "$c" == "${d%/}"/* ]]
}

# _notes_paths: the notes folder, its git directory (never inside the folder,
# never mounted into a container), the state directory of memory-sync.py and
# the time limit of one git or memory-sync.py call. For notes-sync and
# notes-setup.
_notes_paths() {
  notes_dir="$(_host_clone_dir memory)"
  notes_git="${CFGMS_MEMORY_GIT_DIR:-${HOME}/.local/state/cfgms/memory-git}"
  notes_state="${CFGMS_MEMORY_STATE_DIR:-${HOME}/.local/state/cfgms/memory-sync}"
  notes_timeout="${CFGMS_NOTES_SYNC_TIMEOUT_SECS:-300}"
  [[ "$notes_timeout" =~ ^[1-9][0-9]*$ ]] || notes_timeout=300
}

# _notes_host_git <git args...>: git on the notes git directory with the
# host's config (the login for the remote), under the time limit. It reads
# the git directory only, never the folder that agents write.
_notes_host_git() {
  env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE GIT_TERMINAL_PROMPT=0 \
    timeout -k 5 "$notes_timeout" git -c core.hooksPath=/dev/null --git-dir "$notes_git" "$@"
}

# CFGMS_TEST_PROJECT_QUEUE: same test-hook shape as CFGMS_TEST_DISPATCH /
# CFGMS_TEST_PIPELINE_HELPER -- lets hermetic tests stand in for the real
# script (gh-backed, no test hooks of its own) rather than hitting GitHub.
PROJECT_QUEUE="${CFGMS_TEST_PROJECT_QUEUE:-$(cd "$(dirname "$0")/../../.." && pwd)/.claude/tooling/scripts/project-queue.sh}"
PIPELINE_HELPER="${CFGMS_TEST_PIPELINE_HELPER:-$(cd "$(dirname "$0")/../../.." && pwd)/.claude/tooling/scripts/pipeline-helper.sh}"

# Trusted-gate mode (Issue #5386). When this script runs from the harness copy
# mounted in the review container, every helper must resolve under that root.
# A missing one refuses the gate; nothing falls back to the PR checkout in
# /workspace. CFGMS_TRUSTED_ROOT exists so a test can reproduce the layout.
# _private_marker_refuse <verb> <text> — free text that po-act.sh posts to a
# public issue or PR must not hold the private-security-draft marker. Run it
# before any write. Refuses (rc 1) on a match and when the check cannot run
# (fail closed). The text is read on stdin and never printed. The one
# pattern is in lib/private-marker.py.
_private_marker_refuse() {
  local verb="$1" text="$2" rc=0
  printf '%s' "$text" | python3 -I "$(cd "$(dirname "$0")" && pwd)/lib/private-marker.py" check - >/dev/null 2>&1 || rc=$?
  case "$rc" in
    0) return 0 ;;
    3) echo "ERROR: ${verb} refused — the text has the private-security-draft marker, so it must not become public. Nothing was written. To name the marker in public text, write private-security-draft without the comment signs." >&2
       return 1 ;;
    *) echo "ERROR: ${verb} refused — the text could not be checked for the private-security-draft marker (fail closed). Nothing was written." >&2
       return 1 ;;
  esac
}

_po_root="$(cd "$(dirname "$0")/../../.." && pwd)"
if [[ "$_po_root" == "${CFGMS_TRUSTED_ROOT:-/opt/cfgms-trusted}" ]]; then
  DISPATCH="${_po_root}/.claude/tooling/scripts/agent-dispatch.sh"
  PREFLIGHT="${_po_root}/.claude/tooling/scripts/po-cycle-preflight.py"
  PROJECT_QUEUE="${_po_root}/.claude/tooling/scripts/project-queue.sh"
  PIPELINE_HELPER="${_po_root}/.claude/tooling/scripts/pipeline-helper.sh"
  for _po_helper in "$DISPATCH" "$PREFLIGHT" "$PROJECT_QUEUE" "$PIPELINE_HELPER"; do
    if [[ ! -r "$_po_helper" ]]; then
      echo "TRUSTED_GATE_REFUSED:helper_missing_$(basename "$_po_helper")"
      exit 3
    fi
  done
fi

# Default lease TTLs (seconds). A held lease past its TTL is reclaimable by any
# host — the backstop for a host that died holding it. Sized well above the
# normal operation duration so a live op is never reclaimed out from under it.
# TTLs must exceed the longest realistic container runtime, or a lease expires
# under live work and the interlock disappears. Measured 2026-07-19: dev
# containers past 3h, a fix container at 2h35m against the old 1h PR TTL. The
# liveness guard in `pipeline-helper.sh lease-gc` covers pr-* keys; these
# headroom values cover story-* keys, which cannot be mapped to a container.
LEASE_TTL_STORY="${CFGMS_LEASE_TTL_STORY:-21600}"  # dev container: long stories (6h)
LEASE_TTL_PR="${CFGMS_LEASE_TTL_PR:-21600}"        # review/fix/resolve container (6h)

# Cache path (matches po-cycle-preflight.py defaults). No /tmp writes.
if [ -n "${PO_CACHE_DIR:-}" ]; then
  CACHE_DIR="$PO_CACHE_DIR"
elif [ -n "${XDG_CACHE_HOME:-}" ]; then
  CACHE_DIR="$XDG_CACHE_HOME/cfgms-po"
else
  CACHE_DIR="$HOME/.cache/cfgms-po"
fi
CACHE_FILE="$CACHE_DIR/preflight.json"

# ── Per-cycle step manifest (Issue #3053) ───────────────────────────────────
# A cron cycle is one long-running agent session, so token_report.py attributes
# its entire cost to a single segment -- what the Tech Lead pass costs versus
# the pin sweep versus acceptance review is not derivable at any effort,
# because nothing marks where one step ends and the next begins.
#
# Design decision (flagged in the issue as needing to be settled before
# coding): who emits step boundaries. Not the agent -- self-reporting is not a
# substitute (measured 2026-07-25: a cycle's own summary put its nested agents
# at ~302K tokens; the reporter measured 9,502,304 billed tokens for the same
# transcripts, a 31.5x understatement — agents see their own context and
# output but not cache-read traffic, ~95% of the bill; the same failure mode
# would make self-marked step boundaries unreliable). Instead this script
# marks them deterministically: cycle-start opens a manifest, every other
# subcommand below appends a step record to it as a side effect of running
# (near the bottom of this file, right after argument parsing), and cycle-end
# closes it and correlates MEASURED cost per step via token_report.py. A step
# with no matching subcommand call (pure agent reasoning, e.g. "which of 5
# eligible PRs to review first") has no boundary of its own and folds into
# whichever step ran next -- imprecise but honest, and still strictly more
# attributable than one undifferentiated whole-cycle bucket.
#
# Lives beside CACHE_DIR (durable, survives session-transcript retention —
# distinct from AGENT_LEDGER_DIR/AGENT_SESSIONS_BASE, never pruned by either).
CYCLE_DIR="${CFGMS_CYCLE_DIR:-${CACHE_DIR}/cycles}"

# The open-cycle pointer is PER SESSION, not per host.
#
# It used to be a single "${CYCLE_DIR}/current". More than one PO session runs
# on a host routinely -- an orchestrator cycle alongside a long-lived
# interactive session (once the `cfg-agent-live-po` container), or two cycles the founder starts back to back
# -- and one pointer cannot name two open cycles. Observed 2026-09-05: cycle B
# started 83s after cycle A, overwrote the pointer, absorbed A's remaining
# steps into B's manifest, and then B's cycle-end `rm -f`'d the pointer, so A's
# cycle-end reported CYCLE_END_SKIPPED:no_open_cycle. Both manifests survived
# but the cost of one cycle was split across two records, which is exactly the
# self-reporting-free attribution the manifest exists to provide.
#
# Locking the write would not have helped: the writes were not torn, they were
# both correct and the second legitimately replaced the first. The fix is to
# stop sharing the slot. CLAUDE_CODE_SESSION_ID is set by the harness for every
# command an agent invokes, so each PO session gets its own pointer file and
# concurrent cycles no longer see each other.
#
# Sessions without that variable (a human running po-act.sh from a plain shell)
# all share the "unknown" slot -- no worse than the previous behaviour, and the
# case that motivated this is agent sessions, which always have one.
# Sessions do NOT separate an orchestrator from the subagents it spawns
# (Issue #4094). A nested `Agent` runs inside the same CLI process and inherits
# the parent's whole environment verbatim -- measured 2026-09-17: a probe
# subagent reported byte-identical CLAUDE_CODE_SESSION_ID, CLAUDE_PID,
# CLAUDE_CODE_MESSAGING_TOKEN and every other CLAUDE_* variable, and its shell
# is a child of the same `claude` pid. There is therefore NO ambient identity a
# shell can read that tells "the cycle's owner" apart from "a subagent it
# spawned", which is why the two guards below are structural rather than
# identity checks:
#
#   1. The pointer is a STACK, not a slot. cycle-start pushes, cycle-end pops
#      the top entry only. A nested cycle opened inside an outer one closes
#      itself and restores the outer cycle as current, instead of clearing it.
#   2. Closing is REVERSIBLE. A step recorded shortly after a close reopens
#      that manifest (clears `end`, bumps `reopened`) so the record cannot be
#      truncated mid-cycle; the last cycle-end wins and correlates the whole
#      span. This is the guarantee -- a manifest cannot silently lose steps --
#      and it holds no matter which context called cycle-end.
#
# Observed 2026-09-16: cycle-20260916T140847Z-326991 was closed at 14:15:46Z
# while its orchestrator was still working. Three further steps (a preflight,
# the dispatch of story #4093 and a log on epic #4085) and the cycle's nested
# agents never reached the record, and the orchestrator's own cycle-end at
# ~14:19Z reported CYCLE_END_SKIPPED:no_open_cycle. cycle-report averages over
# these manifests, so a truncated one skews the baseline down with no signal.
CYCLE_SESSION_SLUG="$(printf '%s' "${CLAUDE_CODE_SESSION_ID:-unknown}" | tr -c 'A-Za-z0-9_-' '_' | cut -c1-64)"
CYCLE_CURRENT_PTR="${CYCLE_DIR}/current.${CYCLE_SESSION_SLUG}"
# Pre-split pointer. Read as a fallback so a cycle opened by an older revision
# of this script still closes cleanly; never written.
CYCLE_LEGACY_PTR="${CYCLE_DIR}/current"
# Most recently closed cycle for this session, as "<cycle_id> <epoch>". Only a
# step arriving within CYCLE_REOPEN_WINDOW_SEC of that close may reopen it --
# the window bounds guard 2 so a stray subcommand hours later cannot resurrect
# a long-finished cycle. Sized above a cycle's own wall-clock length so a
# premature close anywhere inside a running cycle is always recoverable.
CYCLE_CLOSED_PTR="${CYCLE_DIR}/closed.${CYCLE_SESSION_SLUG}"
CYCLE_REOPEN_WINDOW_SEC="${CFGMS_CYCLE_REOPEN_WINDOW_SEC:-1800}"

# _cycle_stack_top
# Prints the innermost open cycle id for this session -- the last line of the
# stack -- falling back to the pre-split single-id pointer. Empty when none.
_cycle_stack_top() {
  local ptr cycle_id=""
  for ptr in "$CYCLE_CURRENT_PTR" "$CYCLE_LEGACY_PTR"; do
    [[ -f "$ptr" ]] || continue
    cycle_id=$(grep -v '^[[:space:]]*$' "$ptr" 2>/dev/null | tail -1) || cycle_id=""
    [[ -n "$cycle_id" ]] && break
  done
  printf '%s' "$cycle_id"
}

# _cycle_manifest_path [cycle_id]
# Prints the manifest path for the given (or innermost open) cycle. Empty
# output means no cycle is open -- callers must treat that as a silent no-op,
# never an error: a human running a one-off `po-act.sh enqueue` outside a
# cycle must not fail just because no cycle-start ever ran.
_cycle_manifest_path() {
  local cycle_id="${1:-}"
  [[ -n "$cycle_id" ]] || cycle_id="$(_cycle_stack_top)"
  [[ -n "$cycle_id" ]] || return 0
  echo "${CYCLE_DIR}/${cycle_id}.json"
}

# _cycle_step_manifest_path <subcommand>
# The manifest a STEP should be recorded into: the innermost open cycle, or --
# when nothing is open -- this session's most recently closed cycle if it was
# closed less than CYCLE_REOPEN_WINDOW_SEC ago. Guard 2 above: a step after a
# premature close belongs to that cycle, so it reopens the record rather than
# vanishing. Re-pushes the id so the rest of the cycle records normally and the
# eventual owner's cycle-end pops it. Never used by cycle-end itself, which
# must not resurrect a cycle just to close it again.
#
# `cycle-report` is excluded from the reopen path: reading the cycle records is
# its whole purpose, so letting it resurrect the cycle it is reporting on is
# self-referential -- it would drop the just-closed cycle back out of its own
# average. It still records a step normally while a cycle is genuinely open.
_cycle_step_manifest_path() {
  local subcommand="${1:-}"
  local manifest closed_id closed_at now
  manifest="$(_cycle_manifest_path)"
  if [[ -n "$manifest" ]]; then
    printf '%s' "$manifest"
    return 0
  fi
  [[ "$subcommand" != "cycle-report" ]] || return 0
  # audit-close runs in the main session after the cycle that listed the
  # epic has ended (orc.md "Epic audit"); it must not reopen that cycle.
  # audit-context runs there too, before the audit.
  [[ "$subcommand" != "audit-close" && "$subcommand" != "audit-context" && "$subcommand" != "audit-diff" ]] || return 0
  [[ -f "$CYCLE_CLOSED_PTR" ]] || return 0
  read -r closed_id closed_at < "$CYCLE_CLOSED_PTR" 2>/dev/null || return 0
  [[ -n "$closed_id" ]] && [[ "$closed_at" =~ ^[0-9]+$ ]] || return 0
  [[ -f "${CYCLE_DIR}/${closed_id}.json" ]] || return 0
  now="$(date +%s 2>/dev/null)" || return 0
  (( now - closed_at < CYCLE_REOPEN_WINDOW_SEC )) || return 0
  _cycle_push_ptr "$closed_id"
  rm -f "$CYCLE_CLOSED_PTR"
  printf '%s' "${CYCLE_DIR}/${closed_id}.json"
}

# _cycle_push_ptr <cycle_id>
# Pushes a cycle onto this session's open-cycle stack atomically. rename(2)
# within one directory is atomic, so a concurrent reader sees either the old
# stack or the new one, never a partial write.
_cycle_push_ptr() {
  local cycle_id="$1" tmp
  tmp="$(mktemp "${CYCLE_CURRENT_PTR}.XXXXXX" 2>/dev/null)" || return 0
  [[ -f "$CYCLE_CURRENT_PTR" ]] && cat "$CYCLE_CURRENT_PTR" >> "$tmp" 2>/dev/null
  printf '%s\n' "$cycle_id" >> "$tmp"
  mv -f "$tmp" "$CYCLE_CURRENT_PTR" 2>/dev/null || rm -f "$tmp"
}

# _cycle_pop_ptr <cycle_id>
# Pops the named cycle off this session's stack, leaving any outer cycle open
# and current, and records it as this session's most recently closed cycle so
# a late step can reopen it. The legacy single-id pointer is removed only when
# it still names the cycle being closed -- never another session's open cycle.
_cycle_pop_ptr() {
  local cycle_id="$1" tmp
  if [[ -f "$CYCLE_CURRENT_PTR" ]] && tmp="$(mktemp "${CYCLE_CURRENT_PTR}.XXXXXX" 2>/dev/null)"; then
    # Drop the LAST occurrence only: an outer cycle with the same id would be
    # a duplicate push, and popping both would strand it.
    grep -v '^[[:space:]]*$' "$CYCLE_CURRENT_PTR" 2>/dev/null \
      | awk -v id="$cycle_id" '{ lines[NR] = $0; if ($0 == id) last = NR } END { for (i = 1; i <= NR; i++) if (i != last) print lines[i] }' \
      > "$tmp" 2>/dev/null
    if [[ -s "$tmp" ]]; then
      mv -f "$tmp" "$CYCLE_CURRENT_PTR" 2>/dev/null || rm -f "$tmp"
    else
      rm -f "$tmp" "$CYCLE_CURRENT_PTR"
    fi
  fi
  if [[ -f "$CYCLE_LEGACY_PTR" ]] && [[ "$(cat "$CYCLE_LEGACY_PTR" 2>/dev/null)" == "$cycle_id" ]]; then
    rm -f "$CYCLE_LEGACY_PTR"
  fi
  printf '%s %s\n' "$cycle_id" "$(date +%s 2>/dev/null || echo 0)" > "$CYCLE_CLOSED_PTR" 2>/dev/null || true
}

# _cycle_append_step <subcommand> [args...]
# Best-effort, lock-guarded read-modify-write onto the open cycle's manifest
# steps[]. Silent no-op with no cycle open. Never blocks or fails the caller.
#
# The record opens with outcome="incomplete" -- the honest state for a step
# whose process is killed before it can classify itself (AC4: a cycle that
# fails partway still describes how far it got) -- and _cycle_finalize_step
# below rewrites it to work / no-op / error once the subcommand returns.
# Exports the manifest path and the record's index so the finalizer updates
# THIS step rather than guessing at the last one (a concurrent po-act.sh call
# from another shell can append in between).
CYCLE_STEP_MANIFEST=""
CYCLE_STEP_INDEX=""
CYCLE_STEP_OUTFILE=""
CYCLE_STEP_TEE_PID=""
_cycle_append_step() {
  local subcommand="$1"; shift
  local manifest idx
  manifest=$(_cycle_step_manifest_path "$subcommand") || return 0
  [[ -n "$manifest" ]] && [[ -f "$manifest" ]] || return 0
  local _step_args="$*"
  # stderr silenced by _cfgms_locked_do itself (best-effort recording never
  # speaks over a subcommand); only stdout (the printed index) is captured.
  idx=$(_cfgms_locked_do "${manifest}.lock" 2 _cycle_append_step__record) || idx=""
  [[ "$idx" =~ ^[0-9]+$ ]] || return 0
  CYCLE_STEP_MANIFEST="$manifest"
  CYCLE_STEP_INDEX="$idx"
}
_cycle_append_step__record() {
  python3 - "$manifest" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$subcommand" "$_step_args" <<'PYEOF'
import json, sys
path, ts, subcommand, args = sys.argv[1:5]
try:
    with open(path) as f:
        manifest = json.load(f)
except Exception:
    sys.exit(0)
# A step arriving after `end` was set means the cycle was closed prematurely --
# by a nested subagent, or by a caller that ran cycle-end and kept working
# (Issue #4094). Reopen rather than drop the step: a truncated manifest looks
# complete and silently under-reports, which is the failure this guards.
if manifest.get("end") is not None:
    manifest["end"] = None
    manifest["reopened"] = (manifest.get("reopened") or 0) + 1
steps = manifest.setdefault("steps", [])
steps.append({
    "ts": ts, "subcommand": subcommand, "args": args,
    "outcome": "incomplete", "exit_code": None, "result": None,
})
with open(path, "w") as f:
    json.dump(manifest, f, indent=2)
print(len(steps) - 1)
PYEOF
}

# _cycle_arm_step_outcome
# Arms per-step work-or-no-op outcome recording (AC1) for the step
# _cycle_append_step just opened. The invocation ARGS alone cannot answer "did
# this step do work": a `dispatch` deferred on capacity, a lease found HELD, an
# `enqueue` refused and a real launch are the same invocation shape and differ
# only in the verdict the subcommand prints. Those verdicts are this script's
# own marker convention (DISPATCHED:/DISPATCH_SKIPPED:/CLAIM_LOST:/ENQUEUED:
# ...), so the outcome is classified from the subcommand's REAL stdout and exit
# status -- measured the same way step cost is, never self-declared.
#
# stdout is tee'd rather than buffered, so the caller still sees output as it
# is produced; the copy is what the finalizer classifies. fd 210 holds the real
# stdout (kept well clear of the 201/202 lock fds and of any fd the sourced
# agent-dispatch.sh uses).
_cycle_arm_step_outcome() {
  [[ -n "$CYCLE_STEP_INDEX" ]] && [[ -n "$CYCLE_STEP_MANIFEST" ]] || return 0
  command -v tee >/dev/null 2>&1 || return 0
  CYCLE_STEP_OUTFILE="${CYCLE_STEP_MANIFEST}.step-${CYCLE_STEP_INDEX}.$$.out"
  : >"$CYCLE_STEP_OUTFILE" 2>/dev/null || { CYCLE_STEP_OUTFILE=""; return 0; }
  exec 210>&1
  exec 1> >(tee "$CYCLE_STEP_OUTFILE" >&210)
  CYCLE_STEP_TEE_PID="$!"
  trap '_cycle_finalize_step "$?"' EXIT
}

# _cycle_finalize_step <exit_code>
# EXIT-trap half of the above: classifies the step's outcome and writes it back
# onto the step record. Never changes the caller's exit status or output.
_cycle_finalize_step() {
  local rc="${1:-0}" i=0
  trap - EXIT
  if [[ -n "$CYCLE_STEP_TEE_PID" ]]; then
    # Closing the tee pipe is what makes tee flush and exit, so restore the
    # real stdout FIRST, then wait for it -- bounded (~1s) rather than `wait`
    # so a subcommand that left a child holding the pipe can never hang a
    # cron cycle. Whatever tee has written by then is what gets classified.
    exec 1>&210 210>&-
    while kill -0 "$CYCLE_STEP_TEE_PID" 2>/dev/null && [[ "$i" -lt 10 ]]; do
      sleep 0.1
      i=$((i + 1))
    done
  fi
  _cfgms_locked_do "${CYCLE_STEP_MANIFEST}.lock" 2 _cycle_finalize_step__record >/dev/null 2>&1 || true
  [[ -n "$CYCLE_STEP_OUTFILE" ]] && rm -f "$CYCLE_STEP_OUTFILE"
  return 0
}
_cycle_finalize_step__record() {
    python3 - "$CYCLE_STEP_MANIFEST" "$CYCLE_STEP_INDEX" "$rc" "${CYCLE_STEP_OUTFILE:-}" <<'PYEOF'
import json, re, sys
path, idx_raw, rc_raw, out_path = sys.argv[1:5]

# This script's status markers, by what they mean about the step's outcome.
NOOP_HINTS = ("SKIP", "DEFER", "REFUS", "LOST", "ALREADY", "FULL")
ERROR_HINTS = ("FAIL", "ERROR", "ROLLED_BACK", "ATTENTION")
# A marker that counts what the step did: zero is "nothing to do".
NOOP_COUNT_RE = re.compile(r"^NOTES_SYNC_OK:committed=0(?::|$)")
# Paths that report "nothing to do" without a marker-shaped line.
NOOP_PLAIN = ("no_failing_jobs", "no_failing_runs", "No cycles recorded yet")
MARKER_RE = re.compile(r"^[A-Z][A-Z0-9_]*(?::|$)")

text = ""
if out_path:
    try:
        with open(out_path, errors="replace") as f:
            text = f.read()
    except OSError:
        text = ""

lines = [line.strip() for line in text.splitlines() if line.strip()]
# Last marker wins: each path's final marker is its verdict (e.g. dispatch
# prints RESOLVED_ITEM: then CLAIMED: then DISPATCHED:).
marker = ""
for line in lines:
    if MARKER_RE.match(line):
        marker = line
token = marker.split(":", 1)[0]

try:
    rc = int(rc_raw)
except ValueError:
    rc = 0

if rc != 0:
    outcome = "error"
elif token and any(hint in token for hint in NOOP_HINTS):
    outcome = "no-op"
elif token and any(hint in token for hint in ERROR_HINTS):
    outcome = "error"
elif NOOP_COUNT_RE.match(marker):
    outcome = "no-op"
elif any(line.startswith(plain) for plain in NOOP_PLAIN for line in lines):
    outcome = "no-op"
else:
    outcome = "work"

try:
    with open(path) as f:
        manifest = json.load(f)
    step = manifest["steps"][int(idx_raw)]
except Exception:
    sys.exit(0)
step["outcome"] = outcome
step["exit_code"] = rc
step["result"] = marker[:200] or None
with open(path, "w") as f:
    json.dump(manifest, f, indent=2)
PYEOF
}

# _cycle_append_lease <action> <key> <result>
# Same best-effort contract as _cycle_append_step, for AC1's "leases acquired
# and released" -- hooked into _acquire_lease/_release_lease below rather than
# every call site, since those two functions are the only path lease activity
# takes in this script.
_cycle_append_lease() {
  local action="$1" key="$2" result="$3"
  local manifest
  manifest=$(_cycle_manifest_path) || return 0
  [[ -n "$manifest" ]] && [[ -f "$manifest" ]] || return 0
  _cfgms_locked_do "${manifest}.lock" 2 _cycle_append_lease__record
}
_cycle_append_lease__record() {
  python3 - "$manifest" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$action" "$key" "$result" <<'PYEOF'
import json, sys
path, ts, action, key, result = sys.argv[1:6]
try:
    with open(path) as f:
        manifest = json.load(f)
except Exception:
    sys.exit(0)
manifest.setdefault("leases", []).append({"ts": ts, "action": action, "key": key, "result": result})
with open(path, "w") as f:
    json.dump(manifest, f, indent=2)
PYEOF
}

# ── Shared claim / routing helpers ──────────────────────────────────────────
# The pipeline can run `/orc` on MORE THAN ONE host concurrently, including
# homogeneous (e.g. multiple Linux) hosts. Cross-host mutual exclusion is provided
# by a distributed lease (an atomic git ref — see pipeline-helper.sh lease-*),
# acquired on the work unit BEFORE any side effect. The lease is the hard
# interlock; the Projects V2 status flip below is the human-readable dashboard
# signal layered on top (it is NOT relied on for concurrency — Projects V2 has no
# CAS, so the status flip alone is last-writer-wins).

# _acquire_lease <key> <ttl> <skip_label>
#   Try to claim <key>. On success (ACQUIRED/RECLAIMED) records it in LEASE_HELD
#   and returns 0. On contention (HELD) or error, prints a DISPATCH_SKIPPED line
#   tagged <skip_label> and returns 1 — the caller should exit 0 (clean skip).
#   A key that lease-acquire refuses (ACQUIRE_REFUSED: an item ID or a number
#   of the private range in it) prints DISPATCH_REFUSED and exits 3.
LEASE_HELD=""
_acquire_lease() {
  local key="$1" ttl="$2" label="$3" out
  out=$(bash "$PIPELINE_HELPER" lease-acquire "$key" "$ttl" 2>/dev/null || true)
  case "$out" in
    ACQUIRED:*|RECLAIMED:*) LEASE_HELD="$key"; _cycle_append_lease "acquire" "$key" "$out"; return 0 ;;
    HELD:*)  echo "DISPATCH_SKIPPED:${label}:lease_held (${out})"; _cycle_append_lease "acquire" "$key" "$out"; return 1 ;;
    ACQUIRE_REFUSED:*)
      # The key names an item or a number of the private range (a run made
      # before item leases were hashed). Not a skip: nothing takes it later.
      echo "DISPATCH_REFUSED:${label}:lease_key_refused (${out#ACQUIRE_REFUSED:}: a lease never names an item; start the work again)"
      _cycle_append_lease "acquire" "$key" "refused"; exit 3 ;;
    *)       echo "DISPATCH_SKIPPED:${label}:lease_error (${out:-no output})"; _cycle_append_lease "acquire" "$key" "${out:-error}"; return 1 ;;
  esac
}

# _release_lease [key]
#   Release the named key, or LEASE_HELD if no arg. Idempotent; never fails the
#   caller. Used on rollback paths where the container that would own the lease
#   never launched. (When a container DOES launch, it owns release — the host
#   must NOT release after a successful launch.)
_release_lease() {
  local key="${1:-$LEASE_HELD}"
  [ -n "$key" ] || return 0
  bash "$PIPELINE_HELPER" lease-release "$key" >/dev/null 2>&1 || true
  _cycle_append_lease "release" "$key" "released"
}

# _capacity_ok
#   Resource admission gate (delegates to agent-dispatch.sh capacity). Returns 0
#   when the host has room for another agent container; on no room, echoes the
#   CAPACITY_FULL line and returns 1. Bypass with CFGMS_AGENT_CAPACITY_GATE=off.
_capacity_ok() {
  [[ "${CFGMS_AGENT_CAPACITY_GATE:-on}" == "off" ]] && return 0
  local out
  out=$("$DISPATCH" capacity 2>/dev/null) && return 0
  echo "$out"
  return 1
}

# _capacity_owner_ok
#   The gate for a NEW epic owner. The owner needs its own launch slot. Once
#   one agent runs, the `launch` gate keeps the review reserve free
#   (agent-dispatch.sh _capacity_compute: reserve_applied when running >= 1),
#   also on a host that is idle now; the owner's validators (slice and PR)
#   and acceptance reviewers ask the `review` kind and share that reserve.
#   So the host must have raw_free_slots >= 1 + review_reserve
#   (`capacity --json`), and the launch limit must leave a place
#   (launch_slots >= 1, CFGMS_AGENT_LAUNCH_LIMIT). On too few, echoes the
#   numbers (and, when memory or CPU binds, the gate's memory_detail or
#   cpu_detail) and returns 1. The gate of other launches is not changed.
_capacity_owner_ok() {
  local out need
  [[ "${CFGMS_AGENT_CAPACITY_GATE:-on}" == "off" ]] && return 0
  out=$("$DISPATCH" capacity --json 2>/dev/null || true)
  if ! need=$(printf '%s' "$out" | python3 -c '
import json, sys
d = json.loads(sys.stdin.read() or "{}")
raw, res = d["raw_free_slots"], d["review_reserve"]
assert all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (raw, res))
need = 1 + res
binding = d.get("binding")
detail = d.get({"mem": "memory_detail", "cpu": "cpu_detail"}.get(binding, ""))
launch = d.get("launch_slots")
if raw >= need and isinstance(launch, int) and not isinstance(launch, bool) and launch < 1:
    print("launch_limit: running=%s limit=%s" % (d.get("running"), d.get("launch_limit")))
    sys.exit(1)
print(f"raw_free_slots={raw} need={need} (owner 1 + review reserve {res})"
      + (f" binding={binding} ({detail})" if isinstance(detail, str) and detail else ""))
sys.exit(0 if raw >= need else 1)' 2>/dev/null); then
    echo "${need:-capacity --json gave no raw_free_slots / review_reserve}"
    return 1
  fi
  return 0
}

# _memory_git_gate <label> <refuse prefix> <note prefix> <memory dir>
#   A `.git` entry at the top of an epic's memory folder (agents write that
#   folder, so the entry is never trusted). When the trusted git directory of
#   the notes is there (notes-setup done), the entry is moved into the
#   quarantine of notes-sync (`memory-sync.py quarantine-top-git`, a rename,
#   never followed) and the launch goes on, with a line
#   <note prefix>:<label>:memory_git_quarantined (<from> -> <to>). Returns 3,
#   with a <refuse prefix> line, when there is no trusted git directory
#   (memory_dir_has_git; the cure is notes-setup) or the entry cannot be
#   moved (memory_dir_git_not_movable), and always when the state directory
#   of notes-sync overlaps the memory folder (state_dir_in_folder). fsm/epic.py
#   runs the same helper in PREPARE and when it starts an owner container
#   again.
_memory_git_gate() {
  local label="$1" refuse="$2" note="$3" mem="$4" out rc=0
  _notes_paths
  # The state directory of notes-sync must not overlap the memory folder
  # (agents would write the host's records): refused with or without a .git.
  if _path_inside "$notes_state" "$mem" || _path_inside "$mem" "$notes_state"; then
    echo "${refuse}:${label}:state_dir_in_folder (state directory ${notes_state}, memory folder ${mem})"
    return 3
  fi
  [[ -e "${mem}/.git" || -L "${mem}/.git" ]] || return 0
  out=$(python3 "$(cd "$(dirname "$0")" && pwd)/memory-sync.py" quarantine-top-git \
        --git-dir "$notes_git" --work-tree "$mem" --state-dir "$notes_state" 2>/dev/null) || rc=$?
  case "$rc" in
    0)
      echo "${note}:${label}:memory_git_quarantined (${mem}/.git -> ${out#MOVED:})"
      return 0 ;;
    3)
      echo "${refuse}:${label}:memory_dir_has_git (${mem}/.git; no git directory of the notes at ${notes_git}; run: po-act.sh notes-setup)"
      return 3 ;;
    5)
      echo "${refuse}:${label}:state_dir_in_folder (state directory ${notes_state}, memory folder ${mem})"
      return 3 ;;
    *)
      echo "${refuse}:${label}:memory_dir_git_not_movable (${mem}/.git; remove it by hand)"
      return 3 ;;
  esac
}

# _mq_failed_runs_for_pr <pr>
#   Reads `gh run list --event merge_group --json
#   databaseId,headBranch,conclusion,workflowName` output on stdin and prints one
#   "<run_id>\t<workflow>" line per FAILED run belonging to this PR.
#
#   GitHub does not link a merge_group run back to its PR in any field. The only
#   connection is the branch it ran on, which the queue names
#   gh-readonly-queue/<base>/pr-<N>-<sha> -- so the PR number is matched out of
#   that, anchored, with the trailing dash required. Without the dash, pr-31 would
#   also match pr-3139's branch.
#   NOTE: the program is passed with `python3 -c`, not a heredoc. A heredoc IS
#   python's stdin, so `json.load(sys.stdin)` would read the program text instead
#   of the piped JSON and silently return nothing.
_mq_failed_runs_for_pr() {
  CFGMS_DIAG_PR="${1:?pr required}" python3 -c '
import json, os, re, sys
# Windows python defaults stdout to translate "\n" -> os.linesep ("\r\n"),
# corrupting the last field of every downstream `IFS=$"\t" read`/`tr` split
# (Issue #3686). Force real newlines regardless of platform.
sys.stdout.reconfigure(newline="\n")
pr = os.environ["CFGMS_DIAG_PR"]
try:
    runs = json.load(sys.stdin)
except Exception:
    sys.exit(0)
if not isinstance(runs, list):
    sys.exit(0)
pat = re.compile(r"^gh-readonly-queue/[^/]+/pr-%s-" % re.escape(pr))
for run in runs:
    if not isinstance(run, dict):
        continue
    if not pat.match(run.get("headBranch") or ""):
        continue
    if (run.get("conclusion") or "").strip().lower() != "failure":
        continue
    rid = run.get("databaseId")
    if rid is None:
        continue
    print("%s\t%s" % (rid, run.get("workflowName") or "?"))
'
}

# _failed_job_ids
#   Reads `gh api repos/<repo>/actions/runs/<id>/jobs` output on stdin and prints
#   the id of every job that concluded in failure. A merge-group run can carry
#   dozens of jobs where only one failed, so filtering here keeps the log fetch
#   below to the job that actually has the failure in it.
#   Same `-c` requirement as above: stdin carries the data, not the program.
_failed_job_ids() {
  python3 -c '
import json, sys
sys.stdout.reconfigure(newline="\n")
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
jobs = data.get("jobs") if isinstance(data, dict) else None
for job in jobs or []:
    if not isinstance(job, dict):
        continue
    if (job.get("conclusion") or "").strip().lower() == "failure":
        jid = job.get("id")
        if jid is not None:
            print(jid)
'
}

# _claim_item <item_id>
#   Re-read status; proceed only if still Ready; set it to In Progress. Prints
#   CLAIMED:<item> (rc 0) or CLAIM_LOST:<item> (rc 1). This is the dashboard-state
#   transition and a same-host overlap guard; cross-host safety comes from the
#   lease the caller already holds, NOT from this read-then-set.
#   With DISPATCH_RECOVER=1 (`dispatch --recover`) an item still In Progress is
#   claimed too: the caller has proved no unfinished run and no other holder of
#   the story lease exists, so the In Progress status is a stalled leftover.
_claim_item() {
  local item_id="$1" cur
  cur=$(bash "$PROJECT_QUEUE" get-item "$item_id" 2>/dev/null \
    | python3 -c "import json,sys
try: print(json.load(sys.stdin).get('status') or '')
except Exception: print('')" 2>/dev/null || echo "")
  if [[ "${DISPATCH_RECOVER:-0}" == "1" && "$cur" == "In Progress" ]]; then
    echo "RECOVERED:${item_id} (In Progress, no unfinished run, lease free)"
  elif [ "$cur" != "Ready" ]; then
    echo "CLAIM_LOST:${item_id} (status=${cur:-unknown})"
    return 1
  fi
  if ! bash "$PROJECT_QUEUE" update-field "$item_id" status "In Progress" >/dev/null 2>&1; then
    echo "CLAIM_LOST:${item_id} (status update failed)"
    return 1
  fi
  echo "CLAIMED:${item_id}"
  return 0
}

# _requires_env <item_id> [<issue_num>]
#   Resolve the story's required execution environment, reusing the preflight's
#   single-sourced detection (## Environment body section + needs-<env> labels).
#   Always prints one of: linux | windows | macos.
_requires_env() {
  local item_id="$1" issue="${2:-}" body labels_json="[]"
  body=$(bash "$PROJECT_QUEUE" get-item "$item_id" 2>/dev/null \
    | python3 -c "import json,sys
try: print(json.load(sys.stdin).get('body') or '')
except Exception: print('')" 2>/dev/null || echo "")
  if [ -n "$issue" ]; then
    labels_json=$(gh issue view "$issue" --repo "$REPO" --json labels --jq '.labels' 2>/dev/null || echo "[]")
  fi
  STORY_BODY="$body" STORY_LABELS="$labels_json" PF="$PREFLIGHT" python3 - <<'PY' 2>/dev/null || echo "linux"
import importlib.util, json, os
spec = importlib.util.spec_from_file_location("preflight", os.environ["PF"])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
try:
    labels = json.loads(os.environ.get("STORY_LABELS", "[]"))
except Exception:
    labels = []
print(m.detect_required_env(m.extract_section(os.environ.get("STORY_BODY", ""), "Environment"), labels))
PY
}

# _host_serves_env <env>
#   True if CFGMS_PO_HOST_CAPS (comma-separated, default "linux") includes <env>.
_host_serves_env() {
  local env caps
  env="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  caps=",$(printf '%s' "${CFGMS_PO_HOST_CAPS:-linux}" | tr -d ' ' | tr '[:upper:]' '[:lower:]'),"
  [[ "$caps" == *",${env},"* ]]
}

# ── FSM supervisor launch path (DESIGN.md §11) ─────────────────────────────
# dispatch / dispatch-fix / resolve-conflict (and `dispatch --branch`) have ONE
# launch path: scripts/fsm/supervisor.py, started detached. This script keeps
# the gates that must hold before a lease is taken (image staleness, capacity,
# Dependencies, author trust, an unfinished run on the same work), acquires
# the lease, hands it to the run (`--lease-handoff`), and waits until the run
# has launched its first agent (or passed its gates without one, as
# resolve-conflict does) or ended. From the handoff on, the run owns the lease
# and releases it on every terminal state.
FSM_DIR="$(cd "$(dirname "$0")" && pwd)/fsm"
FSM_SUPERVISOR="${CFGMS_TEST_FSM_SUPERVISOR:-${FSM_DIR}/supervisor.py}"
FSM_RUNINDEX="${FSM_DIR}/runindex.py"
FSM_RETRY="${FSM_DIR}/retry_rule.py"
FSM_WAKE="${FSM_DIR}/wake.py"
FSM_STOP="${FSM_DIR}/stop_request.py"
WORKKEY_PY="${FSM_DIR}/workkey.py"
PRIVATE_START="$(cd "$(dirname "$0")" && pwd)/private_start.py"

# _item_lease <prefix> <item_id> — the lease key of a start keyed by a project
# item: `<prefix>-x<hash of the item ID>` (fsm/workkey.py item_lease_key). A
# lease is a ref in the public repository, so it never holds the item ID;
# pipeline-helper.sh lease-acquire refuses one that does. Returns 1 when the
# key cannot be made (the caller refuses).
_item_lease() {
  local key
  key=$(python3 "$WORKKEY_PY" item-lease "$1" "$2" 2>/dev/null) || return 1
  [[ "$key" =~ ^[a-z][a-z0-9]*-x[a-z2-7]{16}$ ]] || return 1
  printf '%s\n' "$key"
}

# _legacy_lease_gate <prefix> <item_id> <label> <skip_token> <refuse_token>
#   Read before a start takes the hashed key of the work: the status of the
#   same lease under its old name (`<prefix>-<ITEM_ID>`, made before item
#   leases were hashed, and still made by a host that runs an older tooling
#   copy). A read makes no ref. Returns 0 when it is free or expired; held
#   and not expired (by any host): prints `<skip_token>:<label>:lease_held
#   (old-form lease)` and returns 1; unreadable: prints
#   `<refuse_token>:<label>:lease_unreadable (old-form lease)` and returns 3.
_legacy_lease_gate() {
  case "$(_lease_holder_state "${1}-${2}")" in
    free|expired) return 0 ;;
    me|other) echo "${4}:${3}:lease_held (old-form ${1} lease)"; return 1 ;;
    *) echo "${5}:${3}:lease_unreadable (old-form ${1} lease)"; return 3 ;;
  esac
}

# _private_review_ready — 0 when agent-dispatch.sh reviews keyed slice pull
# requests (`feature/slice-<T>-<n>`): the reviewer side of a private run.
# Until it does, `dispatch --private` refuses, so no private run opens pull
# requests that no reviewer takes. The reviewer change adds the line.
_private_review_ready() {
  grep -qxF '# cfgms-capability: keyed-slice-review' "$DISPATCH" 2>/dev/null
}

# _private_item_check <item_id> — one line of private_start.py check
# (ok:<fingerprint> or refuse:<reason>); never the item's text.
_private_item_check() {
  local out
  out=$(bash "$PROJECT_QUEUE" get-item "$1" 2>/dev/null | python3 "$PRIVATE_START" check 2>/dev/null) || true
  out="${out%%$'\n'*}"
  case "$out" in
    ok:*|refuse:*) printf '%s\n' "$out" ;;
    *) echo "refuse:item_unreadable" ;;
  esac
}

# _private_work_key <item_id> — the item's WorkKey: prints the token or an
# empty line (rc 0), or the reason it cannot be used (rc 1).
_private_work_key() {
  local out rc=0
  out=$(bash "$PROJECT_QUEUE" get-work-key "$1" 2>/dev/null) || rc=$?
  case "$rc" in
    0) ;;
    4) echo "work_key_field_missing (the project has no WorkKey text field: a person adds it once, EPIC-DESIGN.md §9a)"; return 1 ;;
    *) echo "work_key_unreadable"; return 1 ;;
  esac
  out="${out##*$'\n'}"
  [[ "$out" == WORKKEY:* ]] || { echo "work_key_unreadable"; return 1; }
  out="${out#WORKKEY:}"
  if [[ -n "$out" && ! "$out" =~ ^[a-z2-7]{8}$ ]]; then
    echo "work_key_invalid (the WorkKey field holds no public token: a person corrects or clears it)"
    return 1
  fi
  printf '%s\n' "$out"
}
# A run id (state.py _RUN_ID_RE): dispatch resume and wake.
FSM_RUN_ID_RE='^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'
FSM_RUNS_BASE="${CFGMS_FSM_RUNS_DIR:-${HOME}/.cache/cfgms-fsm-runs}"
FSM_LAUNCH_WAIT_SECS="${CFGMS_FSM_LAUNCH_WAIT_SECS:-120}"
FSM_PREPARE_WAIT_SECS="${CFGMS_FSM_PREPARE_WAIT_SECS:-600}"
FSM_LAUNCH_POLL_SECS="${CFGMS_FSM_LAUNCH_POLL_SECS:-1}"
FSM_LAST_RUN_ID=""
FSM_LAST_LOG=""
FSM_LAST_STATUS=""

# _fsm_image_gate <label> <refuse_prefix>
#   Refuse (return 1) when cfg-agent:latest was not built from this checkout's
#   devcontainer build inputs (the `cfgms.build_inputs_hash` label against
#   HEAD:./devcontainer of the tooling). The agent and validator entrypoints and
#   prompts are baked into the image, so a stale image runs another revision of
#   the harness than the supervisor. This path never rebuilds or retags the
#   image: the refusal names the condition and an operator rebuilds.
_fsm_image_gate() {
  local label="$1" prefix="$2" checkout image
  if ! command -v "$CFGMS_CONTAINER_RUNTIME" >/dev/null 2>&1; then
    echo "${prefix}:${label}:image_unavailable (podman not found)"
    return 1
  fi
  checkout=$(_image_build_inputs_hash)
  image=$(_image_build_inputs_label)
  if [[ -n "$checkout" && "$checkout" == "$image" ]]; then
    return 0
  fi
  echo "IMAGE_STALE:${image:-none}:${checkout:-none}"
  echo "${prefix}:${label}:image_stale (cfg-agent:latest is not built from this checkout's devcontainer inputs; rebuild it)"
  return 1
}

# _draft_decide <item_id> <decide|recheck>
#   The decision of `dispatch --draft` on the item as project-queue.sh
#   get-item returns it now (po-cycle-preflight.py owner_draft_start_check):
#   `materialized:<N>`, `draft:<fingerprint>` or `refuse:<reason>[ <detail>]`.
#   `decide` also applies the owner dependency rule to a draft
#   (owner_draft_dependency_hold: the rule of the owner start list, with
#   file-conflict and `PVTI_...` draft dependencies). `recheck` gives the same
#   line for an unchanged draft (owner_draft_fingerprint), with no
#   dependency reads. Any failure is `refuse:item_unreadable`.
_draft_decide() {
  local out
  # CFGMS_TEST_PROJECT_QUEUE: the dependency reads use the same
  # project-queue.sh as this script (_pq_script_path honours it).
  out=$(bash "$PROJECT_QUEUE" get-item "$1" 2>/dev/null \
    | PF="$PREFLIGHT" MODE="$2" CFGMS_TEST_PROJECT_QUEUE="$PROJECT_QUEUE" python3 -c '
import importlib.util, json, os, sys
try:
    item = json.load(sys.stdin)
except Exception:
    item = None
spec = importlib.util.spec_from_file_location("preflight", os.environ["PF"])
pf = importlib.util.module_from_spec(spec); spec.loader.exec_module(pf)
verdict, detail = pf.owner_draft_start_check(item)
if verdict == "draft":
    if os.environ["MODE"] == "decide":
        hold = pf.owner_draft_dependency_hold(item.get("body"))
        if hold:
            print("refuse:%s %s" % (hold["reason"], hold.get("dependency_detail", "")))
            sys.exit(0)
    detail = pf.owner_draft_fingerprint(item)
print("%s:%s" % (verdict, detail))
' 2>/dev/null) || true
  out="${out%%$'\n'*}"
  printf '%s\n' "${out:-refuse:item_unreadable}"
}

# _deps_gate <item_id> <label> [<story_num>]
#   Refuse (return 1, DISPATCH_REFUSED line) while any #NNN in the story's
#   `## Dependencies` section is an open issue or PR, or its state cannot be
#   read (fails closed). The section is parsed with the preflight's own
#   parse_story, so "None" and decorated headers read the same way here.
_deps_gate() {
  local item_id="$1" label="$2" self="${3:-}" out rc=0
  out=$(bash "$PROJECT_QUEUE" get-item "$item_id" 2>/dev/null \
    | PF="$PREFLIGHT" SELF_NUM="$self" DEP_REPO="$REPO" python3 -c '
import importlib.util, json, os, subprocess, sys
try:
    item = json.load(sys.stdin)
except Exception:
    print("UNREADABLE"); sys.exit(1)
spec = importlib.util.spec_from_file_location("preflight", os.environ["PF"])
pf = importlib.util.module_from_spec(spec); spec.loader.exec_module(pf)
self_num = os.environ.get("SELF_NUM") or ""
story = pf.parse_story({"body": item.get("body") or "",
                        "number": int(self_num) if self_num.isdigit() else item.get("issue_num")})
blocked = []
for n in story["deps_parsed"]:
    p = subprocess.run(["gh", "api", "repos/%s/issues/%d" % (os.environ["DEP_REPO"], n),
                        "--jq", ".state"], capture_output=True, text=True)
    state = p.stdout.strip().lower() if p.returncode == 0 else ""
    if state != "closed":
        blocked.append("#%d(%s)" % (n, state or "unknown"))
if blocked:
    print(",".join(blocked)); sys.exit(1)
print("OK")
') || rc=$?
  if [[ $rc -ne 0 ]]; then
    echo "DISPATCH_REFUSED:${label}:dependency_open ${out:-unreadable}"
    return 1
  fi
  return 0
}

# _fsm_unfinished_gate <label> <skip_prefix> <refuse_prefix> [--key K] [--item-id I]
#   Skip (return 1) when a run for the same work is not finished: an in-flight
#   one (live, hung, starting) must not get a second supervisor beside it, and
#   a crashed one is resumed (`dispatch resume <RUN_ID>`), not replaced.
#   Refuse (return 3) when the run index cannot be read.
_fsm_unfinished_gate() {
  local label="$1" prefix="$2" refuse="$3"; shift 3
  local rows run status state
  # An unreadable run index refuses: it cannot prove no run is working.
  if ! rows=$(python3 "$FSM_RUNINDEX" find "$@" 2>/dev/null); then
    echo "${refuse}:${label}:run_index_unreadable"
    return 3
  fi
  [[ -n "$rows" ]] || return 0
  IFS=$'\t' read -r run status state <<< "$(head -1 <<< "$rows")"
  if [[ "$status" == "crashed" ]]; then
    echo "${prefix}:${label}:run_resumable:${run} (resume with: po-act.sh dispatch resume ${run})"
  else
    echo "${prefix}:${label}:run_in_flight:${run}:${status}:${state}"
  fi
  return 1
}

# _fsm_launch <label> <mode> <target> <lease_key> [supervisor run args...]
#   Start `supervisor.py run` detached (own session, inherited fds closed, log
#   under <runs>/launch-logs/) and wait for its launch outcome. Returns 0 once
#   the run launched an agent, passed its gates without one, or is still
#   running past the wait windows (it owns the lease and finishes on its own);
#   otherwise waits for the supervisor and returns its exit code.
_fsm_launch() {
  local label="$1" mode="$2" target="$3" lease_key="$4"; shift 4
  local logdir="${FSM_RUNS_BASE}/launch-logs" pid rc=0 run_id="" st="" start now
  mkdir -p "$logdir"
  chmod 700 "$FSM_RUNS_BASE" "$logdir" 2>/dev/null || true
  FSM_LAST_LOG="${logdir}/${lease_key}-$(date -u +%Y%m%dT%H%M%SZ)-$$.log"
  FSM_LAST_RUN_ID=""
  FSM_LAST_STATUS=""
  python3 "$FSM_SUPERVISOR" run "$mode" "$target" --lease-key "$lease_key" --lease-handoff \
    --detach "$@" >"$FSM_LAST_LOG" 2>&1 </dev/null &
  pid=$!
  start=$(date +%s)
  while :; do
    if [[ -z "$run_id" ]]; then
      run_id=$(sed -n 's/^FSM_RUN://p' "$FSM_LAST_LOG" 2>/dev/null | head -1 || true)
    fi
    if [[ -n "$run_id" ]]; then
      st=$(python3 "$FSM_RUNINDEX" launch-status "$run_id" 2>/dev/null || echo NOREC)
      case "$st" in
        LAUNCHED:*|AGENTLESS:*)
          FSM_LAST_RUN_ID="$run_id"; FSM_LAST_STATUS="$st"
          echo "FSM_RUN:${run_id}"
          echo "FSM_${st%%:*}:${label}:${st#*:}"
          return 0
          ;;
        TERMINAL:*) break ;;
      esac
    fi
    kill -0 "$pid" 2>/dev/null || break
    now=$(date +%s)
    if (( now - start >= FSM_LAUNCH_WAIT_SECS )); then
      if [[ "$st" == "GATES_OK" ]] || (( now - start >= FSM_PREPARE_WAIT_SECS )); then
        FSM_LAST_RUN_ID="$run_id"; FSM_LAST_STATUS="${st:-NOREC}"
        echo "FSM_RUN:${run_id:-unknown}"
        echo "FSM_LAUNCH_PENDING:${label}:${st:-NOREC}"
        return 0
      fi
    fi
    sleep "$FSM_LAUNCH_POLL_SECS"
  done
  wait "$pid" || rc=$?
  FSM_LAST_RUN_ID="$run_id"
  FSM_LAST_STATUS="$st"
  [[ -n "$run_id" ]] && echo "FSM_RUN:${run_id}"
  return "$rc"
}

# _fsm_log_token <PREFIX>  — "<reason>" of the supervisor's last PREFIX:<target>:<reason> line.
_fsm_log_token() {
  local line
  line=$(grep -E "^$1:" "$FSM_LAST_LOG" 2>/dev/null | tail -1 || true)
  [[ -n "$line" ]] || return 1
  line="${line#*:}"
  printf '%s\n' "${line#*:}"
}

# _rollback_claim <item_id>  — return a claimed story to Ready, but only while it
# is still In Progress (a run that ended may have set Blocked / Ready / Done).
_rollback_claim() {
  local item_id="$1" cur
  [[ -n "$item_id" ]] || return 0
  cur=$(bash "$PROJECT_QUEUE" get-item "$item_id" 2>/dev/null \
    | python3 -c "import json,sys
try: print(json.load(sys.stdin).get('status') or '')
except Exception: print('')" 2>/dev/null || echo "")
  if [[ "$cur" == "In Progress" ]]; then
    bash "$PROJECT_QUEUE" update-field "$item_id" status "Ready" >/dev/null 2>&1 || true
    echo "ROLLED_BACK:${item_id} -> Ready"
  fi
}

# _fsm_outcome <rc> <label> <ok_token> <refuse_prefix> <defer_prefix> <lease_key> [<claim_item_id>]
#   Map the launch result onto po-act's contract and exit:
#     launched / pending / REPORT / NO_OP   -> <ok_token>, exit 0
#     resource deferral (0 + DISPATCH_DEFERRED) -> <defer_prefix>:<label>:<reason>, exit 0
#     credentials deferral (10)              -> <defer_prefix>:<label>:creds, exit 10
#     refusal (3)                            -> <refuse_prefix>:<label>:<reason>, exit 3
#     run locked (4)                         -> DISPATCH_SKIPPED:<label>:run_locked, exit 4
#     interrupted (75)                       -> FSM_INTERRUPTED:<label>:<run>, exit 75 (resumable)
#     FAILED (1) / anything else             -> LAUNCH_FAILED:<label>:..., exit <rc>
#   A claimed story is rolled back to Ready for every outcome that leaves no
#   live run. The lease is released here only when the run never got past
#   PREPARE far enough to own it (no run dir, or no terminal state recorded and
#   the supervisor is gone without being interrupted).
# _claude_token_hint — what to do about a claude_token_<reason> refusal or
#   deferral of an epic run. The supervisor's own text goes to its log, which
#   the caller of this script does not see.
_claude_token_hint() {
  echo "(the long-life Claude token file of this host is there and this process cannot read it; an owner is not started with the short-life credentials file. The token is read through the TPM by group tss: check that the account is in that group and that systemd-creds can decrypt the file. CFGMS_FSM_ALLOW_CREDENTIALS_FILE=1 takes the credentials file.)"
}

_fsm_outcome() {
  local rc="$1" label="$2" ok_token="$3" refuse="$4" defer="$5" lease_key="$6" item="${7:-}" why
  case "$rc" in
    0)
      if why=$(_fsm_log_token DISPATCH_DEFERRED); then
        _rollback_claim "$item"
        case "$why" in
          *claude_token_*) echo "${defer}:${label}:${why} $(_claude_token_hint)" ;;
          *) echo "${defer}:${label}:${why}" ;;
        esac
        exit 0
      fi
      echo "$ok_token"
      exit 0
      ;;
    10)
      _rollback_claim "$item"
      echo "${defer}:${label}:creds"
      exit 10
      ;;
    3)
      why=$(_fsm_log_token FSM_REFUSED || echo "refused")
      _rollback_claim "$item"
      case "$why" in
        *claude_token_*) echo "${refuse}:${label}:${why} $(_claude_token_hint)" ;;
        *) echo "${refuse}:${label}:${why}" ;;
      esac
      exit 3
      ;;
    4)
      echo "DISPATCH_SKIPPED:${label}:run_locked"
      exit 4
      ;;
    75)
      echo "FSM_INTERRUPTED:${label}:${FSM_LAST_RUN_ID:-unknown} (resume with: po-act.sh dispatch resume ${FSM_LAST_RUN_ID:-<RUN_ID>})"
      exit 75
      ;;
    *)
      case "$FSM_LAST_STATUS" in
        TERMINAL:*) ;;
        *) _release_lease "$lease_key" ;;
      esac
      _rollback_claim "$item"
      if [[ "$rc" == "1" ]]; then
        echo "LAUNCH_FAILED:${label}:fsm_failed:${FSM_LAST_RUN_ID:-none} (${FSM_LAST_STATUS:-no status})"
      else
        echo "LAUNCH_FAILED:${label}:supervisor_exit_${rc}:${FSM_LAST_RUN_ID:-none} (log ${FSM_LAST_LOG})"
      fi
      exit "$rc"
      ;;
  esac
}

# _pr_story_num <pr>  — the story number of a PR (feature/story-<N> branch or
#   Fixes/Closes/Resolves #N in the body). Prints it, or returns 1.
_pr_story_num() {
  local pr="$1" json branch body link
  json=$(gh pr view "$pr" --repo "$REPO" --json headRefName,body 2>/dev/null) || return 1
  branch=$(printf '%s' "$json" | python3 -c "import json,sys; print(json.load(sys.stdin).get('headRefName') or '')" 2>/dev/null || true)
  body=$(printf '%s' "$json" | python3 -c "import json,sys; print(json.load(sys.stdin).get('body') or '')" 2>/dev/null || true)
  link=$(resolve_pr_story_or_item "$branch" "$body")
  case "$link" in
    STORY:*) printf '%s\n' "${link#STORY:}" ;;
    *) return 1 ;;
  esac
}

# _pr_is_slice <pr>  — true when the PR's branch is a slice of an owner-run
#   epic (feature/epic-<N>-slice-<n>). The epic run's supervisor pushes that
#   branch and the owner repairs it: the pipeline never pushes to it. A PR
#   that cannot be read is not a slice here; every caller has its own
#   fail-closed read of the PR.
_pr_is_slice() {
  local branch
  branch=$(gh pr view "$1" --repo "$REPO" --json headRefName --jq .headRefName 2>/dev/null) || return 1
  [[ "$(resolve_pr_story_or_item "$branch" "")" == SLICE:* ]]
}

# _keyed_slice_branch <branch>: lib/keyed-branch.sh (sourced by agent-dispatch.sh).

# _keyed_comment_refuse <verb> <pr> <text> — 0 when <text> may be posted on
#   the PR. Reads the head branch (a failed read refuses). Any branch goes
#   through lib/public-text-check.py: it passes a branch outside the
#   feature/slice- space, and checks the text of an exact keyed branch against
#   the guard data of its run (a hit, or guard data that cannot be read,
#   refuses; a near-miss name refuses).
_keyed_comment_refuse() {
  local verb="$1" pr="$2" text="$3" branch out rc=0
  branch=$(gh pr view "$pr" --repo "$REPO" --json headRefName --jq .headRefName 2>/dev/null) || branch=""
  if [[ -z "$branch" ]]; then
    echo "ERROR: ${verb} refused — the pull request could not be read, so the public-text check cannot run (fail closed). Nothing was written." >&2
    return 1
  fi
  out=$(printf '%s' "$text" | python3 -I "$(cd "$(dirname "$0")" && pwd)/lib/public-text-check.py" check "$branch" - 2>/dev/null) || rc=$?
  case "$rc" in
    0) return 0 ;;
    3) echo "ERROR: ${verb} refused — ${out}. Nothing was written." >&2 ;;
    *) echo "ERROR: ${verb} refused — PUBLIC_TEXT_GUARD_UNAVAILABLE (fail closed). Nothing was written." >&2 ;;
  esac
  return 1
}

# _keyed_target_refuse <prefix> <number> — for a verb that posts free text on an
#   issue or pull request number (log, block, unblock). Prints
#   <prefix>:<number>:keyed_slice_branch (or :target_unreadable, or
#   :target_not_a_number) and returns 1 when the number is a pull request whose
#   head branch is in the feature/slice- space (a slice of a private run), or
#   when that cannot be read: such a number takes no free text from these verbs
#   (the comment verb of pipeline-helper.sh and rerun check the text against
#   the run's guard). An issue, and a pull request of another branch, pass.
_keyed_target_refuse() {
  local prefix="$1" num="$2" is_pr branch
  if ! [[ "$num" =~ ^[0-9]+$ ]] || (( 10#$num == 0 )); then
    echo "${prefix}:${num}:target_not_a_number"
    return 1
  fi
  num=$((10#$num))
  if ! is_pr=$(gh api "repos/${REPO}/issues/${num}" --jq 'has("pull_request")' 2>/dev/null </dev/null) \
     || [[ "$is_pr" != "true" && "$is_pr" != "false" ]]; then
    echo "${prefix}:${num}:target_unreadable"
    return 1
  fi
  [[ "$is_pr" == "false" ]] && return 0
  if ! branch=$(gh api "repos/${REPO}/pulls/${num}" --jq .head.ref 2>/dev/null </dev/null) || [[ -z "$branch" ]]; then
    echo "${prefix}:${num}:target_unreadable"
    return 1
  fi
  if _keyed_slice_branch "$branch"; then
    echo "${prefix}:${num}:keyed_slice_branch"
    return 1
  fi
  return 0
}

# _pr_head_gate <pr> <prefix> — reads the head commit and the head branch of
#   the PR in one call and sets head_sha. Prints a refusal and returns 1:
#   <prefix>:<pr>:head_unknown when the read fails or the head is no commit
#   (Issue #5401); <prefix>:<pr>:head_branch_unknown when the branch is not
#   in the answer; <prefix>:<pr>:keyed_slice_branch for a branch of the
#   feature/slice- space (_keyed_slice_branch).
_pr_head_gate() {
  local out branch
  head_sha=""
  out=$(gh pr view "$1" --repo "$REPO" --json headRefOid,headRefName \
    --jq '.headRefOid + "\t" + .headRefName' 2>/dev/null) || out=""
  IFS=$'\t' read -r head_sha branch <<< "$out" || true
  if [[ ! "$head_sha" =~ ^[0-9a-f]{40}$ ]]; then
    echo "${2}:${1}:head_unknown"
    return 1
  fi
  if [[ -z "$branch" ]]; then
    echo "${2}:${1}:head_branch_unknown"
    return 1
  fi
  if _keyed_slice_branch "$branch"; then
    echo "${2}:${1}:keyed_slice_branch"
    return 1
  fi
  return 0
}

# _remote_branch_state <branch> — present, absent or unreadable: whether
#   refs/heads/<branch> is on the remote the run fetches from
#   (CFGMS_FSM_REMOTE_URL, as fsm/publish.py remote_url; default the public
#   repository).
_remote_branch_state() {
  local url="${CFGMS_FSM_REMOTE_URL:-https://github.com/${REPO}.git}" out rc=0
  out=$(GIT_TERMINAL_PROMPT=0 git ls-remote --exit-code --heads "$url" "refs/heads/$1" 2>/dev/null) || rc=$?
  if [[ "$rc" == 2 ]]; then
    echo absent
  elif [[ "$rc" != 0 ]]; then
    echo unreadable
  elif awk -v r="refs/heads/$1" '$2 == r { f = 1 } END { exit !f }' <<< "$out"; then
    echo present
  else
    echo absent
  fi
}

# _item_for_issue <issue>  — the project item of an issue (project-queue.sh
#   item-for-issue), or returns 1.
_item_for_issue() {
  bash "$PROJECT_QUEUE" item-for-issue "$1" 2>/dev/null | tail -1 | grep -E '^PVTI_[A-Za-z0-9_-]+$' || return 1
}

# _dup_pr_gate <issue> <label> <refuse_prefix> [<own_pr>]
#   Refuse (return 1, <refuse_prefix>:<label>:open_pr_exists:<PR>) when any
#   open PR on any branch references the issue (closing reference or "#N" in
#   the title; check_existing_prs_for_issue), except <own_pr> in fix-pr and
#   resolve-conflict. A failed lookup refuses (open_pr_check_failed).
_dup_pr_gate() {
  local issue="$1" label="$2" prefix="$3" own="${4:-}" out other
  if ! out=$(check_existing_prs_for_issue "$issue" strict); then
    echo "${prefix}:${label}:open_pr_check_failed"
    return 1
  fi
  other=$(grep '^OPEN_PR_EXISTS:' <<< "$out" | cut -d: -f3 | grep -vxF "${own:-none}" | head -1 || true)
  if [[ -n "$other" ]]; then
    echo "${prefix}:${label}:open_pr_exists:${other}"
    return 1
  fi
  return 0
}

# _item_parent_epic <item_id>  — "Parent epic: #N" from the item body, or empty.
_item_parent_epic() {
  bash "$PROJECT_QUEUE" get-item "$1" 2>/dev/null \
    | python3 -c "import json,sys,re
try:
    b=json.load(sys.stdin).get('body') or ''
    m=re.search(r'[Pp]arent epic[:#\s]*#?(\d+)', b)
    print(m.group(1) if m else '')
except Exception: print('')" 2>/dev/null || true
}

# _lease_holder_state <key>  — me | other | free | expired | error
_lease_holder_state() {
  local out holder me
  out=$(bash "$PIPELINE_HELPER" lease-status "$1" 2>/dev/null | tail -1 || true)
  me="${CFGMS_HOST_ID:-$(hostname 2>/dev/null || echo unknown)}"
  case "$out" in
    FREE:*) echo free ;;
    HELD:*expired=true*) echo expired ;;
    HELD:*)
      holder=$(printf '%s' "$out" | cut -d: -f3)
      [[ "$holder" == "$me" ]] && echo me || echo other
      ;;
    *) echo error ;;
  esac
}

# _fsm_run_fields <runindex.py show JSON> <key>...
#   The values of the keys, tab separated, `-` for an empty or missing one.
_fsm_run_fields() {
  local info="$1"
  shift
  printf '%s' "$info" | python3 -c "import json,sys
d = json.load(sys.stdin)
print('\t'.join(str(d.get(k) or '-') for k in sys.argv[1:]))" "$@"
}

# _fsm_resume <run_id>
#   Resume a crashed run (not finished, run lock free). The PREPARE gates are
#   re-run first and nothing starts until all pass:
#     - work finished elsewhere (item Done, story closed, PR merged or closed):
#       the run is abandoned (terminal, lease released): FSM_ABANDONED, exit 0
#     - a state that cannot be read: FSM_RESUME_REFUSED:<run>:<what>_unreadable, 3
#     - issue/item mode whose item is not In Progress: refused, 3
#     - capacity: DISPATCH_DEFERRED, 0; stale image: refused, 3
#     - lease: held here and renewed here (a renewal that fails refuses:
#       FSM_RESUME_REFUSED:<run>:lease_renew_failed, 3), or free/expired and
#       re-acquired here; held by another host refuses (that host has the work)
#   A lease acquired here is released again if the resume fails.
_fsm_resume() {
  local run_id="$1" info status lease_key mode issue pr item holder pid i why frc acquired="" item_status ttl renewed
  [[ "$run_id" =~ $FSM_RUN_ID_RE ]] || { echo "FSM_RESUME_REFUSED:${run_id}:invalid_run_id"; return 3; }
  info=$(python3 "$FSM_RUNINDEX" show "$run_id" 2>/dev/null) || { echo "FSM_RESUME_REFUSED:${run_id}:unknown_run"; return 3; }
  IFS=$'\t' read -r status lease_key mode issue pr item <<< "$(_fsm_run_fields "$info" status lease_key mode issue pr item_id)"
  [[ "$lease_key" == "-" ]] && lease_key=""
  [[ "$issue" == "-" ]] && issue=""
  [[ "$pr" == "-" ]] && pr=""
  [[ "$item" == "-" ]] && item=""
  case "$status" in
    done|abandoned) echo "FSM_RESUME_SKIPPED:${run_id}:${status}"; return 0 ;;
    crashed) ;;
    *) echo "FSM_RESUME_SKIPPED:${run_id}:in_flight:${status}"; return 4 ;;
  esac
  frc=0; why=$(_fsm_finished_reason "$issue" "$pr" "$item" "$PROJECT_QUEUE") || frc=$?
  if [[ "$frc" == 0 ]]; then
    CFGMS_FSM_PIPELINE_HELPER="$PIPELINE_HELPER" python3 "$FSM_SUPERVISOR" abandon "$run_id" --reason "$why"
    return 0
  elif [[ "$frc" == 2 ]]; then
    echo "FSM_RESUME_REFUSED:${run_id}:${why}"
    return 3
  fi
  if [[ -n "$item" && ( "$mode" == "issue" || "$mode" == "item" ) ]]; then
    item_status=$(bash "$PROJECT_QUEUE" get-item "$item" 2>/dev/null | python3 -c "import json,sys
try: print(json.load(sys.stdin).get('status') or '')
except Exception: print('')" 2>/dev/null || true)
    if [[ "$item_status" != "In Progress" ]]; then
      echo "FSM_RESUME_REFUSED:${run_id}:item_status_$(printf '%s' "${item_status:-unknown}" | tr -c 'A-Za-z0-9' '_')"
      return 3
    fi
  fi
  # An epic run mounts its memory folder again when it must start a new
  # owner container. The folder is the one in the run's run.json. The same
  # rule as at the launch (_memory_git_gate).
  if [[ "$mode" == "epic" ]]; then
    local resume_memory
    resume_memory=$(python3 -c "import json,sys
print(json.load(open(sys.argv[1])).get('memory_dir') or '')" "${FSM_RUNS_BASE}/${run_id}/run.json" 2>/dev/null || true)
    if [[ -n "$resume_memory" ]]; then
      _memory_git_gate "$run_id" FSM_RESUME_REFUSED FSM_RESUME_NOTE "$resume_memory" || return 3
    fi
  fi
  if ! cap=$(_capacity_ok); then
    echo "DISPATCH_DEFERRED:${run_id}:resources (${cap})"
    return 0
  fi
  _fsm_image_gate "$run_id" FSM_RESUME_REFUSED || return 3
  # An epic run that must start its owner container again stops (exit 75) when
  # the token file is there and cannot be read (fsm/epic.py). Asked here first:
  # the supervisor is not started, the run's records do not change (its age
  # limit is counted from them), and the caller gets the reason. A read that
  # timed out is deferred, as at a launch. This is stricter than the
  # supervisor in one case: a run whose owner container still runs needs no
  # token to continue, and is refused here too.
  if [[ "$mode" == "epic" && "${CFGMS_FSM_ALLOW_CREDENTIALS_FILE:-}" != "1" ]]; then
    if ! _agent_token_fetch && [[ "$AGENT_TOKEN_REASON" != "absent" ]]; then
      if [[ "$AGENT_TOKEN_REASON" == "timeout" ]]; then
        echo "DISPATCH_DEFERRED:${run_id}:claude_token_timeout $(_claude_token_hint)"
        return 0
      fi
      echo "FSM_RESUME_REFUSED:${run_id}:claude_token_${AGENT_TOKEN_REASON} $(_claude_token_hint)"
      return 3
    fi
    AGENT_TOKEN_VALUE=""
  fi
  # A run made before item leases were hashed holds `story-<ITEM_ID>` or
  # `draft-<ITEM_ID>`. While this host still holds that lease, the run keeps
  # it (renewed below: renew and release take an old name). When it is free
  # or expired, the run goes on under the hashed name of the same work, and
  # run.json gets that name. Held by another host, or unreadable: refused.
  local old_key="" old_prefix old_item new_key
  if [[ "$lease_key" =~ ^(story|draft)-(PVTI_[A-Za-z0-9_-]+)$ ]]; then
    old_key="$lease_key"; old_prefix="${BASH_REMATCH[1]}"; old_item="${BASH_REMATCH[2]}"
    case "$(_lease_holder_state "$old_key")" in
      me) old_key="" ;;
      free|expired)
        new_key=$(_item_lease "$old_prefix" "$old_item") || {
          echo "FSM_RESUME_REFUSED:${run_id}:lease_key_unavailable"; return 3; }
        lease_key="$new_key" ;;
      other) echo "FSM_RESUME_REFUSED:${run_id}:lease_other (old-form lease)"; return 3 ;;
      *) echo "FSM_RESUME_REFUSED:${run_id}:lease_error (old-form lease)"; return 3 ;;
    esac
  fi
  if [[ -n "$lease_key" ]]; then
    holder=$(_lease_holder_state "$lease_key")
    ttl="$LEASE_TTL_PR"
    [[ "$lease_key" == story-* || "$lease_key" == branch-* ]] && ttl="$LEASE_TTL_STORY"
    case "$holder" in
      me)
        # Taken before the crash, the lease can be close to its expiry, and
        # the resumed supervisor skips PREPARE (where a lease is renewed).
        renewed=$(bash "$PIPELINE_HELPER" lease-renew "$lease_key" "$ttl" 2>/dev/null || true)
        _cycle_append_lease "renew" "$lease_key" "${renewed:-error}"
        if [[ "$renewed" != RENEWED:* ]]; then
          echo "FSM_RESUME_REFUSED:${run_id}:lease_renew_failed"
          return 3
        fi
        ;;
      free|expired)
        _acquire_lease "$lease_key" "$ttl" "$run_id" || return 0
        acquired="$lease_key"
        ;;
      *) echo "FSM_RESUME_REFUSED:${run_id}:lease_${holder}"; return 3 ;;
    esac
  fi
  if [[ -n "$old_key" ]]; then
    # run.json's file time is the run's start time (fsm/runindex.py): kept,
    # so that the run is not seen as a new run that starts.
    if ! python3 -c "import os, sys
sys.path.insert(0, sys.argv[1])
import state
run = state.RunDir(sys.argv[2], base=sys.argv[3])
st = os.stat(run.p('run.json'))
run.update_params({'lease_key': sys.argv[4]})
os.utime(run.p('run.json'), ns=(st.st_atime_ns, st.st_mtime_ns))" \
        "$FSM_DIR" "$run_id" "$FSM_RUNS_BASE" "$lease_key" 2>/dev/null; then
      [[ -n "$acquired" ]] && _release_lease "$acquired"
      echo "FSM_RESUME_REFUSED:${run_id}:lease_key_not_recorded"
      return 3
    fi
    echo "FSM_RESUME_NOTE:${run_id}:lease_key_hashed (${old_key%%-*} lease of the old form, now ${lease_key})"
  fi
  mkdir -p "${FSM_RUNS_BASE}/launch-logs"
  FSM_LAST_LOG="${FSM_RUNS_BASE}/launch-logs/resume-${run_id}-$(date -u +%Y%m%dT%H%M%SZ).log"
  python3 "$FSM_SUPERVISOR" resume "$run_id" --detach >"$FSM_LAST_LOG" 2>&1 </dev/null &
  pid=$!
  for ((i = 0; i < 30; i++)); do
    status=$(python3 "$FSM_RUNINDEX" show "$run_id" 2>/dev/null \
      | python3 -c "import json,sys; print(json.load(sys.stdin).get('status') or '')" 2>/dev/null || true)
    [[ "$status" == "live" || "$status" == "done" ]] && break
    kill -0 "$pid" 2>/dev/null || break
    sleep "$FSM_LAUNCH_POLL_SECS"
  done
  if [[ "$status" == "live" || "$status" == "done" ]]; then
    echo "FSM_RESUMED:${run_id}:${status}"
    return 0
  fi
  rc=0; wait "$pid" || rc=$?
  [[ -n "$acquired" ]] && _release_lease "$acquired"
  echo "FSM_RESUME_FAILED:${run_id}:exit_${rc} (log ${FSM_LAST_LOG})"
  [[ "$rc" == 0 ]] && rc=1
  return "$rc"
}

# _tss_reexec <cmd> [args...]
#   The long-life Claude token (claude-oauth-token.cred) is sealed with the
#   TPM, and the TPM device is readable by group `tss` only. A shell that was
#   started before the account joined the group (or by a service that does not
#   take the account's groups) cannot read the token; the agent then gets the
#   host's short-life credentials file and stops at the next renewal (measured:
#   the first owner run of cfgms epic 6380 ended 2 minutes after its launch
#   with "OAuth session expired and could not be refreshed").
#   When the token file is there, this process is not in `tss` and the account
#   is, the launch commands run again under `sg tss`. Nothing was done before
#   this point, so nothing is done twice. CFGMS_NO_TSS_REEXEC=1 turns it off.
#   `sg -c` gives one string to /bin/sh, so each argument is put in single
#   quotes by the POSIX rule (' becomes '\''). bash's `printf %q` is not used:
#   its $'...' form is not POSIX, and a shell that does not know it runs what
#   comes after a quote in the argument.
#   Under `sg tss` the primary group of the process is tss, so the files of the
#   run get group tss. `sg` stays as the parent of the command: a signal to the
#   pid the caller holds reaches `sg`, not this script.
_tss_reexec() {
  local c="${1:-}"
  case "$c" in dispatch|dispatch-fix|resolve-conflict) ;; *) return 0 ;; esac
  [[ -z "${CFGMS_TSS_REEXEC:-}" && "${CFGMS_NO_TSS_REEXEC:-}" != "1" ]] || return 0
  [[ -f "${CFGMS_AGENT_TOKEN_CRED:-${HOME}/.config/cfgms/claude-oauth-token.cred}" ]] || return 0
  command -v sg >/dev/null 2>&1 || return 0
  local now account
  now=$(id -nG 2>/dev/null) || return 0
  [[ " $now " == *" tss "* ]] && return 0
  account=$(id -nG "$(id -un)" 2>/dev/null) || return 0
  [[ " $account " == *" tss "* ]] || return 0
  local sq="'" esc="'\\''" line="" a
  for a in bash "$0" "$@"; do
    line+="'${a//$sq/$esc}' "
  done
  export CFGMS_TSS_REEXEC=1
  exec sg tss -c "$line"
}

# The private key range (lib/private-range.sh): an argument that is a number
# of that range is never an issue or a PR, whatever the verb. A private item
# starts with `dispatch --private <ITEM_ID>`. Fail closed if it cannot load.
# shellcheck source=lib/private-range.sh
source "$(cd "$(dirname "$0")" && pwd)/lib/private-range.sh" \
  || { echo "ERROR: lib/private-range.sh could not load (fail closed)"; exit 3; }
private_range_args_refuse "${1:-}" "$@" || exit 3

cmd="${1:-}"
_tss_reexec "$@"
shift || true

# Deterministic step boundary (Issue #3053): every subcommand except the
# cycle bracket itself auto-records a step into the open cycle's manifest, if
# any is open, and arms outcome classification for it so the step reads back as
# work / no-op / error once it returns. Silent no-op outside a cycle
# (_cycle_append_step's own contract) -- never changes what the subcommand
# below actually does, and never changes its output or exit status.
if [[ "$cmd" != "cycle-start" && "$cmd" != "cycle-end" ]]; then
  _cycle_append_step "$cmd" "$@"
  _cycle_arm_step_outcome
fi

case "$cmd" in
  dispatch)
    DISPATCH_RECOVER=0
    if [[ "${1:-}" == "--recover" ]]; then
      # Stalled-dispatch recovery: the story is still In
      # Progress but nothing works on it. The unfinished-run gate, the
      # duplicate-PR gate and the story lease below must all pass first.
      DISPATCH_RECOVER=1
      shift
    fi
    arg="${1:?story number or item_id required}"
    PROJECT_QUEUE="${CFGMS_TEST_PROJECT_QUEUE:-$(cd "$(dirname "$0")/../../.." && pwd)/.claude/tooling/scripts/project-queue.sh}"

    if [[ "$arg" == "--draft" ]]; then
      # An owner for a Ready private draft (ADR-015 `--defer`: "stays a
      # private draft and is materialized at dispatch"; EPIC-DESIGN.md §9,
      # "A private draft"). The draft becomes a public issue here, at the
      # start, and not before: first the host gates that would defer or
      # refuse an owner start, then the draft lease, then the item is read
      # again and po-cycle-preflight.py owner_draft_start_check decides.
      # The conversion (materialize-issue -> project-queue.sh materialize,
      # convertProjectV2DraftIssueItemToIssue) works in place: the item ID
      # stays, and an item that already has an issue is never converted
      # again, so a start that stopped after the conversion goes on as the
      # --epic path of that issue on the next try. After the conversion this
      # falls through to the --epic path below, which runs its own gates.
      draft_item="${2:?--draft needs a project item id}"
      [[ "$draft_item" =~ ^PVTI_[A-Za-z0-9_-]+$ ]] || { echo "ERROR: --draft must be a project item id (PVTI_...)"; exit 2; }
      draft_label="draft-${draft_item}"
      draft_lease=$(_item_lease draft "$draft_item") || { echo "DISPATCH_REFUSED:${draft_label}:lease_key_unavailable"; exit 3; }
      draft_story_lease=$(_item_lease story "$draft_item") || { echo "DISPATCH_REFUSED:${draft_label}:lease_key_unavailable"; exit 3; }
      draft_canon="$(_host_clone_dir canon)"
      draft_memory="$(_host_clone_dir memory)"
      if [[ ! -d "$draft_canon" || ! -d "$draft_memory" ]]; then
        echo "DISPATCH_REFUSED:${draft_label}:no_canon_or_memory_dir (canon ${draft_canon}, memory ${draft_memory}: one is not a directory; set CFGMS_CANON_DIR and CFGMS_MEMORY_DIR to the host clones)"
        exit 3
      fi
      _memory_git_gate "$draft_label" DISPATCH_REFUSED DISPATCH_NOTE "$draft_memory" || exit 3
      if ! cap=$(_capacity_owner_ok); then
        echo "DISPATCH_DEFERRED:${draft_label}:resources (${cap})"
        exit 0
      fi
      _fsm_image_gate "$draft_label" DISPATCH_REFUSED || exit 3
      gate_rc=0; _fsm_unfinished_gate "$draft_label" DISPATCH_SKIPPED DISPATCH_REFUSED --item-id "$draft_item" || gate_rc=$?
      [[ "$gate_rc" == 0 ]] || exit "$(( gate_rc == 3 ? 3 : 0 ))"
      # The old names first (a host with an older tooling copy), then the
      # lease: two hosts must not both convert. A story dispatch holds the
      # item's story lease while it converts and builds the item: never
      # beside it (the preflight leaves such an item to the story flow).
      lg=0; _legacy_lease_gate draft "$draft_item" "$draft_label" DISPATCH_SKIPPED DISPATCH_REFUSED || lg=$?
      [[ "$lg" == 0 ]] || exit "$(( lg == 3 ? 3 : 0 ))"
      lg=0; _legacy_lease_gate story "$draft_item" "$draft_label" DISPATCH_REFUSED DISPATCH_REFUSED || lg=$?
      [[ "$lg" == 0 ]] || exit 3
      _acquire_lease "$draft_lease" "$LEASE_TTL_STORY" "$draft_label" || exit 0
      case "$(_lease_holder_state "$draft_story_lease")" in
        free|expired) ;;
        me|other)
          _release_lease "$draft_lease"
          echo "DISPATCH_REFUSED:${draft_label}:story_work_in_flight (story lease)"
          exit 3 ;;
        *)
          _release_lease "$draft_lease"
          echo "DISPATCH_REFUSED:${draft_label}:story_lease_unknown"
          exit 3 ;;
      esac
      draft_decision=$(_draft_decide "$draft_item" decide)
      case "$draft_decision" in
        materialized:*)
          draft_issue="${draft_decision#materialized:}"
          echo "DRAFT_ALREADY_MATERIALIZED:${draft_item}:#${draft_issue}"
          ;;
        draft:*)
          # One more read right before the conversion: the item must still
          # be the same draft (title, body, status) that was decided on. A
          # window stays between this read and the convert mutation (the
          # board has no compare-and-swap); EPIC-DESIGN.md §9 names it.
          draft_recheck=$(_draft_decide "$draft_item" recheck)
          if [[ "$draft_recheck" != "$draft_decision" ]]; then
            _release_lease "$draft_lease"
            echo "DISPATCH_REFUSED:${draft_label}:draft_changed"
            exit 3
          fi
          # No epic argument: a draft with a parent epic was refused above.
          if ! mat=$(bash "$PIPELINE_HELPER" materialize-issue "$draft_item" 2>&1); then
            echo "ERROR: materialize-issue failed for ${draft_item}: ${mat}" >&2
            _release_lease "$draft_lease"
            echo "DISPATCH_REFUSED:${draft_label}:materialize_failed"
            exit 1
          fi
          draft_issue=$(grep -oE 'MATERIALIZED:[^:]+:#[0-9]+' <<< "$mat" | grep -oE '[0-9]+$' | head -1 || true)
          if [[ -z "$draft_issue" ]]; then
            echo "ERROR: materialize-issue returned no issue number: ${mat}" >&2
            _release_lease "$draft_lease"
            echo "DISPATCH_REFUSED:${draft_label}:materialize_failed"
            exit 1
          fi
          echo "MATERIALIZED_AT_START:${draft_item}:#${draft_issue}"
          ;;
        *)
          _release_lease "$draft_lease"
          echo "DISPATCH_REFUSED:${draft_label}:${draft_decision#refuse:}"
          exit 3
          ;;
      esac
      [[ "$draft_issue" =~ ^[1-9][0-9]*$ ]] || { _release_lease "$draft_lease"; echo "DISPATCH_REFUSED:${draft_label}:item_unreadable"; exit 3; }
      # The --epic path takes the epic-<N> lease; this one has done its work.
      _release_lease "$draft_lease"
      LEASE_HELD=""
      set -- --epic "$draft_issue" --item-id "$draft_item"
      arg="--epic"
    fi

    if [[ "$arg" == "--private" ]]; then
      # An owner for a Ready PRIVATE item (EPIC-DESIGN.md §9a): a project
      # draft with no issue whose body has the private-security-draft
      # marker. It is never converted to an issue. Its run is keyed by the
      # public token T in the item's WorkKey field (fsm/workkey.py): lease
      # `w-<T>`, branches `feature/slice-<T>-<n>`, internal number N = the
      # number of T. Nothing here prints the item's title or body.
      #   1. the reviewer side must know keyed slices (_private_review_ready)
      #   2. the host gates (canon, memory, capacity, image, unfinished run)
      #   3. the item: a Ready draft with the marker and no Protected Paths
      #   4. the key: WorkKey as it is, or a new T made under the item's
      #      `wkey-x<hash>` lease (one writer at a time across hosts), written
      #      and read back
      #   5. the `w-<T>` lease, then the item and the key read again
      #   6. the supervisor: `run epic <N> --private-token <T>`
      priv_item="${2:?--private needs a project item id}"
      [[ "$priv_item" =~ ^PVTI_[A-Za-z0-9_-]+$ ]] || { echo "ERROR: --private must be a project item id (PVTI_...)"; exit 2; }
      [[ $# -eq 2 ]] || { echo "ERROR: dispatch --private <ITEM_ID> takes no other argument"; exit 2; }
      priv_label="private-${priv_item}"
      if ! _private_review_ready; then
        echo "DISPATCH_REFUSED:${priv_label}:private_review_not_ready (the review of keyed slice pull requests is not in agent-dispatch.sh yet: a private run would open pull requests that no reviewer can take)"
        exit 3
      fi
      priv_canon="$(_host_clone_dir canon)"
      priv_memory="$(_host_clone_dir memory)"
      if [[ ! -d "$priv_canon" || ! -d "$priv_memory" ]]; then
        echo "DISPATCH_REFUSED:${priv_label}:no_canon_or_memory_dir (canon ${priv_canon}, memory ${priv_memory}: one is not a directory; set CFGMS_CANON_DIR and CFGMS_MEMORY_DIR to the host clones)"
        exit 3
      fi
      _memory_git_gate "$priv_label" DISPATCH_REFUSED DISPATCH_NOTE "$priv_memory" || exit 3
      if ! cap=$(_capacity_owner_ok); then
        echo "DISPATCH_DEFERRED:${priv_label}:resources (${cap})"
        exit 0
      fi
      _fsm_image_gate "$priv_label" DISPATCH_REFUSED || exit 3
      gate_rc=0; _fsm_unfinished_gate "$priv_label" DISPATCH_SKIPPED DISPATCH_REFUSED --item-id "$priv_item" || gate_rc=$?
      [[ "$gate_rc" == 0 ]] || exit "$(( gate_rc == 3 ? 3 : 0 ))"
      priv_check=$(_private_item_check "$priv_item")
      case "$priv_check" in
        ok:*) ;;
        *) echo "DISPATCH_REFUSED:${priv_label}:${priv_check#refuse:}"; exit 3 ;;
      esac
      priv_rc=0; priv_key=$(_private_work_key "$priv_item") || priv_rc=$?
      if [[ "$priv_rc" != 0 ]]; then
        echo "DISPATCH_REFUSED:${priv_label}:${priv_key}"
        exit 3
      fi
      priv_runs=$(python3 "$PRIVATE_START" runs "$priv_item" "${priv_key:--}" 2>/dev/null || echo "refuse:run_index_unreadable")
      [[ "$priv_runs" == ok ]] || { echo "DISPATCH_REFUSED:${priv_label}:${priv_runs#refuse:}"; exit 3; }
      if [[ -z "$priv_key" ]]; then
        # No key yet: one host at a time makes it. The mutex lease names the
        # item only by a hash (an item ID is never a lease key).
        priv_mutex=$(_item_lease wkey "$priv_item") || { echo "DISPATCH_REFUSED:${priv_label}:lease_key_unavailable"; exit 3; }
        _acquire_lease "$priv_mutex" 900 "$priv_label" || exit 0
        priv_rc=0; priv_key=$(_private_work_key "$priv_item") || priv_rc=$?
        if [[ "$priv_rc" != 0 ]]; then
          _release_lease "$priv_mutex"
          echo "DISPATCH_REFUSED:${priv_label}:${priv_key}"
          exit 3
        fi
        if [[ -z "$priv_key" ]]; then
          priv_pick=$(bash "$PROJECT_QUEUE" list-work-keys 2>/dev/null | python3 "$PRIVATE_START" pick "$priv_item" 2>/dev/null || echo "refuse:work_keys_unreadable")
          if [[ "$priv_pick" != token:* ]]; then
            _release_lease "$priv_mutex"
            echo "DISPATCH_REFUSED:${priv_label}:${priv_pick#refuse:}"
            exit 3
          fi
          priv_key="${priv_pick#token:}"
          if ! bash "$PROJECT_QUEUE" set-work-key "$priv_item" "$priv_key" >/dev/null 2>&1; then
            _release_lease "$priv_mutex"
            echo "DISPATCH_REFUSED:${priv_label}:work_key_write_failed"
            exit 3
          fi
          echo "WORK_KEY_SET:${priv_item}:${priv_key}"
        fi
        _release_lease "$priv_mutex"
      fi
      # Another item with the same token or internal number refuses; so
      # does a board where the item's key is not what was just read.
      priv_verify=$(bash "$PROJECT_QUEUE" list-work-keys 2>/dev/null | python3 "$PRIVATE_START" verify "$priv_item" "$priv_key" 2>/dev/null || echo "refuse:work_keys_unreadable")
      [[ "$priv_verify" == ok ]] || { echo "DISPATCH_REFUSED:${priv_label}:${priv_verify#refuse:}"; exit 3; }
      priv_n=$(python3 "$WORKKEY_PY" number-of "$priv_key" 2>/dev/null) || { echo "DISPATCH_REFUSED:${priv_label}:work_key_invalid"; exit 3; }
      priv_lease="w-${priv_key}"
      _acquire_lease "$priv_lease" "$LEASE_TTL_STORY" "$priv_label" || exit 0
      # Read both again under the lease: a person may have changed the key
      # or the item since the first read.
      priv_rc=0; priv_again=$(_private_work_key "$priv_item") || priv_rc=$?
      if [[ "$priv_rc" != 0 || "$priv_again" != "$priv_key" ]]; then
        _release_lease "$priv_lease"
        echo "DISPATCH_REFUSED:${priv_label}:work_key_changed"
        exit 3
      fi
      priv_check2=$(_private_item_check "$priv_item")
      if [[ "$priv_check2" != "$priv_check" ]]; then
        _release_lease "$priv_lease"
        echo "DISPATCH_REFUSED:${priv_label}:item_changed"
        exit 3
      fi
      trap '_release_lease "$priv_lease"' ERR
      rc=0; _fsm_launch "$priv_label" epic "$priv_n" "$priv_lease" --item-id "$priv_item" \
        --private-token "$priv_key" --canon-dir "$priv_canon" --memory-dir "$priv_memory" || rc=$?
      trap - ERR
      _fsm_outcome "$rc" "$priv_label" "DISPATCHED_PRIVATE:${priv_item}:${priv_key}" DISPATCH_REFUSED DISPATCH_DEFERRED \
        "$priv_lease"
    fi

    # FSM run views under the already-permitted `dispatch` subcommand, so the
    # status and resume operations need no new permission rules:
    #   dispatch status [RUN_ID]   list runs, or show one (runindex.py)
    #   dispatch resume <RUN_ID>   resume a crashed run (lease checked first)
    #   dispatch --branch <BRANCH> [--issue N]   branch-mode run
    case "$arg" in
      status)
        if [[ -n "${2:-}" ]]; then python3 "$FSM_RUNINDEX" show "$2"; else python3 "$FSM_RUNINDEX" list; fi
        exit $?
        ;;
      resume)
        rc=0; _fsm_resume "${2:?run id required}" || rc=$?
        exit "$rc"
        ;;
      --branch)
        branch="${2:?branch required}"
        validate_branch "$branch"
        branch_issue=""
        if [[ "${3:-}" == "--issue" ]]; then
          branch_issue="${4:?--issue needs a number}"
          [[ "$branch_issue" =~ ^[0-9]+$ ]] || { echo "ERROR: --issue must be numeric"; exit 2; }
        fi
        sanitized=$(sanitize_branch "$branch")
        # A private run's slice branches never go through the plain branch
        # flow (the `branch-` lease key skips the private-number check).
        if _keyed_slice_branch "$branch"; then
          echo "DISPATCH_REFUSED:${branch}:keyed_slice_branch"
          exit 3
        fi
        # The branch is on the remote (public already), or it is a new name
        # (the run starts from develop and publishes it) with no number of
        # the private range. A failed read refuses. Read before any lease.
        case "$(_remote_branch_state "$branch")" in
          present) ;;
          absent)
            if private_range_in_text "$branch"; then
              echo "DISPATCH_REFUSED:${branch}:private_number_new_branch"
              exit 3
            fi
            ;;
          *)
            echo "DISPATCH_REFUSED:${branch}:remote_branch_unreadable"
            exit 3
            ;;
        esac
        # External-author gate (Issue #4343): an open PR from this branch must
        # be by a trusted author at its current head before any run reads it.
        branch_trust=$(_branch_author_gate "$branch")
        if [[ "$branch_trust" != "internal" ]]; then
          echo "DISPATCH_REFUSED:${branch}:external_author (${branch_trust})"
          exit 3
        fi
        if ! cap=$(_capacity_ok); then
          echo "DISPATCH_DEFERRED:${branch}:resources (${cap})"
          exit 0
        fi
        _fsm_image_gate "$branch" DISPATCH_REFUSED || exit 3
        gate_rc=0; _fsm_unfinished_gate "$branch" DISPATCH_SKIPPED DISPATCH_REFUSED --key "branch-${sanitized}" || gate_rc=$?
        [[ "$gate_rc" == 0 ]] || exit "$(( gate_rc == 3 ? 3 : 0 ))"
        _acquire_lease "branch-${sanitized}" "$LEASE_TTL_STORY" "$branch" || exit 0
        trap '_release_lease "branch-${sanitized}"' ERR
        branch_args=(--container-target "branch-${sanitized}")
        [[ -n "$branch_issue" ]] && branch_args+=(--issue "$branch_issue")
        rc=0; _fsm_launch "$branch" branch "$branch" "branch-${sanitized}" "${branch_args[@]}" || rc=$?
        trap - ERR
        _fsm_outcome "$rc" "$branch" "DISPATCHED_BRANCH:${branch}" DISPATCH_REFUSED DISPATCH_DEFERRED \
          "branch-${sanitized}"
        ;;
      --epic)
        # One owner session for a whole epic (scripts/fsm/epic.py). The epic
        # text comes from its project item. Canon and memory are host clones
        # (_host_clone_dir: CFGMS_CANON_DIR / CFGMS_MEMORY_DIR, default the
        # folders next to the cfgms checkout): canon is mounted read-only,
        # memory read-write. A resume needs neither: the run has both paths
        # in its run.json (supervisor.py _params_from_args).
        epic="${2:?epic number required}"
        [[ "$epic" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: --epic must be numeric"; exit 2; }
        epic_label="epic-${epic}"
        # Retry with a reason, not by count (canon 2026-12-05-retry-with-a-
        # reason-not-by-count; the preflight's reason `failed_needs_diagnosis`):
        #   --retry flake --diagnosis[-file] ...      the one plain retry, a test
        #                                             for a suspected rare flake
        #   --retry diagnosed --diagnosis[-file] ... --change[-file] ...
        #     [--note-file PATH]                      a retry after a diagnosis
        #                                             and a change; no count
        #   --person-start                            a person's word (/orc start)
        # fsm/retry_rule.py checks a retry against this host's run index
        # before any gate (DISPATCH_REFUSED:epic-<N>:<reason>). With no
        # --retry after a FAILED run, the start must be a person's: the item
        # at Ready or --person-start (checked below, once the item is known).
        # The supervisor stores the retry in run.json `retry` (the person's
        # start in `person_start`) and copies the note into the run dir;
        # epic.py gives it to the owner. `--auto-retry` (the count rule
        # before 2026-12-05) is refused.
        epic_item="" epic_retry_kind="" epic_diag="" epic_change="" epic_note=""
        epic_diag_set="" epic_change_set="" epic_diag_file="" epic_change_file="" epic_person=""
        # --audit-fix <run id>: the fix run after an epic audit whose gaps are
        # all inside the epic's scope (canon decisions/2026-12-20-pipeline-
        # speed-plan.md item 2): no founder start. epic_audit.py fix-check
        # allows it only on that run's trusted `verdict=INCOMPLETE scope=in`
        # marker; then a start with no --retry is not refused
        # retry_flag_required. Out-of-scope gaps keep the person's start.
        epic_audit_fix="" epic_audit_base=""
        shift 2
        while [[ $# -gt 0 ]]; do
          case "$1" in
            --item-id)
              [[ $# -ge 2 ]] || { echo "ERROR: --item-id needs an item id"; exit 2; }
              epic_item="$2"
              [[ "$epic_item" =~ ^PVTI_[A-Za-z0-9_-]+$ ]] || { echo "ERROR: --item-id must be a project item id (PVTI_...)"; exit 2; }
              shift 2 ;;
            --retry)
              [[ $# -ge 2 ]] || { echo "ERROR: --retry needs flake or diagnosed"; exit 2; }
              epic_retry_kind="$2"
              [[ "$epic_retry_kind" == flake || "$epic_retry_kind" == diagnosed ]] || { echo "ERROR: --retry must be flake or diagnosed"; exit 2; }
              shift 2 ;;
            --diagnosis)
              [[ $# -ge 2 ]] || { echo "ERROR: --diagnosis needs a text"; exit 2; }
              epic_diag="$2"; epic_diag_set=1; shift 2 ;;
            --change)
              [[ $# -ge 2 ]] || { echo "ERROR: --change needs a text"; exit 2; }
              epic_change="$2"; epic_change_set=1; shift 2 ;;
            --diagnosis-file)
              [[ $# -ge 2 && -n "$2" ]] || { echo "ERROR: --diagnosis-file needs a path"; exit 2; }
              epic_diag_file="$2"; shift 2 ;;
            --change-file)
              [[ $# -ge 2 && -n "$2" ]] || { echo "ERROR: --change-file needs a path"; exit 2; }
              epic_change_file="$2"; shift 2 ;;
            --note-file)
              [[ $# -ge 2 && -n "$2" ]] || { echo "ERROR: --note-file needs a path"; exit 2; }
              epic_note="$2"
              shift 2 ;;
            --person-start)
              epic_person=1; shift ;;
            --audit-fix)
              [[ $# -ge 2 && -n "$2" ]] || { echo "ERROR: --audit-fix needs the audited run id"; exit 2; }
              epic_audit_fix="$2"; shift 2 ;;
            --audit-base)
              [[ $# -ge 2 && -n "$2" ]] || { echo "ERROR: --audit-base needs the audit's origin commit"; exit 2; }
              epic_audit_base="$2"; shift 2 ;;
            --auto-retry)
              echo "ERROR: --auto-retry was removed (canon 2026-12-05-retry-with-a-reason-not-by-count): use --retry flake --diagnosis-file PATH for the one plain retry, or --retry diagnosed --diagnosis-file PATH --change-file PATH [--note-file PATH]"
              exit 2 ;;
            *) echo "ERROR: dispatch --epic <N> [--item-id ID] [--person-start | --retry flake|diagnosed --diagnosis[-file] ... [--change[-file] ...] [--note-file PATH]]: unknown argument"; exit 2 ;;
          esac
        done
        if [[ -z "$epic_retry_kind" && -z "$epic_audit_fix" && -n "${epic_diag_set}${epic_change_set}${epic_diag_file}${epic_change_file}${epic_note}" ]]; then
          echo "ERROR: --diagnosis, --change, their -file forms and --note-file need --retry (or --audit-fix, without --note-file)"; exit 2
        fi
        if [[ -n "$epic_audit_fix" && -n "$epic_note" ]]; then
          echo "ERROR: --audit-fix takes no --note-file"; exit 2
        fi
        if [[ -n "$epic_retry_kind" && -n "$epic_person" ]]; then
          echo "ERROR: --person-start and --retry exclude each other"; exit 2
        fi
        if [[ -n "$epic_audit_fix" && -n "${epic_retry_kind}${epic_person}" ]]; then
          echo "ERROR: --audit-fix excludes --retry and --person-start"; exit 2
        fi
        if [[ -n "$epic_audit_fix" && ! "$epic_audit_base" =~ ^[0-9a-f]{40}$ ]] || \
           [[ -z "$epic_audit_fix" && -n "$epic_audit_base" ]]; then
          echo "ERROR: --audit-fix needs --audit-base <40-hex sha>, and --audit-base needs --audit-fix"; exit 2
        fi
        if [[ -n "$epic_diag_set" && -n "$epic_diag_file" ]] || [[ -n "$epic_change_set" && -n "$epic_change_file" ]]; then
          echo "ERROR: give a text or its file, not both"; exit 2
        fi
        for epic_v in epic_note epic_diag_file epic_change_file; do
          if [[ -n "${!epic_v}" && "${!epic_v}" != /* ]]; then
            printf -v "$epic_v" '%s/%s' "$(pwd)" "${!epic_v}"
          fi
        done
        # The -file forms: read once (bounded, UTF-8, white space collapsed) by the
        # reader of --retry; the same text is checked and given on (a retry's
        # supervisor, or an audit fix's fix-check and fix-record).
        for epic_f in diagnosis change; do
          if [[ "$epic_f" == diagnosis ]]; then epic_fp="$epic_diag_file"; else epic_fp="$epic_change_file"; fi
          [[ -n "$epic_fp" ]] || continue
          epic_txt_rc=0
          epic_txt=$(CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" python3 "$FSM_RETRY" read-text --name "$epic_f" "$epic_fp") || epic_txt_rc=$?
          if [[ "$epic_txt_rc" != 0 ]]; then
            echo "DISPATCH_REFUSED:${epic_label}:${epic_txt:-${epic_f}_file_unreadable}"
            exit 3
          fi
          if [[ "$epic_f" == diagnosis ]]; then epic_diag="$epic_txt"; else epic_change="$epic_txt"; fi
        done
        if [[ -n "$epic_audit_fix" ]]; then
          epic_fix_rc=0
          epic_fix_out=$(AUDIT_CLOSE_REPO="$REPO" AUDIT_CLOSE_PIPELINE_HELPER="$PIPELINE_HELPER" \
            CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" AUDIT_FIX_DIR="${CACHE_DIR}/audit-fix" \
            python3 "$(dirname "$0")/epic_audit.py" \
            fix-check "$epic" "$epic_audit_fix" "$epic_audit_base" "--diagnosis=${epic_diag}" "--change=${epic_change}" 2>/dev/null) || epic_fix_rc=$?
          epic_fix_out="${epic_fix_out##*$'\n'}"
          if [[ "$epic_fix_rc" != 0 || "$epic_fix_out" != "AUDIT_FIX_OK:${epic_label}:${epic_audit_fix}" ]]; then
            epic_fix_why="${epic_fix_out#AUDIT_FIX_REFUSED:}"
            [[ "$epic_fix_why" != needs_diagnosis ]] || epic_fix_why+=" (an earlier automatic fix run since the last person's start exists: give --diagnosis-file PATH and --change-file PATH, both new)"
            echo "DISPATCH_REFUSED:${epic_label}:audit_fix_${epic_fix_why:-check_failed}"
            exit 3
          fi
          # Fail closed: the automatic fix run is recorded (ledger and the
          # audited run's dir) before it starts; no record, no start. A
          # deferred launch is tried again for the same audited run, which
          # fix-check does not count.
          if ! CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" AUDIT_FIX_DIR="${CACHE_DIR}/audit-fix" \
               python3 "$(dirname "$0")/epic_audit.py" fix-record "$epic" "$epic_audit_fix" \
                 "--diagnosis=${epic_diag}" "--change=${epic_change}" >/dev/null 2>&1; then
            echo "DISPATCH_REFUSED:${epic_label}:audit_fix_record_failed"
            exit 3
          fi
        fi
        epic_retry=()
        if [[ -n "$epic_retry_kind" ]]; then
          # Per host: a lease of this epic held by another host (expired or not)
          # was taken after this host's FAILED run (this host's run took the lease
          # and released it at its end), so the history here is not the newest.
          epic_ls=$(bash "$PIPELINE_HELPER" lease-status "$epic_label" 2>/dev/null | tail -1 || true)
          epic_me="${CFGMS_HOST_ID:-$(hostname 2>/dev/null || echo unknown)}"
          if [[ "$epic_ls" == HELD:* ]]; then
            epic_lh=$(printf '%s' "$epic_ls" | cut -d: -f3)
            if [[ -n "$epic_lh" && "$epic_lh" != "$epic_me" ]]; then
              echo "DISPATCH_REFUSED:${epic_label}:other_host_newer (host ${epic_lh} holds or held the epic lease after this host's FAILED run: the retry history here is not the newest)"
              exit 3
            fi
          elif [[ "$epic_ls" != FREE:* ]]; then
            # Neither FREE nor HELD (LEASE_STATUS_ERROR, no answer): another host's
            # lease cannot be ruled out, so the retry does not go on (Issue #154).
            echo "DISPATCH_REFUSED:${epic_label}:epic_lease_unknown"
            exit 3
          fi
          retry_check_args=(check --epic "$epic" --kind "$epic_retry_kind" "--diagnosis=${epic_diag}" "--change=${epic_change}")
          [[ -n "$epic_note" ]] && retry_check_args+=(--note-file "$epic_note")
          retry_rc=0
          retry_out=$(CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" python3 "$FSM_RETRY" "${retry_check_args[@]}") || retry_rc=$?
          retry_out="${retry_out##*$'\n'}"
          if [[ "$retry_rc" != 0 || "$retry_out" != RETRY_OK:* ]]; then
            case "$retry_out" in
              *_too_short|*_too_long) retry_out+=" (20 to 2000 characters)" ;;
              *_too_few_words) retry_out+=" (at least 3 words)" ;;
              flake_retry_used) retry_out+=" (the one plain retry since the last start by a person was used: diagnose, change something, then --retry diagnosed)" ;;
              change_repeated) retry_out+=" (an earlier retry of this history made the same change or gave the same note: a repeated change is no change)" ;;
              escalated) retry_out+=" (the failure is escalated to a person: a person's start clears it)" ;;
              no_failed_run) retry_out+=" (the last owner run of the epic on this host did not end FAILED)" ;;
            esac
            echo "DISPATCH_REFUSED:${epic_label}:${retry_out:-retry_check_failed}"
            exit 3
          fi
          retry_prior="${retry_out#RETRY_OK:}"
          retry_sha="${retry_prior#*:}"
          retry_prior="${retry_prior%%:*}"
          epic_retry=(--retry-kind "$epic_retry_kind" "--retry-diagnosis=${epic_diag}" --retry-prior-run "$retry_prior")
          [[ "$epic_retry_kind" == diagnosed ]] && epic_retry+=("--retry-change=${epic_change}")
          [[ -n "$epic_note" ]] && epic_retry+=(--retry-note-file "$epic_note" --retry-note-sha "$retry_sha")
        fi
        [[ -n "$epic_item" ]] || epic_item=$(_item_for_issue "$epic" || true)
        if [[ -z "${epic_item:-}" ]]; then
          echo "DISPATCH_REFUSED:${epic_label}:no_epic_item"
          exit 3
        fi
        if [[ -z "$epic_retry_kind" && -z "$epic_audit_fix" ]]; then
          # No --retry: while the epic's history window on this host is open
          # (a FAILED run or a retry run since the last person's start) the
          # start must be a person's (the item at Ready, or --person-start);
          # else a bare dispatch would be a plain retry with no limit. A run
          # index that cannot be read is UNKNOWN (fails closed), and a status
          # that cannot be read is not Ready.
          epic_last=$(CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" python3 "$FSM_RETRY" last-failed --epic "$epic" 2>/dev/null || echo "UNKNOWN")
          if [[ "$epic_last" != NONE ]]; then
            if [[ -n "$epic_person" ]]; then
              epic_retry=(--person-start flag)
            else
              epic_status=$(bash "$PROJECT_QUEUE" get-item "$epic_item" 2>/dev/null | python3 -c "import json,sys
try: print(json.load(sys.stdin).get('status') or '')
except Exception: print('')" 2>/dev/null || true)
              if [[ "$epic_status" == Ready ]]; then
                epic_retry=(--person-start ready)
              else
                echo "DISPATCH_REFUSED:${epic_label}:retry_flag_required (the epic's retry history on this host is open (${epic_last}) and the item is at ${epic_status:-an unknown status}, not Ready: orc uses --retry flake|diagnosed after a diagnosis; a person's start uses --person-start)"
                exit 3
              fi
            fi
          fi
        fi
        epic_canon="$(_host_clone_dir canon)"
        epic_memory="$(_host_clone_dir memory)"
        if [[ ! -d "$epic_canon" || ! -d "$epic_memory" ]]; then
          echo "DISPATCH_REFUSED:${epic_label}:no_canon_or_memory_dir (canon ${epic_canon}, memory ${epic_memory}: one is not a directory; set CFGMS_CANON_DIR and CFGMS_MEMORY_DIR to the host clones)"
          exit 3
        fi
        # A `.git` in the memory folder: the folder is not set up (the git
        # directory must be outside it) or an agent put one there. It is
        # never trusted: moved away when the notes are set up, else refused.
        _memory_git_gate "$epic_label" DISPATCH_REFUSED DISPATCH_NOTE "$epic_memory" || exit 3
        # A new owner needs 1 slot plus the shared review reserve
        # (_capacity_owner_ok); its validators use that reserve (they ask
        # kind `review`, fsm/epic.py).
        if ! cap=$(_capacity_owner_ok); then
          echo "DISPATCH_DEFERRED:${epic_label}:resources (${cap})"
          exit 0
        fi
        _fsm_image_gate "$epic_label" DISPATCH_REFUSED || exit 3
        gate_rc=0; _fsm_unfinished_gate "$epic_label" DISPATCH_SKIPPED DISPATCH_REFUSED --key "$epic_label" --item-id "$epic_item" || gate_rc=$?
        [[ "$gate_rc" == 0 ]] || exit "$(( gate_rc == 3 ? 3 : 0 ))"
        _acquire_lease "$epic_label" "$LEASE_TTL_STORY" "$epic_label" || exit 0
        trap '_release_lease "$epic_label"' ERR
        rc=0; _fsm_launch "$epic_label" epic "$epic" "$epic_label" --item-id "$epic_item" \
          --canon-dir "$epic_canon" --memory-dir "$epic_memory" ${epic_retry[@]+"${epic_retry[@]}"} || rc=$?
        trap - ERR
        # One automatic fix run per person's start: record a person's start in
        # the ledger once the run is launched (not deferred); run.json
        # person_start records it as well.
        if [[ "$rc" == 0 ]] && ! _fsm_log_token DISPATCH_DEFERRED >/dev/null; then
          if [[ -n "$epic_person" ]]; then
            AUDIT_FIX_DIR="${CACHE_DIR}/audit-fix" python3 "$(dirname "$0")/epic_audit.py" \
              person-record "$epic" || true
          fi
        fi
        _fsm_outcome "$rc" "$epic_label" "DISPATCHED_EPIC:${epic}" DISPATCH_REFUSED DISPATCH_DEFERRED \
          "$epic_label"
        ;;
    esac

    # Resource admission gate (before any lease/materialize). Defer if the
    # host has no room for another agent container — RAM/disk 90%, CPU 75%.
    if ! cap=$(_capacity_ok); then
      echo "DISPATCH_DEFERRED:${arg}:resources (${cap})"
      exit 0
    fi

    # Image gate: still before any side effect; a run on a stale image would
    # run another revision of the agent/validator entrypoints than this one.
    _fsm_image_gate "$arg" DISPATCH_REFUSED || exit 3

    # If arg is an item_id (non-numeric), resolve it to the underlying GitHub
    # issue number. A project item linked to a public issue carries `issue_num`;
    # when present we MUST dispatch via the issue-number path so the branch is
    # named feature/story-<issue>-agent. The review sweep (head:feature/story-)
    # and the preflight's branch->issue linkage both depend on that name — an
    # item-id branch is invisible to both (Issue #1700). Only genuine issueless
    # project drafts fall through to the item-id path below.
    resolved_item_id=""
    if [[ ! "$arg" =~ ^[0-9]+$ ]]; then
      resolved_item_id="$arg"
      resolved_issue=$(bash "$PROJECT_QUEUE" get-item "$arg" 2>/dev/null \
        | python3 -c "import json,sys
try: print(json.load(sys.stdin).get('issue_num') or '')
except Exception: print('')" 2>/dev/null || echo "")
      if [[ -n "$resolved_issue" ]]; then
        echo "RESOLVED_ITEM:${arg}:#${resolved_issue}"
        arg="$resolved_issue"
      fi
    fi

    # Phase 1 — resolve identifiers WITHOUT side effects. We must know the
    # item_id so we can claim the story (status -> In Progress) BEFORE the run
    # starts; otherwise a second host's out-of-phase cycle could start the same
    # Ready story before this one records the claim.
    story=""
    issue_for_env=""
    if [[ "$arg" =~ ^[0-9]+$ ]]; then
      story="$arg"
      issue_for_env="$story"
      if [[ -n "$resolved_item_id" ]]; then
        item_id="$resolved_item_id"
      else
        lookup_status="Ready"
        [[ "$DISPATCH_RECOVER" == "1" ]] && lookup_status="In Progress"
        item_id=$(bash "$PROJECT_QUEUE" list-by-status "$lookup_status" 2>/dev/null \
          | jq -r --argjson num "$story" '.[] | select(.issue_num == $num) | .item_id' \
          2>/dev/null || true)
        if [ -z "${item_id:-}" ]; then
          echo "ERROR: story #${story} not found in project queue with ${lookup_status} status" >&2
          exit 1
        fi
      fi
      first_arg="${story}"
      # Dependency gate: no open #NNN in ## Dependencies (preflight applies the
      # same rule; this keeps a direct dispatch from skipping it).
      _deps_gate "$item_id" "$story" "$story" || exit 3
      # An unfinished run for this story is resumed or left alone, never doubled.
      gate_rc=0; _fsm_unfinished_gate "$story" DISPATCH_SKIPPED DISPATCH_REFUSED --key "story-${story}" --item-id "$item_id" || gate_rc=$?
      [[ "$gate_rc" == 0 ]] || exit "$(( gate_rc == 3 ? 3 : 0 ))"
      # No second PR for the story: any open PR, on any branch, that references
      # the issue refuses the launch (a WIP draft is resumed with dispatch-fix).
      _dup_pr_gate "$story" "$story" DISPATCH_REFUSED || exit 3
      # Acquire the story lease before any side effect so a second host's
      # out-of-phase cycle can't dispatch the same existing Ready issue.
      story_lease=$(_item_lease story "$item_id") || { echo "DISPATCH_REFUSED:${story}:lease_key_unavailable"; exit 3; }
      lg=0; _legacy_lease_gate story "$item_id" "$story" DISPATCH_SKIPPED DISPATCH_REFUSED || lg=$?
      [[ "$lg" == 0 ]] || exit "$(( lg == 3 ? 3 : 0 ))"
      _acquire_lease "$story_lease" "$LEASE_TTL_STORY" "${story}" || exit 0
    else
      # Issueless project draft → materialize it into a locked `internal` issue
      # now, then run the rest of dispatch first-class on feature/story-<N>.
      # Since ADR-015, stories materialize at DECOMPOSITION (create-story), so
      # this path only serves `--defer` drafts (security-sensitive bodies held
      # private until dispatch). (The old item-<id> branch path is review-sweep-
      # invisible — Issue #1700 — so we always convert rather than dispatching
      # the draft directly.)
      item_id="$arg"
      _deps_gate "$item_id" "$item_id" || exit 3
      gate_rc=0; _fsm_unfinished_gate "$item_id" DISPATCH_SKIPPED DISPATCH_REFUSED --item-id "$item_id" || gate_rc=$?
      [[ "$gate_rc" == 0 ]] || exit "$(( gate_rc == 3 ? 3 : 0 ))"
      # Acquire the story lease BEFORE materialize — materialize-issue mints a
      # fresh GitHub issue every call, so two racing hosts would otherwise create
      # two issues (+ two branches/runs/PRs) for the same draft.
      story_lease=$(_item_lease story "$item_id") || { echo "DISPATCH_REFUSED:${item_id}:lease_key_unavailable"; exit 3; }
      lg=0; _legacy_lease_gate story "$item_id" "$item_id" DISPATCH_SKIPPED DISPATCH_REFUSED || lg=$?
      [[ "$lg" == 0 ]] || exit "$(( lg == 3 ? 3 : 0 ))"
      _acquire_lease "$story_lease" "$LEASE_TTL_STORY" "${item_id}" || exit 0
      mat=$(bash "$PIPELINE_HELPER" materialize-issue "$item_id" "$(_item_parent_epic "$item_id")" 2>&1) || {
        echo "ERROR: materialize-issue failed for ${item_id}: ${mat}" >&2
        _release_lease "$story_lease"
        exit 1
      }
      story=$(echo "$mat" | grep -oE '#[0-9]+' | tr -d '#' | head -1)
      if [ -z "${story:-}" ]; then
        echo "ERROR: materialize-issue returned no issue number: ${mat}" >&2
        _release_lease "$story_lease"
        exit 1
      fi
      echo "MATERIALIZED_AT_DISPATCH:${item_id}:#${story}"
      issue_for_env="$story"
      first_arg="${story}"
    fi

    # Phase 2 — capability guard (defense in depth; the preflight already filters
    # by host caps). Refuse to dispatch a story whose required execution env this
    # host cannot serve — e.g. a windows-tagged story on the linux orchestrator
    # must not land in a Linux container.
    req_env=$(_requires_env "$item_id" "$issue_for_env")
    req_env="${req_env:-linux}"
    if ! _host_serves_env "$req_env"; then
      _release_lease "$story_lease"
      echo "DISPATCH_REFUSED:${first_arg}:requires ${req_env} env; host caps=${CFGMS_PO_HOST_CAPS:-linux}"
      exit 0
    fi

    # Phase 3 — claim before work. We already hold the story lease (cross-host
    # interlock); this flips the dashboard status. On the rare CLAIM_LOST (status
    # changed by a human or a same-host overlap) release the lease and exit clean.
    if ! _claim_item "$item_id"; then
      _release_lease "$story_lease"
      exit 0
    fi

    # Phase 4 — start the run. Roll the claim back to Ready and free the lease on
    # any failure before the supervisor starts; from the handoff on, the run owns
    # the lease and _fsm_outcome maps its result (rolling the claim back when no
    # run is left working on the story).
    trap 'rc=$?; bash "$PROJECT_QUEUE" update-field "$item_id" status "Ready" >/dev/null 2>&1 || true; bash "$PIPELINE_HELPER" lease-release "$story_lease" >/dev/null 2>&1 || true; echo "ROLLED_BACK:${item_id} -> Ready (dispatch failed before launch, rc=$rc)"; exit "$rc"' ERR
    launch_args=(--item-id "$item_id")
    epic_num=$(_item_parent_epic "$item_id")
    [[ -n "$epic_num" ]] && launch_args+=(--epic "$epic_num")
    rc=0; _fsm_launch "$first_arg" issue "$first_arg" "$story_lease" "${launch_args[@]}" || rc=$?
    trap - ERR
    # Status is already In Progress from the claim in Phase 3.
    _fsm_outcome "$rc" "$first_arg" "DISPATCHED:${first_arg}" DISPATCH_REFUSED DISPATCH_DEFERRED \
      "$story_lease" "$item_id"
    ;;

  claim)
    # Standalone claim primitive for self-dispatch (no-docker, in-session) mode:
    # a host claims a Ready story before working it locally. Acquires the story
    # lease (cross-host interlock) THEN flips Ready->In Progress. The in-session
    # work has no container to release the lease on exit, so §7 must call
    # `po-act.sh release-story <item_id>` once the PR is up (TTL reclaim is the
    # backstop if the session dies). Exit 0 = CLAIMED, 1 = lost/held.
    item_id="${1:?item_id required}"
    # Acquire the cross-host lease first; report contention as CLAIM_LOST so §7's
    # drain loop treats it like any other lost claim.
    story_lease=$(_item_lease story "$item_id") || { echo "CLAIM_LOST:${item_id} (no lease key)"; exit 1; }
    lg=0; _legacy_lease_gate story "$item_id" "$item_id" CLAIM_LOST CLAIM_LOST >/dev/null || lg=$?
    [[ "$lg" == 0 ]] || { echo "CLAIM_LOST:${item_id} (lease held or unreadable: old-form story lease)"; exit 1; }
    acq=$(bash "$PIPELINE_HELPER" lease-acquire "$story_lease" "$LEASE_TTL_STORY" 2>/dev/null || true)
    case "$acq" in
      ACQUIRED:*|RECLAIMED:*) LEASE_HELD="$story_lease" ;;
      *) echo "CLAIM_LOST:${item_id} (lease held: ${acq:-error})"; exit 1 ;;
    esac
    if ! _claim_item "$item_id"; then
      _release_lease "$story_lease"
      exit 1
    fi
    ;;

  release-story)
    # Release a story lease held by a self-dispatch (§7) session — call after the
    # PR is up so another host can pick up review/fix. Idempotent.
    item_id="${1:?item_id required}"
    story_lease=$(_item_lease story "$item_id") || { echo "ERROR: no lease key for ${item_id}"; exit 1; }
    _release_lease "$story_lease"
    # a lease of the old form, made before item leases were hashed
    _release_lease "story-${item_id}"
    echo "RELEASED:${story_lease}"
    ;;

  dispatch-fix)
    pr="${1:?PR number required}"
    [[ "$pr" =~ ^[0-9]+$ ]] || { echo "ERROR: PR number must be numeric, got: ${pr}"; exit 2; }
    if _pr_is_slice "$pr"; then
      echo "DISPATCH_FIX_REFUSED:${pr}:slice_pr_owner_repairs"
      exit 3
    fi
    # External-author gate (Issue #1786): refuse before touching any PR content.
    # Read the head once and bind the trust check to it (Issue #5401). The
    # supervisor re-checks author trust and refuses if the head moved.
    # The same read gives the head branch: a private run's slice branch is
    # refused (keyed_slice_branch).
    _pr_head_gate "$pr" DISPATCH_FIX_REFUSED || exit 3
    if ! "$DISPATCH" check-pr-author "$pr" "$head_sha"; then
      echo "DISPATCH_FIX_REFUSED:${pr}:external_author"
      exit 3
    fi
    # Resource admission gate before claiming the lease.
    if ! cap=$(_capacity_ok); then
      echo "DISPATCH_FIX_DEFERRED:${pr}:resources (${cap})"
      exit 0
    fi
    _fsm_image_gate "$pr" DISPATCH_FIX_REFUSED || exit 3
    # The run reads the spec from the story's project item, never issue text.
    if ! fix_story=$(_pr_story_num "$pr") || ! fix_item=$(_item_for_issue "$fix_story"); then
      echo "DISPATCH_FIX_REFUSED:${pr}:no_story_item"
      exit 3
    fi
    gate_rc=0; _fsm_unfinished_gate "pr-${pr}" DISPATCH_FIX_SKIPPED DISPATCH_FIX_REFUSED --key "pr-${pr}" || gate_rc=$?
    [[ "$gate_rc" == 0 ]] || exit "$(( gate_rc == 3 ? 3 : 0 ))"
    # No other open PR (this one excluded) may reference the story.
    _dup_pr_gate "$fix_story" "$pr" DISPATCH_FIX_REFUSED "$pr" || exit 3
    # Cross-host PR lease — pr-<N> is shared by review/fix/resolve (mutually
    # exclusive ops on one PR). If another host already holds it, skip cleanly.
    _acquire_lease "pr-${pr}" "$LEASE_TTL_PR" "pr-${pr}" || exit 0
    # Release the lease if the launch fails before the run takes it over.
    trap '_release_lease "pr-${pr}"' ERR
    rc=0; _fsm_launch "$pr" fix-pr "$pr" "pr-${pr}" --item-id "$fix_item" || rc=$?
    trap - ERR
    if [[ "$rc" == "0" && "$FSM_LAST_STATUS" == LAUNCHED:* ]]; then
      # Best-effort PR dashboard label once a fix agent actually started. Display
      # only: the cron never reads it. cleanup-stale reconciles it off once no
      # unfinished run holds the PR. REST API, not `gh pr edit --add-label`
      # (that also queries the deprecated Projects-classic field and fails).
      gh api --method POST "repos/${REPO}/issues/${pr}/labels" -f "labels[]=fix-agent" >/dev/null 2>&1 || true
    fi
    _fsm_outcome "$rc" "$pr" "DISPATCHED_FIX:${pr}" DISPATCH_FIX_REFUSED DISPATCH_FIX_DEFERRED "pr-${pr}"
    ;;

  resolve-conflict)
    pr="${1:?PR number required}"
    [[ "$pr" =~ ^[0-9]+$ ]] || { echo "ERROR: PR number must be numeric, got: ${pr}"; exit 1; }
    if _pr_is_slice "$pr"; then
      echo "RESOLVE_CONFLICT_REFUSED:${pr}:slice_pr_owner_repairs"
      exit 3
    fi
    # Subcommand-level author gate (defense in depth — must run before any
    # fetch or launch). Uses #1786's permission-level helper
    # (push/maintain/admin); the supervisor re-checks it at PREPARE.
    # Read the head once and bind the trust check to it (Issue #5401).
    # The same read gives the head branch: a private run's slice branch is
    # refused (keyed_slice_branch).
    _pr_head_gate "$pr" RESOLVE_CONFLICT_REFUSED || exit 3
    if ! "$DISPATCH" check-pr-author "$pr" "$head_sha"; then
      echo "RESOLVE_CONFLICT_REFUSED:${pr}:external_author"
      exit 3
    fi
    # Resource admission gate before claiming the lease.
    if ! cap=$(_capacity_ok); then
      echo "RESOLVE_CONFLICT_DEFERRED:${pr}:resources (${cap})"
      exit 0
    fi
    _fsm_image_gate "$pr" RESOLVE_CONFLICT_REFUSED || exit 3
    if ! fix_story=$(_pr_story_num "$pr") || ! fix_item=$(_item_for_issue "$fix_story"); then
      echo "RESOLVE_CONFLICT_REFUSED:${pr}:no_story_item"
      exit 3
    fi
    gate_rc=0; _fsm_unfinished_gate "pr-${pr}" RESOLVE_CONFLICT_SKIPPED RESOLVE_CONFLICT_REFUSED --key "pr-${pr}" || gate_rc=$?
    [[ "$gate_rc" == 0 ]] || exit "$(( gate_rc == 3 ? 3 : 0 ))"
    # No other open PR (this one excluded) may reference the story.
    _dup_pr_gate "$fix_story" "$pr" RESOLVE_CONFLICT_REFUSED "$pr" || exit 3
    # Cross-host PR lease (same pr-<N> key as review/fix — they never run together
    # on one PR). Skip cleanly if another host holds it.
    _acquire_lease "pr-${pr}" "$LEASE_TTL_PR" "pr-${pr}" || exit 0
    trap '_release_lease "pr-${pr}"' ERR
    rc=0; _fsm_launch "$pr" resolve-conflict "$pr" "pr-${pr}" --item-id "$fix_item" || rc=$?
    trap - ERR
    _fsm_outcome "$rc" "$pr" "DISPATCHED_RESOLVE_CONFLICT:${pr}" RESOLVE_CONFLICT_REFUSED \
      RESOLVE_CONFLICT_DEFERRED "pr-${pr}"
    ;;

  close-merged)
    issue="${1:?issue number required}"
    pr="${2:?PR number required}"
    msg="Closed by merged PR #${pr}. PR body was missing the \`Fixes #${issue}\` keyword so GitHub did not auto-close."
    gh issue close "$issue" --repo "$REPO" --comment "$msg" >/dev/null
    echo "CLOSED:$issue via PR #$pr"
    ;;

  _resolved-helpers)
    # Hidden test hook (Issue #5386): print where this copy resolved its helpers.
    echo "DISPATCH=${DISPATCH}"
    echo "PREFLIGHT=${PREFLIGHT}"
    echo "PROJECT_QUEUE=${PROJECT_QUEUE}"
    echo "PIPELINE_HELPER=${PIPELINE_HELPER}"
    ;;

  enqueue)
    # enqueue <PR> [<story>] [--head <sha>]
    #   --head <sha>: the commit that was reviewed. The merge is refused when
    #   the pull request head is another commit. Required for a slice and for
    #   a pull request with no story (no_story_pr_needs_reviewed_head).
    pr="${1:?PR number required}"
    shift
    story=""
    reviewed_head=""
    head_given=false
    while [ $# -gt 0 ]; do
      case "$1" in
        --head)
          head_given=true
          reviewed_head="${2:-}"
          shift
          if [ $# -gt 0 ]; then shift; fi
          ;;
        *)
          if [ -z "$story" ]; then story="$1"; fi   # the first one, as before
          shift
          ;;
      esac
    done
    if $head_given && [[ ! "$reviewed_head" =~ ^[0-9a-f]{40}$ ]]; then
      echo "ENQUEUE_REFUSED:${pr}:bad_head_argument"
      exit 3
    fi
    # A slice of an owner-run epic (fsm/epic.py).
    #  - It has no story. A closing reference would close the epic when the
    #    slice merges, and would hand the PR to the fix cycle. A story argument
    #    is dropped, not refused: the merge is still wanted.
    #  - Its owner can push a new round at any time, also while a reviewer
    #    works. So the merge must name the commit that was reviewed.
    #  - A closing reference already in the pull request is refused.
    # The branch is read once here and a failed read refuses: "not a slice"
    # must be known, not assumed, before a story's closing reference is written.
    enqueue_is_slice=false
    enqueue_branch=$(gh pr view "$pr" --repo "$REPO" --json headRefName --jq .headRefName 2>/dev/null || echo "")
    if [ -z "$enqueue_branch" ]; then
      echo "ENQUEUE_REFUSED:${pr}:branch_unknown"
      exit 3
    fi
    # A name in the feature/slice- space that is not the exact keyed form
    # takes no story or no-story way: refused (a story argument would write a
    # closing reference into the body).
    if _keyed_slice_branch "$enqueue_branch" \
       && [[ "$(resolve_pr_story_or_item "$enqueue_branch" "")" != KEYED:* ]]; then
      echo "ENQUEUE_REFUSED:${pr}:keyed_slice_branch"
      exit 3
    fi
    # Capture the head SHA ONCE, judge trust against that exact SHA, and bind
    # the merge to it with --match-head-commit. The trust check is passed this
    # SHA so it cannot re-read a different head (an author swapping heads
    # between capture and check); a push after the check cannot be merged.
    # Fail closed if the head cannot be read.
    head_sha=$(gh pr view "$pr" --repo "$REPO" --json headRefOid --jq .headRefOid 2>/dev/null || echo "")
    if [[ ! "$head_sha" =~ ^[0-9a-f]{40}$ ]]; then
      echo "ENQUEUE_REFUSED:${pr}:head_unknown"
      exit 3
    fi
    # The merge below is bound to head_sha (--match-head-commit). With --head
    # it must also be the commit that was reviewed.
    if [ -n "$reviewed_head" ] && [ "$reviewed_head" != "$head_sha" ]; then
      echo "ENQUEUE_REFUSED:${pr}:head_moved_since_review"
      exit 3
    fi
    # TOCTOU re-check: verify author trust at enqueue time (Issue #1786).
    # Even if review-pr passed earlier, labels or collaborator status may have
    # changed between review and merge. Fail-closed: refuse if not internal.
    # It comes before anything else is read about the PR: an untrusted PR is
    # told external_author, and its body, files and class are not read.
    if ! "$DISPATCH" check-pr-author "$pr" "$head_sha"; then
      echo "ENQUEUE_REFUSED:${pr}:external_author"
      exit 3
    fi
    # The PR validator (scripts/fsm/DESIGN.md §7.1): the commit status
    # `validator` must be success on the head the merge is bound to. Read only
    # while the gate is live (validator_gate_live: the host file
    # ~/.config/cfgms/validator-gate, or CFGMS_VALIDATOR_GATE=1); during the
    # soak enqueue does not change.
    if validator_gate_live; then
      enqueue_validator=$(gh api "repos/${REPO}/commits/${head_sha}/status" \
        --jq '[.statuses[]? | select(.context == "validator") | .state][0] // "none"' 2>/dev/null \
        || echo "unreadable")
      if [[ ! "$enqueue_validator" =~ ^[a-z_]{1,20}$ ]]; then
        enqueue_validator="unreadable"
      fi
      if [ "$enqueue_validator" != "success" ]; then
        echo "ENQUEUE_REFUSED:${pr}:validator_${enqueue_validator}"
        exit 3
      fi
    fi
    # A pull request with no story (agent-dispatch.sh review-pr, no-story
    # prompt): no story argument, no story or item branch, no closing
    # reference that GitHub reads (any keyword form). Its review names the
    # commit it judged, so the merge must name it too: without --head it is
    # refused. Its class (no_story_class.py) is checked below, at the head.
    # A failed body or closing-reference read counts as "no story".
    enqueue_no_story=false
    # A Dependabot PR merges only as a no-story PR of class dependency: never
    # with a story argument, and no story is read from its body (upstream
    # text) or its closing references. A failed author read refuses.
    if ! enqueue_author=$(gh pr view "$pr" --repo "$REPO" --json author --jq '.author.login // ""' 2>/dev/null) \
       || [ -z "$enqueue_author" ]; then
      echo "ENQUEUE_REFUSED:${pr}:author_unknown"
      exit 3
    fi
    enqueue_dependabot=false
    if _is_dependabot_login "$enqueue_author"; then
      enqueue_dependabot=true
      if [ -n "$story" ]; then
        echo "ENQUEUE_REFUSED:${pr}:dependabot_pr_takes_no_story (enqueue <PR> --head <sha>)"
        exit 3
      fi
      enqueue_no_story=true
    elif [ -z "$story" ]; then
      enqueue_body=$(gh pr view "$pr" --repo "$REPO" --json body --jq .body 2>/dev/null || echo "")
      if [[ "$(resolve_pr_story_or_item "$enqueue_branch" "$enqueue_body")" == "REFUSED:no_story_link" ]]; then
        enqueue_closing=$(_closing_issue_numbers "$pr" || true)
        if ! grep -qE '^[1-9][0-9]*$' <<< "$enqueue_closing"; then
          enqueue_no_story=true
        fi
      fi
    fi
    # The ADR rule (agent-dispatch.sh _adr_guard), on every way: a PR from an
    # adr/ branch (any case) merges only as a no-story PR of class approval (a
    # person's release), never with a story argument, a story or item branch,
    # a slice or a closing reference. Its class is checked again below.
    enqueue_adr_touches=""
    if _adr_branch "$enqueue_branch"; then
      enqueue_adr_touches=$(_pr_touches_adr "$pr")
      # The file list is read by PR number, after head_sha was read. A push
      # in between would bind the merge to head_sha but the check to another
      # head: read the head again and refuse on any change.
      enqueue_adr_head=$(gh pr view "$pr" --repo "$REPO" --json headRefOid --jq .headRefOid 2>/dev/null || echo "")
      if [[ "$enqueue_adr_head" != "$head_sha" ]]; then
        echo "ENQUEUE_REFUSED:${pr}:head_moved_during_adr_check"
        exit 3
      fi
    fi
    enqueue_adr=$(_adr_guard "$enqueue_branch" "$enqueue_adr_touches" "$enqueue_no_story")
    if [[ "$enqueue_adr" != "ok" ]]; then
      echo "ENQUEUE_REFUSED:${pr}:${enqueue_adr}"
      exit 3
    fi
    if $enqueue_no_story && [ -z "$reviewed_head" ]; then
      echo "ENQUEUE_REFUSED:${pr}:no_story_pr_needs_reviewed_head (enqueue <PR> --head <sha>)"
      exit 3
    fi
    # KEYED:<T>:<n> (feature/slice-<T>-<n>, a slice of a private run) is a
    # slice in every rule here: no story argument, no closing reference.
    enqueue_resolved=$(resolve_pr_story_or_item "$enqueue_branch" "")
    if [[ "$enqueue_resolved" == SLICE:* || "$enqueue_resolved" == KEYED:* ]]; then
      enqueue_is_slice=true
      if [ -n "$story" ]; then
        echo "ENQUEUE_NOTE:${pr}:slice_pr_story_argument_ignored"
        story=""
      fi
      if [ -z "$reviewed_head" ]; then
        echo "ENQUEUE_REFUSED:${pr}:slice_pr_needs_reviewed_head (enqueue <PR> --head <sha>)"
        exit 3
      fi
      # GraphQL: `gh pr view --json` has no closingIssuesReferences field in
      # every gh version (2.45 has none).
      closes=$(gh api graphql \
        -f query='query($pr: Int!) { repository(owner: "cfg-is", name: "cfgms") { pullRequest(number: $pr) { closingIssuesReferences(first: 1) { totalCount } } } }' \
        -F pr="$pr" --jq '.data.repository.pullRequest.closingIssuesReferences.totalCount' 2>/dev/null || echo "")
      if [ "$closes" != "0" ]; then
        echo "ENQUEUE_REFUSED:${pr}:slice_pr_closes_an_issue (${closes:-unreadable})"
        exit 3
      fi
    fi
    # A no-story PR: its class at this head. auto: the agent review decides.
    # claude_dir (the tooling pointer and .md files under .claude/ outside any
    # hooks/ folder whose frontmatter block is the same at base and head): two
    # independent clean agent reviews of this head started with the current
    # PR body, read from the host's review records (review_record.py), never
    # from GitHub; a FAIL recorded for this head and body refuses, and runs
    # started with an older body count for nothing. approval (anything else
    # under .claude/: settings, hooks/ folders, non-.md files, a changed
    # frontmatter block; ADRs, product intent,
    # docs/development/): a person must have released this head
    # (human-reviewed:ok by a push+ collaborator who approved it). A person's
    # release also stands against an agent FAIL: for approval enqueue reads
    # no verdict. dependency (only dependency manifests): the Dependabot
    # app's PR at this head (_dependabot_pr_trusted), else product code; then
    # one clean recorded review run of this head and no FAIL, both with the
    # current PR body. A body that cannot be read refuses (pr_body_unknown).
    if $enqueue_no_story; then
      # The first line only (no `| head`: under pipefail its early close kills the script).
      enqueue_check=$(_no_story_files_check "$pr" "$head_sha")
      enqueue_class="${enqueue_check%%$'\n'*}"
      enqueue_adr=$(_adr_guard "$enqueue_branch" "$enqueue_adr_touches" true "$enqueue_class")
      if [[ "$enqueue_adr" != "ok" ]]; then
        echo "ENQUEUE_REFUSED:${pr}:${enqueue_adr}"
        exit 3
      fi
      if $enqueue_dependabot && [[ "$enqueue_class" != "dependency "* ]]; then
        echo "ENQUEUE_REFUSED:${pr}:dependabot_pr_not_dependency_class (${enqueue_class})"
        exit 3
      fi
      case "$enqueue_class" in
        "auto "*) ;;
        "claude_dir "*)
          if ! enqueue_body_sha=$(_pr_body_sha256 "$pr"); then
            echo "ENQUEUE_REFUSED:${pr}:pr_body_unknown"
            exit 3
          fi
          enqueue_reviews=$(_review_record_count "$pr" "$head_sha" "$enqueue_body_sha")
          if [[ ! "$enqueue_reviews" =~ ^pass=([0-9]+)\ fail=([0-9]+)$ ]]; then
            echo "ENQUEUE_REFUSED:${pr}:claude_dir_review_records_unknown (at ${head_sha:0:7})"
            exit 3
          fi
          enqueue_pass="${BASH_REMATCH[1]}"
          enqueue_fail="${BASH_REMATCH[2]}"
          if [[ "$enqueue_fail" != "0" ]]; then
            echo "ENQUEUE_REFUSED:${pr}:claude_dir_needs_two_clean_reviews (have ${enqueue_pass} at ${head_sha:0:7})"
            echo "  ${enqueue_fail} review run(s) FAILED this head with this PR body; a FAIL blocks it. A new commit or a body edit gets new reviews."
            exit 3
          fi
          if (( enqueue_pass < 2 )); then
            echo "ENQUEUE_REFUSED:${pr}:claude_dir_needs_two_clean_reviews (have ${enqueue_pass} at ${head_sha:0:7})"
            exit 3
          fi
          ;;
        "dependency "*)
          if ! _dependabot_pr_trusted "$pr" "$head_sha"; then
            echo "ENQUEUE_REFUSED:${pr}:no_story_product_code (${enqueue_class#dependency }): only the Dependabot app's manifest-only PR merges without an issue"
            exit 3
          fi
          if ! enqueue_body_sha=$(_pr_body_sha256 "$pr"); then
            echo "ENQUEUE_REFUSED:${pr}:pr_body_unknown"
            exit 3
          fi
          enqueue_reviews=$(_review_record_count "$pr" "$head_sha" "$enqueue_body_sha")
          if [[ ! "$enqueue_reviews" =~ ^pass=([0-9]+)\ fail=([0-9]+)$ ]]; then
            echo "ENQUEUE_REFUSED:${pr}:dependency_review_records_unknown (at ${head_sha:0:7})"
            exit 3
          fi
          if [[ "${BASH_REMATCH[2]}" != "0" || "${BASH_REMATCH[1]}" -lt 1 ]]; then
            echo "ENQUEUE_REFUSED:${pr}:dependency_needs_one_clean_review (have ${BASH_REMATCH[1]} at ${head_sha:0:7}, ${BASH_REMATCH[2]} FAILED)"
            exit 3
          fi
          ;;
        "approval "*)
          # The release must come from an account other than this token's:
          # every agent holds this token and could label and approve with it.
          enqueue_labels=$(gh pr view "$pr" --repo "$REPO" --json labels --jq '.labels[].name' 2>/dev/null || echo "")
          if ! _human_release_ok "$pr" "$enqueue_labels" "$head_sha" not_token_account; then
            echo "ENQUEUE_REFUSED:${pr}:no_story_needs_human_release (${enqueue_class#approval }): a maintainer with another account applies human-reviewed:ok and approves this head; or the repository owner merges it in GitHub after reading it"
            exit 3
          fi
          ;;
        "product_code "*) echo "ENQUEUE_REFUSED:${pr}:no_story_product_code (${enqueue_class#product_code })"; exit 3 ;;
        "bad_mode "*) echo "ENQUEUE_REFUSED:${pr}:no_story_bad_mode (${enqueue_class#bad_mode })"; exit 3 ;;
        *) echo "ENQUEUE_REFUSED:${pr}:no_story_files_unknown"; exit 3 ;;
      esac
      # A moved tooling pointer: the same check as review-pr, at this head.
      if [[ "$enqueue_check" == *$'\n'"tooling=yes" ]]; then
        enqueue_base=$(gh api "repos/${REPO}/pulls/${pr}" --jq '.base.sha' 2>/dev/null || echo "")
        case "$(_tooling_pointer_check "$enqueue_base" "$head_sha")" in
          ok) ;;
          not_on_main) echo "ENQUEUE_REFUSED:${pr}:tooling_pointer_not_on_main"; exit 3 ;;
          not_forward) echo "ENQUEUE_REFUSED:${pr}:tooling_pointer_not_forward"; exit 3 ;;
          *) echo "ENQUEUE_REFUSED:${pr}:tooling_pointer_unknown"; exit 3 ;;
        esac
      fi
    fi
    # Only PRs based on the base branch (CFGMS_BASE_BRANCH) go through the
    # pipeline's merge path (Issue #4693). The base branch is the only branch
    # with a merge queue; on any other base, `gh pr merge --squash` merges
    # immediately with no queue re-validation (and a release/* base has no PR
    # CI at all). Release and backport PRs are merged by a human. Fail closed
    # if the base cannot be read.
    base=$(gh pr view "$pr" --repo "$REPO" --json baseRefName --jq .baseRefName 2>/dev/null || echo "")
    if [ "$base" != "$CFGMS_BASE_BRANCH" ]; then
      echo "ENQUEUE_REFUSED:${pr}:base_not_${CFGMS_BASE_BRANCH}_${base:-unknown}"
      exit 3
    fi
    # A protected head is never merged through the queue, whatever the base:
    # with base main, a develop or release/* head would otherwise pass the base
    # check (the same rule as rebase-pr.sh and agent-dispatch.sh create-clone-pr).
    if [[ "$enqueue_branch" == "$CFGMS_BASE_BRANCH" || "$enqueue_branch" == "develop" \
          || "$enqueue_branch" == "main" || "$enqueue_branch" == release/* ]]; then
      echo "ENQUEUE_REFUSED:${pr}:protected_head_${enqueue_branch}"
      exit 3
    fi
    # If a story is provided, ensure the PR body contains a GitHub auto-close
    # keyword for that issue. Dev agents miss this ~85% of the time, leaving
    # orphan issues that stay open after the PR merges. Patching here is cheap
    # (a body edit doesn't trigger CI) and runs at the last gate before the
    # merge queue, so it's the right choke point.
    if [ -n "$story" ]; then
      body=$(gh pr view "$pr" --repo "$REPO" --json body --jq .body 2>/dev/null || echo "")
      if ! grep -qE "(^|[[:space:]])(Fixes|Closes|Resolves) #${story}\b" <<< "$body"; then
        printf 'Fixes #%s\n\n%s' "$story" "$body" \
          | gh pr edit "$pr" --repo "$REPO" --body-file - >/dev/null
        echo "PATCHED_FIXES:$pr (added Fixes #${story})"
      fi
    fi
    # Retry up to 3 times with 5s backoff; transient enqueue rejections happen
    # when GitHub's gate sees CI re-runs, stale branch-protection cache, or
    # queue saturation. After the call, verify the PR is actually in flight —
    # `gh pr merge --squash` exiting 0 is necessary but not sufficient: a PR
    # whose auto-merge was armed with MERGE stayed that way after this call
    # and was never admitted to the queue (cfg-is/cfgms#5998).
    squash_enqueue() {
      local attempt out
      for attempt in 1 2 3; do
        out=$(gh pr merge "$pr" --repo "$REPO" --squash --match-head-commit "$head_sha" 2>&1) && return 0
        echo "$out" | grep -qi "already queued" && { echo "ALREADY_QUEUED:$pr"; exit 0; }
        [ "$attempt" -lt 3 ] && sleep 5
      done
      return 0
    }
    # Verify-after state, from ONE GraphQL read of the PR: "queued" when it
    # has a mergeQueueEntry, else the armed auto-merge method (SQUASH, MERGE,
    # REBASE), else "none". Only "queued" and "SQUASH" are landing paths.
    # The base branch's merge queue accepts SQUASH only, so auto-merge armed with
    # MERGE or REBASE is never admitted to the queue — GitHub does not say so.
    enqueue_state() {
      gh api graphql \
        -f query='query($pr: Int!) { repository(owner: "cfg-is", name: "cfgms") { pullRequest(number: $pr) { mergeQueueEntry { position } autoMergeRequest { mergeMethod } } } }' \
        -F pr="$pr" \
        --jq '.data.repository.pullRequest | if .mergeQueueEntry != null then "queued" elif .autoMergeRequest != null then (.autoMergeRequest.mergeMethod // "unknown") else "none" end' \
        2>/dev/null || echo "unreadable"
    }
    squash_enqueue
    state=$(enqueue_state)
    # A slice or a no-story PR must not wait with auto-merge armed: a later
    # push (an owner's new round, or anyone with the token) would then ride
    # the arming into the base branch with no review of that commit. Queued, or not
    # at all. The state is read up to three times: GitHub may need a moment
    # to show the queue entry.
    if $enqueue_is_slice || $enqueue_no_story; then
      not_queued="slice_pr_not_queued"
      $enqueue_no_story && not_queued="no_story_pr_not_queued"
      for _ in 1 2; do
        [ "$state" = "queued" ] && break
        sleep 3
        state=$(enqueue_state)
      done
      if [ "$state" != "queued" ]; then
        if gh pr merge "$pr" --repo "$REPO" --disable-auto >/dev/null 2>&1; then
          echo "ENQUEUE_REFUSED:${pr}:${not_queued} (state ${state}; auto-merge disarmed; a queue entry, if there is one, stays)"
        else
          echo "ENQUEUE_REFUSED:${pr}:${not_queued} (state ${state}; disarm of auto-merge FAILED: run po-act.sh dequeue ${pr})"
        fi
        exit 3
      fi
    fi
    case "$state" in
      MERGE|REBASE|unknown)
        # Auto-merge armed with a method the queue rejects: disarm it, arm
        # SQUASH once, and re-verify.
        wrong_method="$state"
        gh pr merge "$pr" --repo "$REPO" --disable-auto >/dev/null 2>&1 || true
        squash_enqueue
        state=$(enqueue_state)
        if [ "$state" = "queued" ] || [ "$state" = "SQUASH" ]; then
          echo "AUTOMERGE_METHOD_FIXED:${pr}:${wrong_method}->SQUASH"
        else
          echo "ENQUEUE_FAILED:$pr (auto-merge method ${wrong_method} not accepted by the SQUASH-only merge queue; still ${state} after disable and squash retry)" >&2
          exit 1
        fi
        ;;
    esac
    case "$state" in
      queued|SQUASH) echo "ENQUEUED:$pr" ;;
      none)
        echo "ENQUEUE_FAILED:$pr (not in merge queue, no auto-merge after 3 attempts)" >&2
        exit 1 ;;
      *)
        echo "ENQUEUE_FAILED:$pr (enqueue state ${state})" >&2
        exit 1 ;;
    esac
    ;;

  dequeue)
    pr="${1:?PR number required}"
    pr_id=$(gh pr view "$pr" --repo "$REPO" --json id -q .id)
    # Auto-merge too: an armed pull request is queued again by GitHub when its
    # checks pass. Not armed is not an error.
    gh pr merge "$pr" --repo "$REPO" --disable-auto >/dev/null 2>&1 || true
    # Not in the queue is not an error either (the preflight's
    # dequeue_unreviewed is also given for "armed, not queued").
    gh api graphql \
      -f query='mutation($prId: ID!) { dequeuePullRequest(input: {id: $prId}) { mergeQueueEntry { state } } }' \
      -F prId="$pr_id" >/dev/null 2>&1 || true
    # Both calls may fail for a good reason, so the result is read, not assumed.
    dq_state=$(gh api graphql \
      -f query='query($pr: Int!) { repository(owner: "cfg-is", name: "cfgms") { pullRequest(number: $pr) { mergeQueueEntry { position } autoMergeRequest { mergeMethod } } } }' \
      -F pr="$pr" \
      --jq '.data.repository.pullRequest | if .mergeQueueEntry != null then "queued" elif .autoMergeRequest != null then "armed" else "none" end' \
      2>/dev/null || echo "unreadable")
    if [ "$dq_state" != "none" ]; then
      echo "DEQUEUE_FAILED:$pr (still ${dq_state})" >&2
      exit 1
    fi
    echo "DEQUEUED:$pr"
    ;;

  diagnose)
    # A PR's statusCheckRollup describes its own head. A merge-queue failure runs
    # against the merge-group commit on a gh-readonly-queue branch and never
    # appears there, so a PR evicted from the queue used to report
    # "no_failing_jobs" while a real failure sat one ref away -- measured on PR
    # #3139, evicted twice by a Windows-only test with diagnose returning nothing
    # both times. Head first (unchanged); merge-group only as a fallback, so the
    # common case costs no extra API calls.
    pr="${1:?PR number required}"
    # `|| true` is load-bearing. This file runs under `set -euo pipefail`, and
    # when a PR has no failing check `grep` matches nothing and exits 1, which
    # pipefail turns into a failed assignment and `set -e` turns into an abort --
    # so the "no_failing_jobs" branch below was UNREACHABLE and diagnose exited 1
    # printing nothing at all. That, not merge-group blindness alone, is why
    # diagnose "returns empty": it never got past this line on a green head.
    job_ids=$(gh pr view "$pr" --repo "$REPO" --json statusCheckRollup \
      -q '.statusCheckRollup[]? | select(.conclusion == "FAILURE") | .detailsUrl' \
      | grep -oE '/job/[0-9]+' | grep -oE '[0-9]+' | sort -u || true)
    if [ -n "$job_ids" ]; then
      for jid in $job_ids; do
        echo "=== job $jid ==="
        gh api "repos/${REPO}/actions/jobs/${jid}/logs" 2>/dev/null \
          | grep -iE "^\S+Z (--- FAIL|FAIL\s|panic:|Error:)" \
          | head -15 || true
      done
      exit 0
    fi

    mq_runs=$(gh run list --repo "$REPO" --event merge_group --limit 100 \
      --json databaseId,headBranch,conclusion,workflowName 2>/dev/null \
      | _mq_failed_runs_for_pr "$pr")
    if [ -z "$mq_runs" ]; then
      # Distinguishing these two is the point: "clean everywhere" and "the
      # failure is on a ref this command never looked at" used to print the same
      # line, which is what made #3139 opaque.
      echo "no_failing_jobs (head clean; no failing merge-group run for pr-${pr})"
      exit 0
    fi
    while IFS="$(printf '\t')" read -r rid wf; do
      [ -n "$rid" ] || continue
      echo "=== merge-group run $rid (${wf}) ==="
      mq_jobs=$(gh api "repos/${REPO}/actions/runs/${rid}/jobs" 2>/dev/null | _failed_job_ids)
      if [ -z "$mq_jobs" ]; then
        echo "  (run failed but reported no failing job — check the run's own annotations)"
        continue
      fi
      for jid in $mq_jobs; do
        echo "--- job $jid ---"
        gh api "repos/${REPO}/actions/jobs/${jid}/logs" 2>/dev/null \
          | grep -iE "^\S+Z (--- FAIL|FAIL\s|panic:|Error:)" \
          | head -15 || true
      done
    done <<EOF
$mq_runs
EOF
    ;;

  pr-failure)
    # Read-only report on a red PR (cfgms-tooling #151); the logic is in pr_failure.py.
    python3 "$(dirname "$0")/pr_failure.py" --repo "$REPO" --base "$CFGMS_BASE_BRANCH" "$@"
    ;;

  rerun)
    pr="${1:?PR number required}"
    comment="${2:-}"
    if [ -n "$comment" ]; then _private_marker_refuse rerun "$comment" || exit 1; fi
    # A comment on a keyed slice passes the public-text guard of its run
    # (lib/public-text-check.py: the check of the publish path). A hit or a
    # guard that cannot run refuses before anything is re-run or posted.
    if [ -n "$comment" ]; then _keyed_comment_refuse rerun "$pr" "$comment" || exit 1; fi
    # Same pipefail trap as `diagnose` above: without `|| true` a PR with nothing
    # failing aborts here instead of reaching the no_failing_runs branch.
    # The validator status is not a workflow: a re-run cannot clear it
    # (agent-dispatch.sh validate-pr runs it again).
    run_ids=$(gh pr view "$pr" --repo "$REPO" --json statusCheckRollup \
      -q '.statusCheckRollup[]? | select((.context // .name // "") != "validator") | select(.conclusion == "FAILURE") | .detailsUrl' \
      | grep -oE '/runs/[0-9]+' | grep -oE '[0-9]+' | sort -u || true)
    if [ -z "$run_ids" ]; then
      echo "no_failing_runs"
      exit 0
    fi
    for rid in $run_ids; do
      gh run rerun --repo "$REPO" "$rid" --failed >/dev/null 2>&1 || true
      echo "RERUN:$rid"
    done
    if [ -n "$comment" ]; then
      printf '%s\n' "$comment" | gh pr comment "$pr" --repo "$REPO" --body-file - >/dev/null
      echo "COMMENT_POSTED:$pr"
    fi
    ;;

  log)
    target="${1:?issue/epic number required}"
    body="${2:?message required (use - to read stdin)}"
    ts=$(date -u +"%Y-%m-%d %H:%MZ")
    if [ "$body" = "-" ]; then
      body=$(cat)
    fi
    _private_marker_refuse log "$body" || exit 1
    _keyed_target_refuse LOG_REFUSED "$target" || exit 3
    printf '## PO cycle — %s\n\n%s\n' "$ts" "$body" \
      | gh issue comment "$target" --repo "$REPO" --body-file - >/dev/null
    echo "LOGGED:$target"
    ;;

  merge-queue)
    gh api graphql \
      -f query='query($branch: String!) { repository(owner: "cfg-is", name: "cfgms") { mergeQueue(branch: $branch) { entries(first: 50) { nodes { position state enqueuedAt pullRequest { number title } } } } } }' \
      -f branch="$CFGMS_BASE_BRANCH" \
      -q '.data.repository.mergeQueue.entries.nodes'
    ;;

  sync)
    # Fast-forward the local base-branch checkout (CFGMS_BASE_BRANCH) so the
    # cycle runs current pipeline scripts. Refuses on a dirty tree or another
    # branch, and never creates a merge commit. Must run BEFORE preflight as
    # its own process — never inside preflight, since the script must not
    # rewrite itself mid-run.
    repo_root="$(cd "$(dirname "$0")/../../.." && pwd)"
    branch=$(git -C "$repo_root" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "")
    if [ "$branch" != "$CFGMS_BASE_BRANCH" ]; then
      echo "SYNC_SKIP:on branch ${branch:-unknown} (not ${CFGMS_BASE_BRANCH})"
      exit 0
    fi
    if ! git -C "$repo_root" diff --quiet --ignore-submodules HEAD 2>/dev/null; then
      echo "SYNC_SKIP:working tree dirty — not pulling"
      exit 0
    fi
    if out=$(git -C "$repo_root" pull --ff-only origin "$CFGMS_BASE_BRANCH" 2>&1); then
      echo "$out" | tail -1
      echo "SYNC_OK"
    else
      echo "SYNC_FAILED:$out" >&2
      exit 1
    fi
    ;;

  notes-sync)
    # Commit and push what owners wrote into the shared notes folder: one
    # `memory-sync.py once`. Its checks (allow-list, secret scan, quarantine)
    # are memory-sync.py's own; this only starts it and says what happened.
    # One host runs notes-sync. Two hosts that push the same notes are not
    # supported: the second sees `behind` and does not merge.
    #   NOTES_SYNC_SKIPPED:no_memory_dir (<path>)   exit 0  no folder on this host
    #   NOTES_SYNC_SKIPPED:already_running          exit 0  another memory-sync.py holds
    #                                               the lock (its exit code 75): its
    #                                               run does the work
    #   NOTES_SYNC_REFUSED:state_dir_in_folder (...)  exit 3  the state directory and
    #                                               the folder overlap (one in the other)
    #   NOTES_SYNC_REFUSED:not_detached (<what>)    exit 3  there is no usable git
    #                                               directory outside the folder. The
    #                                               text names `po-act.sh notes-setup`.
    #                                               It never names `detach`: that
    #                                               would make an agent-written `.git`
    #                                               the host's git directory.
    #   NOTES_SYNC_NOTE:git_entry_in_folder (<path>)        an extra line before the
    #                                               last one: the git directory is in
    #                                               place and the folder has a `.git`
    #                                               entry too. An owner can write the
    #                                               folder, so this must not stop the
    #                                               save for all: memory-sync.py moves
    #                                               the entry into its quarantine (an
    #                                               alert), the sync runs, and the last
    #                                               line is ATTENTION.
    #   NOTES_SYNC_OK:committed=<n>:unpushed=0:behind=0:alerts=0:refused=0:pending=<n>   exit 0
    #   NOTES_SYNC_ATTENTION:committed=<n>:unpushed=<n>:behind=<n>:alerts=<n>:refused=<n>:pending=<n>[:pending_calls=<n>][:fetch=failed]
    #                                               exit 0  a number other than
    #                                               committed and pending is not 0,
    #                                               notes waited 3 calls in a row
    #                                               (pending_calls), the fetch
    #                                               failed, or the NOTE line was
    #                                               printed
    # pending: notes not read, or read and changed but not committed, and
    # removals not committed in this call; they wait for the next call. One
    # call reads at most memory-sync.py's READ_BUDGET (64 MiB) and commits at
    # most BATCH_SIZE (500), both in a fair order: the groups of the paths
    # (areas/<x>, held/<x>) that wait since the oldest call first, at most 100
    # new groups a call, one path of each group in turn. pending above 0
    # alone is normal progress (OK); from the 3rd call in a row that ends with
    # pending above 0 the line is ATTENTION and ends with pending_calls=<n>,
    # and one alert (budget_exhausted or batch_full) names the groups that
    # used the most of that call.
    #   NOTES_SYNC_FAILED:exit_<rc>                 exit 1  memory-sync.py failed
    #   NOTES_SYNC_FAILED:no_result                 exit 1  it ended with 0 and wrote
    #                                               no usable result file
    #   NOTES_SYNC_FAILED:state_dir (<path>)        exit 1  no result file can be made
    #   NOTES_SYNC_FAILED:timeout_<secs>s           exit 1  memory-sync.py ran longer
    #                                               than CFGMS_NOTES_SYNC_TIMEOUT_SECS
    #                                               (default 300) and was stopped
    # origin/main is fetched first (host config for the login), so the numbers
    # are about the remote as it is now, not about what this host pushed last.
    # committed: commits made by this call. unpushed: origin/main..HEAD after
    # it. behind: HEAD..origin/main (commits on the remote that this host does
    # not have; nothing is merged). alerts: the alerts of this call. refused:
    # the entries held back NOW (memory-sync.py walk_tree: a path that is not
    # a note, a link, a file too large or unreadable, a folder that cannot be
    # read or is too deep, a `.git` that could not be moved, a walk that
    # stopped at its entry limit). git never reads the folder: memory-sync.py
    # reads each note itself and writes the blobs.
    # alerts and refused come from memory-sync.py's result file, never from
    # its log text (that holds file names that agents chose). A refused file
    # that stays in the folder gives an alert one time, and it is in refused
    # on every call, so every call says ATTENTION while it is there.
    # fetch=failed: the remote could not be read, so unpushed and behind are
    # from the last time it could.
    _notes_paths
    notes_py="${CFGMS_TEST_MEMORY_SYNC:-$(cd "$(dirname "$0")" && pwd)/memory-sync.py}"
    if [[ ! -d "$notes_dir" ]]; then
      echo "NOTES_SYNC_SKIPPED:no_memory_dir (${notes_dir})"
      exit 0
    fi
    notes_git_do() { env -u GIT_WORK_TREE -u GIT_INDEX_FILE git --git-dir "$notes_git" "$@" 2>/dev/null; }
    # The state directory holds the host's records (cache, cursor, alerts,
    # quarantine): agents must not write it, so it must not overlap the folder.
    if _path_inside "$notes_state" "$notes_dir" || _path_inside "$notes_dir" "$notes_state"; then
      echo "NOTES_SYNC_REFUSED:state_dir_in_folder (state directory ${notes_state}, notes folder ${notes_dir}: set CFGMS_MEMORY_STATE_DIR to a place outside it)"
      exit 3
    fi
    if _path_inside "$notes_git" "$notes_dir"; then
      echo "NOTES_SYNC_REFUSED:not_detached (the git directory ${notes_git} is inside the notes folder ${notes_dir}: set CFGMS_MEMORY_GIT_DIR to a place outside it, then run once: po-act.sh notes-setup)"
      exit 3
    fi
    if [[ ! -e "$notes_git" ]]; then
      echo "NOTES_SYNC_REFUSED:not_detached (no git directory ${notes_git}; run once: po-act.sh notes-setup)"
      exit 3
    fi
    if [[ ! -d "$notes_git" ]] || ! notes_git_do rev-parse --git-dir >/dev/null; then
      echo "NOTES_SYNC_REFUSED:not_detached (${notes_git} is not a usable git directory: move it away, then run once: po-act.sh notes-setup)"
      exit 3
    fi
    notes_git_entry=""
    [[ -e "${notes_dir}/.git" || -L "${notes_dir}/.git" ]] && notes_git_entry="${notes_dir}/.git"
    notes_fetch=ok
    _notes_host_git fetch -q --no-tags origin '+refs/heads/main:refs/remotes/origin/main' >/dev/null 2>&1 || notes_fetch=failed
    notes_head_before="$(notes_git_do rev-parse -q --verify HEAD || true)"
    # The numbers come from a result file that memory-sync.py writes, and the
    # lock case from its exit code (75): never from the log text, which holds
    # file names that agents chose.
    mkdir -p -m 700 "$notes_state" 2>/dev/null || true
    notes_result="$(mktemp "${notes_state}/result-XXXXXX" 2>/dev/null)" || {
      echo "NOTES_SYNC_FAILED:state_dir (${notes_state})"; exit 1; }
    notes_args=(once --git-dir "$notes_git" --work-tree "$notes_dir" --state-dir "$notes_state"
                --result-file "$notes_result")
    notes_rc=0
    # `timeout` stops memory-sync.py and what it started (a push that hangs).
    # 124: stopped at the limit. 137: it did not stop and was killed.
    notes_out="$(timeout -k 5 "$notes_timeout" python3 "$notes_py" "${notes_args[@]}" 2>&1)" || notes_rc=$?
    [[ -n "$notes_out" ]] && printf '%s\n' "$notes_out"
    notes_counts_json="$(cat -- "$notes_result" 2>/dev/null || true)"
    rm -f -- "$notes_result"
    if [[ "$notes_rc" == 124 || "$notes_rc" == 137 ]]; then
      echo "NOTES_SYNC_FAILED:timeout_${notes_timeout}s"
      exit 1
    fi
    if [[ "$notes_rc" == 75 ]]; then
      echo "NOTES_SYNC_SKIPPED:already_running"
      exit 0
    fi
    if [[ "$notes_rc" != 0 ]]; then
      echo "NOTES_SYNC_FAILED:exit_${notes_rc}"
      exit 1
    fi
    # "<alerts> <refused> <pending>" from the result file; no file or a bad
    # one: FAILED.
    if ! notes_ar="$(printf '%s' "$notes_counts_json" | python3 -c '
import json, sys
d = json.load(sys.stdin)
v = [d["alerts"], d["refused"], d["pending"], d["pending_calls"]]
assert all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in v)
print(*v)' 2>/dev/null)"; then
      echo "NOTES_SYNC_FAILED:no_result"
      exit 1
    fi
    read -r notes_alerts notes_refused notes_pending notes_pending_calls <<< "$notes_ar"
    notes_head_after="$(notes_git_do rev-parse -q --verify HEAD || true)"
    if [[ "$notes_head_before" == "$notes_head_after" ]]; then
      notes_committed=0
    else
      notes_committed="$(notes_git_do rev-list --count "${notes_head_before:+${notes_head_before}..}HEAD" || echo 0)"
    fi
    # No origin/main to compare with: every commit counts as not pushed.
    notes_unpushed="$(notes_git_do rev-list --count origin/main..HEAD || notes_git_do rev-list --count HEAD || echo 1)"
    notes_behind="$(notes_git_do rev-list --count HEAD..origin/main || echo 0)"
    notes_counts="committed=${notes_committed}:unpushed=${notes_unpushed}:behind=${notes_behind}:alerts=${notes_alerts}:refused=${notes_refused}:pending=${notes_pending}"
    # From the 3rd call in a row that ended with notes that wait (memory-sync.py
    # PENDING_CALLS_ATTENTION): ATTENTION, and the line says how many calls.
    notes_streak=0
    if (( notes_pending_calls >= 3 )); then
      notes_streak=1
      notes_counts="${notes_counts}:pending_calls=${notes_pending_calls}"
    fi
    [[ -n "$notes_git_entry" ]] && echo "NOTES_SYNC_NOTE:git_entry_in_folder (${notes_git_entry})"
    if [[ "$notes_unpushed" == 0 && "$notes_behind" == 0 && "$notes_alerts" == 0 && "$notes_refused" == 0 \
          && "$notes_streak" == 0 && "$notes_fetch" == ok && -z "$notes_git_entry" ]]; then
      echo "NOTES_SYNC_OK:${notes_counts}"
    elif [[ "$notes_fetch" == ok ]]; then
      echo "NOTES_SYNC_ATTENTION:${notes_counts}"
    else
      echo "NOTES_SYNC_ATTENTION:${notes_counts}:fetch=failed"
    fi
    ;;

  notes-setup)
    # One time on a host: make the git directory of the notes folder. Owner
    # containers write the folder, so a `.git` in it is never trusted: no git
    # command runs in it or on it, and its config, hooks and remotes are never
    # read. The git directory comes from a NEW clone of the remote
    # (CFGMS_MEMORY_REMOTE; the URL is never taken from the folder). A `.git`
    # in the folder is moved, by a rename, to the state directory.
    # After this the folder's files are compared with the remote's main: the
    # first notes-sync commits what is different in the folder, also a note
    # that the folder does not have (a removal). The folder is the truth.
    # So setup first checks that the folder has every file of the remote's
    # main. If not, it refuses and changes nothing. --allow-removals skips
    # this check: use it only when the removals are wanted.
    #   NOTES_SETUP_NOTE:moved_untrusted_git (<from> -> <to>)   an extra line
    #   NOTES_SETUP_OK:git_dir=<path>:head=<commit>   exit 0
    #   NOTES_SETUP_REFUSED:bad_argument (<arg>)      exit 3
    #   NOTES_SETUP_REFUSED:no_memory_dir (<path>)    exit 3
    #   NOTES_SETUP_REFUSED:git_dir_exists (<path>)   exit 3  set up before; nothing changed
    #   NOTES_SETUP_REFUSED:state_dir_in_folder (...) exit 3  the state directory and the
    #                                                 folder overlap (one in the other)
    #   NOTES_SETUP_REFUSED:git_dir_in_folder (...)   exit 3  the git directory would be
    #                                                 inside the folder
    #   NOTES_SETUP_REFUSED:folder_lacks_remote_files (<n> files; first: <path>)
    #                                                 exit 3  the first notes-sync would
    #                                                 remove them from the remote. Nothing
    #                                                 changed: no git directory, the
    #                                                 folder's .git is where it was
    #   NOTES_SETUP_REFUSED:git_entry_not_movable (<from> -> <to>: <error>; ...)
    #                                                 exit 3  the folder's .git cannot be
    #                                                 moved by one rename (for example the
    #                                                 state directory is on another file
    #                                                 system). It is never copied. Nothing
    #                                                 changed: no git directory
    #   NOTES_SETUP_FAILED:<step> (...)               exit 1  step: state_dir, clone,
    #                                                 no_origin_main, move_git_dir. A failure before
    #                                                 move_git_dir leaves no git directory.
    _notes_paths
    notes_remote="${CFGMS_MEMORY_REMOTE:-https://github.com/cfg-is/cfgms-memory.git}"
    notes_allow_removals=0
    for notes_arg in "$@"; do
      if [[ "$notes_arg" == "--allow-removals" ]]; then
        notes_allow_removals=1
      else
        echo "NOTES_SETUP_REFUSED:bad_argument (${notes_arg})"
        exit 3
      fi
    done
    if [[ ! -d "$notes_dir" ]]; then
      echo "NOTES_SETUP_REFUSED:no_memory_dir (${notes_dir})"
      exit 3
    fi
    if _path_inside "$notes_state" "$notes_dir" || _path_inside "$notes_dir" "$notes_state"; then
      echo "NOTES_SETUP_REFUSED:state_dir_in_folder (state directory ${notes_state}, notes folder ${notes_dir})"
      exit 3
    fi
    if _path_inside "$notes_git" "$notes_dir"; then
      echo "NOTES_SETUP_REFUSED:git_dir_in_folder (git directory ${notes_git}, notes folder ${notes_dir})"
      exit 3
    fi
    if [[ -e "$notes_git" || -L "$notes_git" ]]; then
      echo "NOTES_SETUP_REFUSED:git_dir_exists (${notes_git})"
      exit 3
    fi
    if ! mkdir -p -m 700 "$notes_state" "$(dirname "$notes_git")" \
       || ! notes_tmp="$(mktemp -d "${notes_state}/setup-XXXXXX")"; then
      echo "NOTES_SETUP_FAILED:state_dir (${notes_state})"
      exit 1
    fi
    notes_new="${notes_tmp}/clone/.git"
    notes_setup_fail() {  # <step> <detail>: remove the temp clone, say why, exit 1
      rm -rf "$notes_tmp"
      echo "NOTES_SETUP_FAILED:$1 ($2)"
      exit 1
    }
    if ! notes_out="$(cd "$notes_tmp" && env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE GIT_TERMINAL_PROMPT=0 \
          timeout -k 5 "$notes_timeout" git -c core.hooksPath=/dev/null clone -q --no-checkout --no-tags \
          -- "$notes_remote" clone 2>&1)"; then
      [[ -n "$notes_out" ]] && printf '%s\n' "$notes_out" | tail -n 5
      notes_setup_fail clone "$notes_remote"
    fi
    notes_main="$(git --git-dir "$notes_new" rev-parse -q --verify 'refs/remotes/origin/main^{commit}' 2>/dev/null)" \
      || notes_setup_fail no_origin_main "$notes_remote"
    git --git-dir "$notes_new" update-ref refs/heads/main "$notes_main" \
      && git --git-dir "$notes_new" symbolic-ref HEAD refs/heads/main \
      && git --git-dir "$notes_new" config core.bare false \
      || notes_setup_fail no_origin_main "$notes_remote"
    if [[ "$notes_allow_removals" != 1 ]]; then
      # The names come from the new clone only. The folder is read with plain
      # file tests: no git command runs in it. A link on the way to a file
      # (areas -> elsewhere) counts as missing: git sees a link, not the file.
      # A file, not "$(...)": bash drops the NUL bytes of a command's output.
      notes_listing="${notes_tmp}/remote-files"
      git --git-dir "$notes_new" ls-tree -r -z --name-only "$notes_main" > "$notes_listing" 2>/dev/null \
        || notes_setup_fail no_origin_main "$notes_remote"
      notes_missing=0; notes_first=""
      while IFS= read -r -d '' notes_path; do
        notes_parent="$notes_dir"; notes_found=1
        # Each folder on the way, split at "/" by parameter expansion: a
        # name can hold a newline, which `read` would stop at.
        notes_rest="$notes_path"
        while [[ "$notes_rest" == */* ]]; do
          notes_parent="${notes_parent}/${notes_rest%%/*}"
          notes_rest="${notes_rest#*/}"
          if [[ -L "$notes_parent" || ! -d "$notes_parent" ]]; then notes_found=0; break; fi
        done
        if [[ "$notes_found" == 1 && ! -e "${notes_dir}/${notes_path}" && ! -L "${notes_dir}/${notes_path}" ]]; then
          notes_found=0
        fi
        if [[ "$notes_found" == 0 ]]; then
          notes_missing=$((notes_missing + 1))
          [[ -z "$notes_first" ]] && notes_first="$notes_path"
        fi
      done < "$notes_listing"
      if [[ "$notes_missing" -gt 0 ]]; then
        rm -rf "$notes_tmp"
        # %q: a name with a newline stays on the one status line
        printf -v notes_first_q '%q' "$notes_first"
        echo "NOTES_SETUP_REFUSED:folder_lacks_remote_files (${notes_missing} files; first: ${notes_first_q})"
        exit 3
      fi
    fi
    if [[ -e "${notes_dir}/.git" || -L "${notes_dir}/.git" ]]; then
      notes_aside="${notes_state}/untrusted-git-$(date -u +%Y%m%dT%H%M%SZ)"
      [[ -e "$notes_aside" || -L "$notes_aside" ]] && notes_aside="${notes_aside}-$$"
      # One rename (os.rename): never a copy, never into the link's target.
      # A rename to another file system fails; then nothing is changed.
      if ! notes_err="$(python3 -c 'import os, sys
try:
    os.rename(sys.argv[1], sys.argv[2])
except OSError as e:
    print(e.strerror or e); sys.exit(1)' "${notes_dir}/.git" "$notes_aside" 2>&1)"; then
        rm -rf "$notes_tmp"
        echo "NOTES_SETUP_REFUSED:git_entry_not_movable (${notes_dir}/.git -> ${notes_aside}: ${notes_err}; a rename only, no copy: move or remove it by hand)"
        exit 3
      fi
      echo "NOTES_SETUP_NOTE:moved_untrusted_git (${notes_dir}/.git -> ${notes_aside}); it is not used. Look at it or delete it."
    fi
    mv -T -- "$notes_new" "$notes_git" 2>/dev/null || notes_setup_fail move_git_dir "$notes_git"
    rm -rf "$notes_tmp"
    echo "NOTES_SETUP_OK:git_dir=${notes_git}:head=${notes_main:0:12}"
    ;;

  preflight)
    # Run preflight; it writes full JSON to CACHE_FILE and prints summary to stdout
    "$PREFLIGHT"
    ;;

  state)
    # Usage: po-act.sh state [jq_filter]
    # Apply jq filter to cached preflight JSON. Default filter: full summary.
    filter="${1:-.}"
    if [ ! -f "$CACHE_FILE" ]; then
      echo "ERROR: cache file not found: $CACHE_FILE" >&2
      echo "Run: $0 preflight" >&2
      exit 1
    fi
    jq "$filter" "$CACHE_FILE"
    ;;

  run-failure)
    # Usage: po-act.sh run-failure <RUN_ID>   (read-only; fsm/retry_rule.py failure)
    run_id="${1:?run id required}"
    [[ "$run_id" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || { echo "RUN_FAILURE_REFUSED:invalid_run_id"; exit 2; }
    CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" python3 "$FSM_RETRY" failure "$run_id"
    ;;

  escalate)
    # Usage: po-act.sh escalate --epic <N> --reason <R> (--detail <TEXT> | --detail-file <PATH>)
    # (fsm/retry_rule.py escalate; canon 2026-12-05-retry-with-a-reason-not-by-count)
    esc_epic="" esc_reason="" esc_detail="" esc_detail_file=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --epic|--reason|--detail|--detail-file)
          [[ $# -ge 2 ]] || { echo "ERROR: $1 needs a value"; exit 2; }
          case "$1" in
            --epic) esc_epic="$2" ;;
            --reason) esc_reason="$2" ;;
            --detail) esc_detail="$2" ;;
            --detail-file) esc_detail_file="$2" ;;
          esac
          shift 2 ;;
        *) echo "ERROR: escalate --epic <N> --reason unexplained|out_of_scope|needs_decision (--detail TEXT | --detail-file PATH): unknown argument"; exit 2 ;;
      esac
    done
    [[ "$esc_epic" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: escalate needs --epic <N> (a number)"; exit 2; }
    if [[ -n "$esc_detail_file" && "$esc_detail_file" != /* ]]; then
      esc_detail_file="$(pwd)/${esc_detail_file}"
    fi
    CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" python3 "$FSM_RETRY" escalate --epic "$esc_epic" \
      "--reason=${esc_reason}" "--detail=${esc_detail}" "--detail-file=${esc_detail_file}"
    ;;

  retry-wait)
    # Usage: po-act.sh retry-wait --epic <N> --fix <M>
    # (fsm/retry_rule.py wait; canon 2026-12-05-retry-with-a-reason-not-by-count)
    rw_epic="" rw_fix=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --epic|--fix)
          [[ $# -ge 2 ]] || { echo "ERROR: $1 needs a value"; exit 2; }
          [[ "$1" == --epic ]] && rw_epic="$2" || rw_fix="$2"
          shift 2 ;;
        *) echo "ERROR: retry-wait --epic <N> --fix <M>: unknown argument"; exit 2 ;;
      esac
    done
    [[ "$rw_epic" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: retry-wait needs --epic <N> (a number)"; exit 2; }
    [[ "$rw_fix" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: retry-wait needs --fix <M> (the fix issue number)"; exit 2; }
    CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" python3 "$FSM_RETRY" wait --epic "$rw_epic" --fix "$rw_fix"
    ;;

  flake-note)
    # Usage: po-act.sh flake-note --epic <N> --run <RUN_ID> --file <PATH>
    # (fsm/retry_rule.py flake-note; canon 2026-12-05-retry-with-a-reason-not-by-count)
    fl_epic="" fl_run="" fl_file=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --epic|--run|--file)
          [[ $# -ge 2 ]] || { echo "ERROR: $1 needs a value"; exit 2; }
          case "$1" in
            --epic) fl_epic="$2" ;;
            --run) fl_run="$2" ;;
            --file) fl_file="$2" ;;
          esac
          shift 2 ;;
        *) echo "ERROR: flake-note --epic <N> --run <RUN_ID> --file <PATH>: unknown argument"; exit 2 ;;
      esac
    done
    [[ "$fl_epic" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: flake-note needs --epic <N> (a number)"; exit 2; }
    [[ "$fl_run" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || { echo "ERROR: flake-note needs --run <RUN_ID>"; exit 2; }
    [[ -n "$fl_file" ]] || { echo "ERROR: flake-note needs --file <PATH>"; exit 2; }
    [[ "$fl_file" == /* ]] || fl_file="$(pwd)/${fl_file}"
    fl_memory="$(_host_clone_dir memory)"
    CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" python3 "$FSM_RETRY" flake-note --epic "$fl_epic" \
      "--run=${fl_run}" "--file=${fl_file}" "--scratch=${REPO_ROOT}/.pipeline-scratch/orc" \
      "--memory=${fl_memory}"
    ;;

  wake)
    # Usage: po-act.sh wake <RUN_ID> --slice <N> --note-file <PATH>
    # Orc starts one owner turn in a live epic run: an event that points the
    # owner at a note below the run's memory folder (fsm/wake.py; cfgms-tooling #170).
    wk_run="${1:-}"
    shift || true
    wk_slice="" wk_note=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --slice|--note-file)
          [[ $# -ge 2 ]] || { echo "ERROR: $1 needs a value"; exit 2; }
          [[ "$1" == --slice ]] && wk_slice="$2" || wk_note="$2"
          shift 2 ;;
        *) echo "ERROR: wake <RUN_ID> --slice <N> --note-file <PATH>: unknown argument"; exit 2 ;;
      esac
    done
    [[ -n "$wk_note" ]] || { echo "ERROR: wake needs --note-file <PATH>"; exit 2; }
    if [[ ! "$wk_run" =~ $FSM_RUN_ID_RE ]]; then
      echo "FSM_WAKE_REFUSED:$(printf '%s' "$wk_run" | tr -c 'A-Za-z0-9._-' '_' | cut -c1-128):invalid_run_id"
      exit 3
    fi
    wk_info=$(python3 "$FSM_RUNINDEX" show "$wk_run" 2>/dev/null) || { echo "FSM_WAKE_REFUSED:${wk_run}:unknown_run"; exit 3; }
    IFS=$'\t' read -r wk_status wk_mode wk_lease <<< "$(_fsm_run_fields "$wk_info" status mode lease_key)"
    [[ "$wk_mode" == "epic" ]] || { echo "FSM_WAKE_REFUSED:${wk_run}:not_epic"; exit 3; }
    [[ "$wk_status" == "live" ]] || { echo "FSM_WAKE_REFUSED:${wk_run}:not_live:${wk_status}"; exit 3; }
    if [[ "$wk_lease" == "-" || "$(_lease_holder_state "$wk_lease")" != "me" ]]; then
      echo "FSM_WAKE_REFUSED:${wk_run}:lease_not_held"
      exit 3
    fi
    [[ "$wk_note" == /* ]] || wk_note="$(pwd)/${wk_note}"
    python3 "$FSM_WAKE" request --run-id "$wk_run" --run-dir "${FSM_RUNS_BASE}/${wk_run}" \
      "--slice=${wk_slice}" "--note-file=${wk_note}"
    ;;

  stop-run)
    # Usage: po-act.sh stop-run <RUN_ID> (--reason TEXT | --reason-file PATH)
    # Orc ends a live epic run cleanly (fsm/stop_request.py; header above).
    sr_run="${1:-}"
    shift || true
    sr_reason="" sr_reason_file=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --reason|--reason-file)
          [[ $# -ge 2 ]] || { echo "ERROR: $1 needs a value"; exit 2; }
          [[ "$1" == --reason ]] && sr_reason="$2" || sr_reason_file="$2"
          shift 2 ;;
        *) echo "ERROR: stop-run <RUN_ID> (--reason TEXT | --reason-file PATH): unknown argument"; exit 2 ;;
      esac
    done
    if [[ ! "$sr_run" =~ $FSM_RUN_ID_RE ]]; then
      echo "FSM_STOP_REFUSED:$(printf '%s' "$sr_run" | tr -c 'A-Za-z0-9._-' '_' | cut -c1-128):invalid_run_id"
      exit 3
    fi
    sr_info=$(python3 "$FSM_RUNINDEX" show "$sr_run" 2>/dev/null) || { echo "FSM_STOP_REFUSED:${sr_run}:unknown_run"; exit 3; }
    IFS=$'\t' read -r sr_status sr_mode sr_lease sr_item <<< "$(_fsm_run_fields "$sr_info" status mode lease_key item_id)"
    sr_dir="${FSM_RUNS_BASE}/${sr_run}"
    [[ "$sr_mode" == "epic" ]] || { echo "FSM_STOP_REFUSED:${sr_run}:not_epic"; exit 3; }
    # A crashed run whose supervisor was too old to read a stop request it
    # has (it was signalled, and its abandon did not finish): the abandon
    # is done again. A resume would run the same old snapshot.
    sr_retry=""
    if [[ "$sr_status" == "crashed" && -f "${sr_dir}/stop-request.json" ]] \
        && python3 "$FSM_STOP" old-run --run-dir "$sr_dir"; then
      sr_retry=1
    fi
    [[ "$sr_status" == "live" || -n "$sr_retry" ]] || { echo "FSM_STOP_REFUSED:${sr_run}:not_live:${sr_status}"; exit 3; }
    sr_lstate=$([[ "$sr_lease" == "-" ]] && echo none || _lease_holder_state "$sr_lease")
    # a retry (the run has no supervisor) also takes a lease that is free
    # or expired; never another host's, and never one that cannot be read
    if [[ "$sr_lstate" != "me" && ( -z "$sr_retry" || ( "$sr_lstate" != "free" && "$sr_lstate" != "expired" ) ) ]]; then
      echo "FSM_STOP_REFUSED:${sr_run}:lease_not_held"
      exit 3
    fi

    # _sr_abandon: end a run whose old supervisor has exited (FSM_STOPPED:
    # <run>:abandoned), then set its item Blocked. When the abandon fails:
    # FSM_STOP_SIGNALLED_NOT_ENDED:<run>:abandon_failed (stop-run again
    # repeats it), and the item is set Blocked too: no supervisor runs it.
    _sr_abandon() {
      local ab rc=0
      ab=$(CFGMS_FSM_PIPELINE_HELPER="$PIPELINE_HELPER" python3 "$FSM_SUPERVISOR" abandon "$sr_run" \
        --reason stopped_by_orc 2>&1) || rc=$?
      [[ -n "$ab" ]] && printf '%s\n' "$ab"
      if [[ -n "${sr_item:-}" && "$sr_item" != "-" ]]; then
        bash "$PROJECT_QUEUE" update-field "$sr_item" status "Blocked" >/dev/null 2>&1 \
          || echo "FSM_STOP_WARNING:${sr_run}:item_not_blocked"
      fi
      if [[ "$rc" != 0 ]]; then
        echo "FSM_STOP_SIGNALLED_NOT_ENDED:${sr_run}:abandon_failed"
      else
        echo "FSM_STOPPED:${sr_run}:abandoned"
      fi
      exit 0
    }
    [[ -n "$sr_retry" ]] && _sr_abandon

    if [[ -n "$sr_reason_file" && "$sr_reason_file" != /* ]]; then
      sr_reason_file="$(pwd)/${sr_reason_file}"
    fi
    sr_rc=0
    sr_out=$(python3 "$FSM_STOP" request --run-id "$sr_run" --run-dir "$sr_dir" \
      "--reason=${sr_reason}" "--reason-file=${sr_reason_file}") || sr_rc=$?
    printf '%s\n' "$sr_out"
    [[ "$sr_rc" == 0 ]] || exit "$sr_rc"
    sr_wait="${CFGMS_STOP_WAIT_SECS:-120}"
    [[ "$sr_wait" =~ ^[0-9]+$ ]] || sr_wait=120
    SECONDS=0
    if [[ "$sr_out" == FSM_STOP_SIGNALLED:* ]]; then
      # An old supervisor was sent SIGTERM (stop_request.py). It exits as
      # after a crash; then the run is abandoned and its item set Blocked.
      while (( SECONDS < sr_wait )); do
        sr_info=$(python3 "$FSM_RUNINDEX" show "$sr_run" 2>/dev/null) || sr_info=""
        [[ -n "$sr_info" ]] && IFS=$'\t' read -r sr_status sr_state sr_why <<< "$(_fsm_run_fields "$sr_info" status state reason)"
        [[ "$sr_status" == "live" || "$sr_status" == "starting" || "$sr_status" == "hung" ]] || break
        sleep 2
      done
      case "$sr_status" in
        crashed) _sr_abandon ;;
        done|abandoned) echo "FSM_STOP_ENDED_OTHERWISE:${sr_run}:${sr_state}:${sr_why}"; exit 0 ;;
        # still running: the signal was lost in a step that catches every
        # exception, or the supervisor is slow to exit. stop-run again.
        *) echo "FSM_STOP_SIGNALLED_NOT_ENDED:${sr_run}:still_live"; exit 0 ;;
      esac
    fi
    while (( SECONDS < sr_wait )); do
      sr_info=$(python3 "$FSM_RUNINDEX" show "$sr_run" 2>/dev/null) || sr_info=""
      if [[ -n "$sr_info" ]]; then
        IFS=$'\t' read -r sr_status sr_state sr_why <<< "$(_fsm_run_fields "$sr_info" status state reason)"
        # Only a finished run counts. A run that ended another way (it was
        # already at its end when the request came) is said so: its item and
        # retry history are not those of a stop.
        if [[ "$sr_status" == "done" || "$sr_status" == "abandoned" ]]; then
          if [[ "$sr_state" == "FAILED" && "$sr_why" == "stopped_by_orc" ]]; then
            echo "FSM_STOPPED:${sr_run}"
          else
            echo "FSM_STOP_ENDED_OTHERWISE:${sr_run}:${sr_state}:${sr_why}"
          fi
          exit 0
        fi
      fi
      sleep 2
    done
    echo "FSM_STOP_PENDING:${sr_run}"
    ;;

  block)
    # Usage: po-act.sh block <ISSUE_NUM|ITEM_ID> <reason>
    # Sets project status to Blocked. For a public issue, also posts an escalation
    # comment; a draft item (no issue) is set by item_id and takes no comment.
    arg="${1:?issue number or item_id required}"
    reason="${2:?reason required (use - to read stdin)}"
    ts=$(date -u +"%Y-%m-%d %H:%MZ")
    if [ "$reason" = "-" ]; then
      reason=$(cat)
    fi
    body=$(printf '## Pipeline blocked — %s\n\n%s\n\n_Escalated to founder by PO cycle._\n' "$ts" "$reason")
    # The reason is posted for a public issue only: check it before the status changes.
    if [[ "$arg" =~ ^[0-9]+$ ]]; then _private_marker_refuse block "$reason" || exit 1; fi
    if [[ "$arg" =~ ^[0-9]+$ ]]; then _keyed_target_refuse BLOCK_REFUSED "$arg" || exit 3; fi
    if [[ "$arg" =~ ^[0-9]+$ ]]; then
      # Public issue: add to project (idempotent), set Blocked, post escalation comment.
      item_id=$(bash "$PROJECT_QUEUE" add-issue "$arg" 2>/dev/null | python3 -c "import json,sys; print(json.load(sys.stdin).get('item_id',''))" 2>/dev/null || true)
      if [ -n "${item_id:-}" ]; then
        bash "$PROJECT_QUEUE" update-field "$item_id" status "Blocked" >/dev/null 2>&1 || true
      fi
      printf '%s\n' "$body" | gh issue comment "$arg" --repo "$REPO" --body-file - >/dev/null 2>&1 || true
    else
      # Draft item: already in the project; set Blocked by item_id (drafts take no comment).
      bash "$PROJECT_QUEUE" update-field "$arg" status "Blocked" >/dev/null 2>&1 || true
    fi
    echo "BLOCKED:$arg"
    ;;

  unblock)
    # Usage: po-act.sh unblock <ISSUE_NUM|ITEM_ID> <reason> [--as-fix]
    # Sets project status to Ready (or Fix with --as-fix). Posts a resolution
    # comment for a public issue; a draft item is set by item_id (no comment).
    arg="${1:?issue number or item_id required}"
    reason="${2:?reason required (use - to read stdin)}"
    mode="${3:-}"
    ts=$(date -u +"%Y-%m-%d %H:%MZ")
    if [ "$reason" = "-" ]; then
      reason=$(cat)
    fi
    body=$(printf '## Pipeline unblocked — %s\n\n%s\n' "$ts" "$reason")
    new_status="Ready"
    [ "$mode" = "--as-fix" ] && new_status="Fix"
    if [[ "$arg" =~ ^[0-9]+$ ]]; then _private_marker_refuse unblock "$reason" || exit 1; fi
    if [[ "$arg" =~ ^[0-9]+$ ]]; then _keyed_target_refuse UNBLOCK_REFUSED "$arg" || exit 3; fi
    if [[ "$arg" =~ ^[0-9]+$ ]]; then
      item_id=$(bash "$PROJECT_QUEUE" add-issue "$arg" 2>/dev/null | python3 -c "import json,sys; print(json.load(sys.stdin).get('item_id',''))" 2>/dev/null || true)
      if [ -n "${item_id:-}" ]; then
        bash "$PROJECT_QUEUE" update-field "$item_id" status "$new_status" >/dev/null 2>&1 || true
      fi
      printf '%s\n' "$body" | gh issue comment "$arg" --repo "$REPO" --body-file - >/dev/null 2>&1 || true
    else
      bash "$PROJECT_QUEUE" update-field "$arg" status "$new_status" >/dev/null 2>&1 || true
    fi
    echo "UNBLOCKED:$arg${mode:+ ($mode)}"
    ;;

  audit-close)
    # Usage: po-act.sh audit-close <N> --verdict COMPLETE|INCOMPLETE [--gaps-file <path>]
    #        [--scope in|out] [--closeout-file <path>] [--expect-run <id>]
    # (cfgms-tooling #150; the logic and the result lines are in audit_close.py)
    AUDIT_CLOSE_REPO="$REPO" AUDIT_CLOSE_PROJECT_QUEUE="$PROJECT_QUEUE" \
      AUDIT_CLOSE_PIPELINE_HELPER="$PIPELINE_HELPER" CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" \
      AUDIT_CONTEXT_DIR="${CACHE_DIR}/audit-context" AUDIT_CLOSE_REPO_DIR="$REPO_ROOT" \
      AUDIT_CLOSE_MEMORY_DIR="$(_host_clone_dir memory)" AUDIT_CLOSE_CANON_DIR="$(_host_clone_dir canon)" \
      python3 "$(dirname "$0")/audit_close.py" "$@"
    ;;

  audit-context)
    # Usage: po-act.sh audit-context <N> (epic_audit.py context; read-only)
    if [[ ( "$#" -ne 1 && ! ( "$#" -eq 3 && "$2" == "--run" && "$3" =~ ^manual-[0-9]{8}T[0-9]{4}Z?$ ) ) || ! "$1" =~ ^[1-9][0-9]*$ ]]; then
      echo "AUDIT_CONTEXT_REFUSED:usage"
      exit 2
    fi
    _notes_paths
    AUDIT_CLOSE_REPO="$REPO" CFGMS_FSM_RUNS_DIR="$FSM_RUNS_BASE" \
      AUDIT_CONTEXT_DIR="${CACHE_DIR}/audit-context" \
      python3 "$(dirname "$0")/epic_audit.py" context "$1" --memory "$notes_dir" \
      --canon "$(_host_clone_dir canon)" --repo-dir "$REPO_ROOT" --out "$(pwd)/.pipeline-scratch/audit/context-$1.md" ${3:+--run "$3"}
    ;;

  repair-note)
    # Usage: po-act.sh repair-note <N> <PR> [--area <area>] (epic_audit.py repair-note)
    if [[ ( "$#" -ne 2 && ! ( "$#" -eq 4 && "$3" == "--area" ) ) || ! "$1" =~ ^[1-9][0-9]*$ || ! "$2" =~ ^[1-9][0-9]*$ ]]; then
      echo "REPAIR_NOTE_REFUSED:usage"
      exit 2
    fi
    _notes_paths
    AUDIT_CLOSE_REPO="$REPO" python3 "$(dirname "$0")/epic_audit.py" repair-note "$1" "$2" \
      --memory "$notes_dir" ${3:+--area "$4"}
    ;;

  audit-diff)
    # Usage: po-act.sh audit-diff <sha> (epic_audit.py diff; read-only). The
    # sha is checked here and in epic_audit.py; no other argument reaches git.
    if [[ "$#" -ne 1 || ! "$1" =~ ^[0-9a-f]{40}$ ]]; then
      echo "AUDIT_DIFF_REFUSED:usage"
      exit 2
    fi
    python3 "$(dirname "$0")/epic_audit.py" diff "$1" --repo-dir "$REPO_ROOT"
    ;;

  adr-publish-sweep)
    # Publish the ADR issues that Reeve filed (README "ADR publish"): the
    # /orc cycle runs this on the host, so the founder does not type
    # adr-publish.sh. Each publish is adr_publish.py itself, with all of its
    # checks; this only finds the issues and runs it. The founder's merge of
    # the class-approval pull request stays the approval.
    if [ "$#" -ne 0 ]; then
      echo "usage: po-act.sh adr-publish-sweep" >&2
      exit 2
    fi
    ADR_SWEEP_REPO="$REPO" PF="$PREFLIGHT" \
      ADR_PY="${CFGMS_TEST_ADR_PUBLISH:-$(dirname "$0")/adr_publish.py}" \
      ADR_LIB="$(dirname "$0")/adr_publish.py" \
      python3 - <<'PYEOF'
import importlib.util, json, os, re, shutil, signal, subprocess, sys, tempfile


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# adr_publish.py stops its import on an invalid CFGMS_BASE_BRANCH; the
# preflight is imported for its hold rule. Either failing is one status line.
try:
    ap = load("adr_publish", os.environ["ADR_LIB"])
except Exception as exc:
    print("ADR_PUBLISH_SWEEP_FAILED:config (adr_publish.py: %s)" % type(exc).__name__)
    sys.exit(1)
repo = os.environ["ADR_SWEEP_REPO"]

if ap.is_autonomous():
    print("ADR_PUBLISH_SWEEP_REFUSED:autonomous (CFGMS_AUTONOMOUS is set: the /orc cycle or a person runs it on the host)")
    sys.exit(3)

try:
    # The same rule as the preflight hold: a body line that starts with an
    # adr-publish marker keeps the item off every build path.
    pf = load("preflight", os.environ["PF"])
except Exception as exc:
    print("ADR_PUBLISH_SWEEP_FAILED:config (po-cycle-preflight.py: %s)" % type(exc).__name__)
    sys.exit(1)

REEVE_REST_LOGIN = ap.REEVE_LOGIN + "[bot]"   # REST login of Reeve's GitHub App
MAX_PUBLISH = 3            # publish runs per sweep; the next cycle takes the rest
MAX_PAGES = 20             # of 100 issues each
RATE_LIMIT_EXIT = 75       # as lock-sweep: stop at the first rate-limit answer, no retry
# The rate-limit pattern of pipeline-helper.sh lock-sweep (check_rate_limit).
RATE_LIMIT_RE = re.compile(r'rate.?limit|abuse|secondary rate|HTTP 429|retry-after', re.I)
GH_TIMEOUT = 60
PUBLISH_TIMEOUT = 900
_t = os.environ.get("CFGMS_TEST_ADR_PUBLISH_TIMEOUT", "")
if re.fullmatch(r"[1-9][0-9]{0,5}", _t):   # anything else: the default
    PUBLISH_TIMEOUT = int(_t)
KILL_WAIT = 10             # seconds to read the pipes after the group is killed
# Refusal reasons of adr_publish.py that carry a gh or git error text (its
# _run and gh_json): only these are read for a rate limit. The detail of
# another reason is data (a file name such as 044-api-rate-limits.md).
TOOL_REASON_RE = re.compile(r"[a-z_]+_(?:failed|unreadable)")


def abort_rate_limited(text):
    print(ap._clean(text), file=sys.stderr)
    print("ADR_PUBLISH_SWEEP_ABORTED:rate_limited")
    sys.exit(RATE_LIMIT_EXIT)


def tool_rate_limited(reason, detail):
    return bool(TOOL_REASON_RE.fullmatch(reason or "") and RATE_LIMIT_RE.search(detail or ""))


def gh_get(path):
    """JSON of one REST GET, or None on an error or a timeout. A rate-limit
    answer stops the sweep."""
    try:
        r = subprocess.run(["gh", "api", path], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=GH_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    if RATE_LIMIT_RE.search(r.stderr or ""):
        abort_rate_limited(r.stderr.strip())
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def last_line(text):
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return ap._clean(lines[-1]) if lines else ""


issues = []
base = ("repos/%s/issues?creator=%s&state=open&labels=internal&per_page=100"
        % (repo, REEVE_REST_LOGIN.replace("[", "%5B").replace("]", "%5D")))
for page_no in range(1, MAX_PAGES + 1):
    page = gh_get("%s&page=%d" % (base, page_no))
    if not isinstance(page, list):
        print("ADR_PUBLISH_SWEEP_FAILED:list_read")
        sys.exit(1)
    issues += page
    if len(page) < 100:
        break
else:
    print("ADR_PUBLISH_SWEEP_NOTE:list_truncated (%d pages read)" % MAX_PAGES)

due = []
skipped = set()   # one SKIPPED line per issue: a page may repeat an issue
for i in issues:
    if not isinstance(i, dict) or "pull_request" in i:
        continue
    user = i.get("user") or {}
    if user.get("login") != REEVE_REST_LOGIN or user.get("type") != "Bot":
        continue
    # file-adr labels its issue `internal` and nothing else; Reeve's stories,
    # bugs and epics carry more labels and are never published.
    names = [l.get("name") if isinstance(l, dict) else None for l in (i.get("labels") or [])]
    n = i.get("number")
    if not isinstance(n, int) or not ap.NUM_RE.fullmatch(str(n)):
        continue
    if pf.adr_publish_hold(i.get("body") if isinstance(i.get("body"), str) else "") is None:
        continue
    if "internal" not in names:
        continue   # the list asks for `internal`; an answer without it is not ours
    if names != ["internal"]:
        # held by the preflight, but not file-adr's shape: say so, never publish
        if n not in skipped:
            skipped.add(n)
            print("ADR_PUBLISH_SKIPPED:%d:labels %s" % (n, ",".join(ap._clean(x)[:50] for x in names)))
        continue
    due.append(n)

if not due:
    print("ADR_PUBLISH_SWEEP:none")
    sys.exit(0)

counts = {"published": 0, "exists": 0, "refused": 0, "deferred": 0, "error": 0}
runs = 0
for n in sorted(set(due)):
    branch = "adr/issue-%d" % n
    # Cheap skip: a PR from the branch of this repository (any state; the
    # head filter owner:branch leaves out forks), or the branch alone.
    prs = gh_get("repos/%s/pulls?head=%s:%s&state=all&per_page=1" % (repo, ap.OWNER, branch))
    if not isinstance(prs, list):
        print("ADR_PUBLISH_ERROR:%d:pr_read_failed" % n)
        counts["error"] += 1
        continue
    if prs:
        p = prs[0] if isinstance(prs[0], dict) else {}
        state = "merged" if p.get("merged_at") else str(p.get("state"))
        print("ADR_PUBLISH_EXISTS:%d:pr:%s:%s:%s" % (n, ap._clean(p.get("number")), ap._clean(state),
                                                    ap._clean(p.get("html_url"))))
        counts["exists"] += 1
        continue
    refs = gh_get("repos/%s/git/matching-refs/heads/%s" % (repo, branch))
    if not isinstance(refs, list):
        print("ADR_PUBLISH_ERROR:%d:branch_read_failed" % n)
        counts["error"] += 1
        continue
    if any(isinstance(r, dict) and r.get("ref") == "refs/heads/" + branch for r in refs):
        print("ADR_PUBLISH_EXISTS:%d:branch_no_pr:%s" % (n, branch))
        counts["exists"] += 1
        continue
    if runs >= MAX_PUBLISH:
        print("ADR_PUBLISH_DEFERRED:%d:cap_%d" % (n, MAX_PUBLISH))
        counts["deferred"] += 1
        continue
    # The read-only checks of publish, here and with no clone: the issue
    # (author, edits, lock, block) and the target on develop (ADR number,
    # path, folders; the trees API). An issue they refuse takes no publish
    # run, so refused issues cannot hold back a good one. publish runs them
    # again.
    try:
        ap.check_develop_target(ap.issue_block(n))
    except ap.Refusal as r:
        if tool_rate_limited(r.reason, r.detail):
            abort_rate_limited(r.detail)
        print("ADR_PUBLISH_REFUSED:%d:%s %s" % (n, r.reason, ap._clean(r.detail)))
        counts["refused"] += 1
        continue
    except Exception as exc:
        print("ADR_PUBLISH_ERROR:%d:check_crashed %s" % (n, type(exc).__name__))
        counts["error"] += 1
        continue
    runs += 1
    # The run's temporary files (publish's clone) go in a folder made for this
    # run alone (TMPDIR), removed after it: a run killed at the timeout
    # cannot remove its own clone.
    run_tmp = tempfile.mkdtemp(prefix="adr-sweep-run-")
    try:
        try:
            proc = subprocess.Popen([sys.executable, os.environ["ADR_PY"], str(n)], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True,
                                    start_new_session=True, env=dict(os.environ, TMPDIR=run_tmp))
        except OSError as exc:
            print("ADR_PUBLISH_ERROR:%d:start_failed %s" % (n, type(exc).__name__))
            counts["error"] += 1
            continue
        try:
            out, err = proc.communicate(timeout=PUBLISH_TIMEOUT)
        except subprocess.TimeoutExpired:
            # publish runs gh and git as children: stop the whole group
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.communicate(timeout=KILL_WAIT)
            except subprocess.TimeoutExpired:
                pass       # a process outside the group holds a pipe: leave it
            print("ADR_PUBLISH_ERROR:%d:timeout %ds" % (n, PUBLISH_TIMEOUT))
            counts["error"] += 1
            continue
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)
    rc = proc.returncode
    lines = [l for l in out.splitlines() if l.startswith("ADR_PUBLISH:")]
    line = lines[-1] if lines else ""
    if line.startswith("ADR_PUBLISH:opened ") and rc == 0:
        print("ADR_PUBLISHED:%d:%s" % (n, ap._clean(line.split(" ", 1)[1])))
        counts["published"] += 1
    elif line.startswith("ADR_PUBLISH:exists ") and rc == 0:
        print("ADR_PUBLISH_EXISTS:%d:%s" % (n, ap._clean(line.split(" ", 1)[1])))
        counts["exists"] += 1
        runs -= 1              # nothing was published: no run spent
    elif line.startswith("ADR_PUBLISH:refused:"):
        rest = line[len("ADR_PUBLISH:refused:"):]
        reason, _, detail = rest.partition(" ")
        if tool_rate_limited(reason, detail) or RATE_LIMIT_RE.search(err or ""):
            abort_rate_limited(detail or err)
        print("ADR_PUBLISH_REFUSED:%d:%s" % (n, ap._clean(rest)))
        counts["refused"] += 1
    else:
        if RATE_LIMIT_RE.search(err or ""):
            abort_rate_limited(err.strip())
        print("ADR_PUBLISH_REFUSED:%d:no_result exit_%d %s" % (n, rc, last_line(err)))
        counts["refused"] += 1

print("ADR_PUBLISH_SWEEP:done:" + ":".join("%s=%d" % kv for kv in counts.items()))
PYEOF
    ;;

  cycle-start)
    # Opens a new per-cycle manifest (Issue #3053) so step attribution below
    # has a boundary to bucket against. Bracketing only -- does not change
    # orchestration; orc.md's cycle calls this as its first action
    # (`cycle-start orc`) and calls cycle-end as its last. Never fails the
    # caller: measurement infra must not be able to block a cron cycle.
    mode="${1:-cron}"
    if ! mkdir -p "$CYCLE_DIR" 2>/dev/null; then
      echo "CYCLE_START_FAILED:mkdir"
      exit 0
    fi
    cycle_id="cycle-$(date -u +%Y%m%dT%H%M%SZ)-$$"
    manifest="${CYCLE_DIR}/${cycle_id}.json"
    # CLAUDE_CODE_SESSION_ID is set by the harness for every command the
    # running agent invokes -- this is how the manifest knows which
    # transcript is "this cycle" without the agent narrating its own identity.
    session="${CLAUDE_CODE_SESSION_ID:-unknown}"
    host="$(hostname 2>/dev/null || echo unknown)"
    if ! python3 - "$manifest" "$cycle_id" "$mode" "$session" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$host" <<'PYEOF' 2>/dev/null
import json, sys
path, cycle_id, mode, session, ts, host = sys.argv[1:7]
manifest = {
    "cycle_id": cycle_id, "mode": mode, "session": session, "host": host,
    "start": ts, "end": None, "steps": [], "leases": [], "containers": [],
    # Nested Agent/Skill spawns (techlead, pin-refresh-runner,
    # pipeline-sweep-runner, reviewers ...) with their roles. Filled at
    # cycle-end from the session's own transcript rows -- see the cycle-end
    # case below for why the agent is not asked to declare them.
    "agents": [],
    "cycle_cost_usd": None,
}
with open(path, "w") as f:
    json.dump(manifest, f, indent=2)
PYEOF
    then
      echo "CYCLE_START_FAILED:write"
      exit 0
    fi
    # Push, never overwrite: a cycle opened while another is already open in
    # this session (a nested subagent running its own cycle) must nest, so
    # closing it restores the outer cycle rather than clearing it (#4094).
    _cycle_push_ptr "$cycle_id"
    # A fresh cycle supersedes any recently-closed one, so nothing can reopen
    # the previous cycle once this one is running.
    rm -f "$CYCLE_CLOSED_PTR"
    echo "CYCLE_STARTED:${cycle_id}"
    ;;

  cycle-end)
    # Closes the current cycle's manifest: sets the end timestamp, correlates
    # MEASURED (never self-reported) cost per step via token_report.py, records
    # the nested agents this cycle spawned with their roles, and folds in this
    # cycle's #3052 dispatch-ledger launches/exits so "containers launched by
    # mode with names" doesn't re-implement container tracking.
    #
    # Nested agents (techlead, pin-refresh-runner, pipeline-sweep-runner,
    # reviewers) are spawned by the ORCHESTRATOR's Agent/Skill tool calls, not
    # by this script, so there is no shell boundary to hook. They are read out
    # of the session transcript instead (token_report.py's
    # extract_agent_spawns): the Agent tool_use row carries the role verbatim
    # as `subagent_type`, and its result row carries the agentId that names the
    # nested transcript, which is how each role also gets its measured cost.
    # Asking the agent to declare its own spawns would put the record back on
    # self-reporting, which this story exists to stop.
    # Best-effort throughout -- a broken correlation still leaves the raw
    # step/lease record behind (AC4 applies here too: a cycle that fails
    # partway leaves a manifest describing how far it got).
    manifest=$(_cycle_manifest_path) || true
    if [[ -z "${manifest:-}" ]] || [[ ! -f "$manifest" ]]; then
      echo "CYCLE_END_SKIPPED:no_open_cycle"
      exit 0
    fi
    end_ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    python3 - "$manifest" "$end_ts" <<'PYEOF' 2>/dev/null || true
import json, sys
path, end_ts = sys.argv[1:3]
with open(path) as f:
    manifest = json.load(f)
manifest["end"] = end_ts
with open(path, "w") as f:
    json.dump(manifest, f, indent=2)
PYEOF

    TOKEN_REPORT="${REPO_ROOT}/.claude/tooling/metrics/token_report.py"
    if [[ -f "$TOKEN_REPORT" ]]; then
      # CFGMS_TEST_TRANSCRIPTS_DIR lets a hermetic test point correlation at a
      # fixture corpus instead of the real ~/.claude/projects.
      projects_dir_args=()
      [[ -n "${CFGMS_TEST_TRANSCRIPTS_DIR:-}" ]] && projects_dir_args=(--projects-dir "$CFGMS_TEST_TRANSCRIPTS_DIR")
      python3 "$TOKEN_REPORT" --cycle-manifest "$manifest" "${projects_dir_args[@]}" --quiet 2>/dev/null || \
        echo "WARN: cycle cost correlation failed — manifest still has raw steps"
    fi

    if [[ -n "${AGENT_LEDGER_FILE:-}" ]] && [[ -f "$AGENT_LEDGER_FILE" ]]; then
      python3 - "$manifest" "$AGENT_LEDGER_FILE" <<'PYEOF' 2>/dev/null || true
import json, sys
manifest_path, ledger_path = sys.argv[1:3]
with open(manifest_path) as f:
    manifest = json.load(f)
start, end = manifest.get("start"), manifest.get("end")
containers = []
if start and end:
    with open(ledger_path) as f:
        for line in f:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            ts = rec.get("ts")
            if ts and start <= ts <= end:
                containers.append(rec)
manifest["containers"] = containers
with open(manifest_path, "w") as f:
    json.dump(manifest, f, indent=2)
PYEOF
    fi

    cost=$(python3 -c "import json; print(json.load(open('${manifest}')).get('cycle_cost_usd'))" 2>/dev/null || echo "unknown")
    # Scratch capture files from steps that were killed before their outcome
    # could be classified (the step record itself stays, honestly "incomplete").
    rm -f "${manifest}".step-*.out
    _cycle_pop_ptr "$(basename "$manifest" .json)"
    # Surface a cycle that was closed early and reopened by a later step, so a
    # premature close is visible in the record instead of silently repaired.
    reopened=$(python3 -c "import json; print(json.load(open('${manifest}')).get('reopened') or 0)" 2>/dev/null || echo 0)
    [[ "$reopened" =~ ^[1-9][0-9]*$ ]] || reopened=""
    echo "CYCLE_ENDED:$(basename "$manifest" .json):cost=${cost}${reopened:+:reopened=${reopened}}"
    ;;

  cycle-report)
    # Documented one-line command (Issue #3053 AC6): average cost per cycle
    # step across the last N completed cycles, with each step's work/no-op
    # split and the nested agent roles those cycles spawned.
    #   ./.claude/tooling/scripts/po-act.sh cycle-report [N]
    n="${1:-10}"
    if [[ ! -d "$CYCLE_DIR" ]]; then
      echo "No cycles recorded yet at ${CYCLE_DIR}"
      exit 0
    fi
    python3 - "$CYCLE_DIR" "$n" <<'PYEOF'
import json, sys
from pathlib import Path

cycle_dir, n = Path(sys.argv[1]), int(sys.argv[2])
manifests = sorted(
    (p for p in cycle_dir.glob("cycle-*.json")),
    key=lambda p: p.stat().st_mtime, reverse=True,
)[:n]

by_step = {}
by_role = {}
cycle_count = 0
total_cost = 0.0
incomplete = 0
for path in manifests:
    try:
        manifest = json.loads(path.read_text())
    except Exception:
        continue
    if manifest.get("end") is None:
        # A cycle that failed partway is still on disk (AC4) but excluded
        # from the average -- its cost was never correlated.
        incomplete += 1
        continue
    cycle_count += 1
    total_cost += manifest.get("cycle_cost_usd") or 0.0
    for step in manifest.get("steps") or []:
        name = step.get("subcommand") or "unknown"
        bucket = by_step.setdefault(name, {"runs": 0, "work": 0, "noop": 0, "cost_usd": 0.0})
        bucket["runs"] += 1
        # Recorded per step by po-act.sh's own outcome classifier: a run that
        # skipped/deferred/refused is not the same unit of work as one that
        # dispatched, and averaging them together hides that.
        outcome = step.get("outcome")
        if outcome == "no-op":
            bucket["noop"] += 1
        elif outcome == "work":
            bucket["work"] += 1
        bucket["cost_usd"] += step.get("cost_usd") or 0.0
    for agent in manifest.get("agents") or []:
        role = agent.get("role") or "unknown"
        rb = by_role.setdefault(role, {"spawns": 0, "cost_usd": 0.0})
        rb["spawns"] += 1
        rb["cost_usd"] += agent.get("cost_usd") or 0.0

print(f"Cycle report -- last {cycle_count} completed cycles (of {len(manifests)} found, {incomplete} incomplete)")
print(f"{'step':<20} {'runs':>5} {'work':>5} {'no-op':>6} {'avg_cost_usd':>13} {'total_cost_usd':>15}")
for name, b in sorted(by_step.items(), key=lambda kv: -kv[1]["cost_usd"]):
    avg = b["cost_usd"] / b["runs"] if b["runs"] else 0.0
    print(f"{name:<20} {b['runs']:>5} {b['work']:>5} {b['noop']:>6} {avg:>13.4f} {b['cost_usd']:>15.2f}")
if by_role:
    print(f"\n{'nested agent role':<28} {'spawns':>6} {'avg_cost_usd':>13} {'total_cost_usd':>15}")
    for role, b in sorted(by_role.items(), key=lambda kv: -kv[1]["cost_usd"]):
        avg = b["cost_usd"] / b["spawns"] if b["spawns"] else 0.0
        print(f"{role:<28} {b['spawns']:>6} {avg:>13.4f} {b['cost_usd']:>15.2f}")
avg_cycle = total_cost / cycle_count if cycle_count else 0.0
print(f"\nAverage cost per cycle: ${avg_cycle:.2f}  (total across {cycle_count} cycles: ${total_cost:.2f})")
PYEOF
    ;;

  _test-mq-failed-runs)
    # Hidden test hook for .claude/tooling/scripts/tests/diagnose_merge_group.test.sh.
    # Not user-facing; feeds stdin straight to _mq_failed_runs_for_pr so the
    # branch-matching and conclusion-filtering can be driven from fixture JSON.
    # Safe: no gh, no docker, no writes.
    _mq_failed_runs_for_pr "${1:?pr required}"
    ;;

  _test-failed-job-ids)
    # Hidden test hook, as above, for _failed_job_ids.
    _failed_job_ids
    ;;

  ""|-h|--help|help)
    sed -n '/^# po-act.sh/,/^$/p' "$0" | sed 's/^# \{0,1\}//'
    [ "$cmd" = "" ] && exit 2 || exit 0
    ;;

  *)
    echo "Unknown subcommand: $cmd" >&2
    echo "Run '$0 help' for usage" >&2
    exit 2
    ;;
esac
