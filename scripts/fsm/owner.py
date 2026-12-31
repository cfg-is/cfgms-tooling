#!/usr/bin/env python3
"""
owner: the owner's turns in `epic` mode -- which turn comes next, and what it
is told (epic-mode design §2, §5, §6).

The owner works in turns. Between two turns the supervisor asks one question:
what now? `next_step` answers it from facts the supervisor already holds. It
is a pure function; it starts nothing and reads no file.

    blocked.md                                   -> FAILED(owner_blocked)
    a slice is FAILED                            -> FAILED(<the slice's reason>)
    done.md, every slice ended, one is MERGED    -> REPORT
    a turn ended with Claude's login error        -> FAILED(claude_login_failed)
    two turns in a row failed                    -> FAILED(owner_turn_failed)
      (a turn that timed out after an accepted submit is not a failed turn)
    no turn yet                                  -> TURN(start)
    done.md, but not acceptable, nothing in flight -> TURN(done_refused) once
    events are waiting                           -> TURN(events)
    a slice is in flight                         -> WAIT
    nothing waits, nothing is in flight          -> TURN(nudge), then
                                                    FAILED(owner_idle)

Every run ends. A turn is started only for the first turn, for waiting
events, for one refusal of done.md, or as a nudge. Events come from slices,
whose rounds are bounded, and from failed turns. A nudge turn that brings no
accepted submit -- it ended, it failed or it timed out -- is counted, and the
count is reset only by an accepted submit. So after one nudge without
progress the next quiet moment ends the run.

An event is a short text the supervisor writes itself, from its own records:
a state name, a reason code, a path. It never carries text from the owner or
from GitHub, so a turn prompt cannot be used to inject instructions.

`OwnerLog` keeps the event queue and the turn history in state.jsonl
(`owner_event`, `owner_turn_start`, `owner_turn_end`) and rebuilds them on
resume. An event is delivered when its turn has ENDED. A supervisor that
restarts in the middle of a turn finds the turn open (`open_turn`) and runs
the same turn again, with the same events (`resume_turn`): at least once,
never zero times. The turn that was running may still hold the turn lock in
the container; the supervisor waits for it and does not count that wait as a
failed turn.
"""

import re
import shlex
from dataclasses import dataclass

import slices as S

# --- steps ------------------------------------------------------------------

TURN = "TURN"
WAIT = "WAIT"
REPORT = "REPORT"
FAILED = "FAILED"

# kinds of turn
START = "start"
EVENTS = "events"
NUDGE = "nudge"
DONE_REFUSED = "done_refused"

#: The supervisor is working on the slice, or waits for GitHub or its parent.
#: Something can happen to it without the owner. NEEDS_OWNER is in the set:
#: its pull request is open, and what the owner was woken for is often
#: repaired by someone else (measured on cfgms: 32 of 35 removals from the
#: merge queue were answered by a plain re-enqueue, with no push). The owner
#: gets its event turn; when it decides to wait, the run waits with it.
#: CARRY is in the set: the supervisor carries the slice onto its parent's new
#: round by itself. A CARRY slice that waits for a parent that waits for the
#: owner is counted as waiting for the owner instead (`waits_for_owner`).
IN_FLIGHT = frozenset(S.ACTIVE | {S.WAIT_PARENT, S.LANDING, S.NEEDS_OWNER, S.CARRY})

#: Nudge turns in a row that the owner may end without progress. A turn that
#: ends with no event waiting and nothing in flight earns one nudge turn; when
#: the nudge turn ends the same way, the run ends (design §2).
IDLE_LIMIT = 1
#: Consecutive turns that ended with an error or a timeout.
TURN_FAILURE_LIMIT = 2


@dataclass(frozen=True)
class Facts:
    """What the supervisor knows between two turns."""
    turns: int = 0             # turns that have ended
    pending: int = 0           # events waiting for the owner
    states: tuple = ()         # the state of every submitted slice
    failed_reason: str = ""    # the reason of a FAILED slice, when there is one
    done: bool = False         # out/done.md is there
    blocked: bool = False      # out/blocked.md is there
    idle_turns: int = 0        # nudge turns without progress since the last progress
    failed_turns: int = 0      # turns in a row that ended in error or timeout
    login_failed: bool = False  # the last turn ended with Claude's login error
    done_refused: bool = False  # the owner was already told that done.md is refused


@dataclass(frozen=True)
class Step:
    step: str
    kind: str = ""       # for TURN
    reason: str = ""     # for FAILED


def next_step(f):
    """The next step of the epic run. See the table in the module docstring."""
    in_flight = any(s in IN_FLIGHT for s in f.states)
    unfinished = any(s not in S.TERMINAL for s in f.states)

    if f.blocked:
        return Step(FAILED, reason="owner_blocked")
    if S.FAILED in f.states:
        return Step(FAILED, reason=f.failed_reason or "slice_failed")
    if f.done and not unfinished and S.MERGED in f.states:
        return Step(REPORT)
    if f.login_failed:
        # A second turn gets the same refusal: the credential is fixed for
        # the life of the container.
        return Step(FAILED, reason="claude_login_failed")
    if f.failed_turns >= TURN_FAILURE_LIMIT:
        return Step(FAILED, reason="owner_turn_failed")
    if f.turns == 0:
        return Step(TURN, kind=START)
    if f.done and not f.done_refused and not in_flight:
        # done.md is a claim. It is accepted only when every submitted slice
        # has ended and at least one has merged. Say so once.
        return Step(TURN, kind=DONE_REFUSED)
    if f.pending:
        return Step(TURN, kind=EVENTS)
    if in_flight:
        return Step(WAIT)
    if f.idle_turns >= IDLE_LIMIT:
        return Step(FAILED, reason="owner_idle")
    return Step(TURN, kind=NUDGE)


# --- event texts ------------------------------------------------------------

SLICES_DIR = "/fsm/context/slices"
#: The delivered copies of orc's notes (epic.py wake_one, wake.NOTES_DIR).
ORC_NOTES_DIR = "/fsm/context/orc-notes"

_REASON_TEXT = {
    "validation": "the validator failed. Read {dir}/validate.log",
    "repeated_kill": ("the validator ran out of memory or a Go test timed out, twice on the same "
                      "head. Read {dir}/validate.log. The next submit uses no round "
                      "(up to 2 times for each slice)"),
    "export_rejected": "the snapshot was refused (a filter or the secret scan). Read {dir}/rejected.md",
    "bad_request": "the submit request was refused. Read {dir}/rejected.md",
    "no_change": "the workspace has no change since this slice's last snapshot",
    "conflict": "it does not apply on the current {base}. Read {dir}/rejected.md",
    "secret_detected": "the secret scan stopped the push. Read {dir}/rejected.md",
    "public_text_refused": ("the public-text check of this private run stopped the slice. "
                            "Read {dir}/rejected.md. The next submit uses no round "
                            "(up to 5 times for each slice)"),
    "diff_unreadable": ("the public-text check could not read a file of this slice. "
                        "Read {dir}/rejected.md: it names the file. Change or remove it"),
    "guard_unavailable": ("the public-text check of this private run could not run on the host, "
                          "so nothing was published. This is not a fault in the slice's text: "
                          "do not reword it. Read {dir}/rejected.md and wait for a person"),
    "parent_new_round": "the slice it builds on has a new round. Submit this slice again",
    "carry_conflict": ("it does not apply on the new round of the slice it builds on. Read "
                       "{dir}/rejected.md. Submit this slice again"),
    "carry_refused": ("the round carried onto the new round of the slice it builds on does not "
                      "pass the checks on the diff that would be published. Read "
                      "{dir}/rejected.md. Submit this slice again"),
    "parent_versions": ("the slice it builds on has more than one new version, so this slice "
                        "was not carried. Merge the newest rounds, then submit this slice again"),
    "reconcile_limit": ("the supervisor could not settle what the slice it builds on did, and "
                        "stopped. Look at the state of both slices, then submit this slice again"),
    "parent_closed": "the slice it builds on has ended without a merge. Submit this slice again, without --builds-on",
    "parent_rejected": ("the slice it builds on was rejected. Submit that slice again first, "
                        "then this one"),
    "checks_failed": ("the checks on its pull request finished with failures. Read "
                      "{dir}/checks.log: the failed CI job logs, which you cannot read from GitHub"),
    "review_findings": "the review on its pull request has findings",
    "queue_kicked": ("the merge queue removed its pull request. Read why on the pull request. "
                     "A new round is needed only when the cause is in this slice; a re-enqueue "
                     "is done by the pipeline, not by you"),
    "conflicting": ("its pull request conflicts with {base}. Fetch origin/{base}, merge it, "
                    "commit the merge, and submit the slice again"),
    "interrupted": "the supervisor restarted while it took the snapshot. Submit this slice again",
    "branch_moved": "its branch on GitHub is not what the supervisor pushed. Read {dir}/rejected.md",
    "withdrawn": "slice-submit gave up waiting before the snapshot was done. Submit this slice again",
}


def slice_event_text(number, rnd, state, reason="", pr=0, commit="", *, base, differ=()):
    """One event line for a slice transition that wakes the owner.

    Every part comes from the supervisor's own records: numbers, a state name,
    a reason code looked up in a fixed table, a commit id, and `base`, the
    run's checked base branch name (basebranch.check), never text from GitHub.
    """
    d = f"{SLICES_DIR}/{int(number)}"
    head = f"slice {int(number)} round {int(rnd)}: {state}"
    late = (f" Round {int(rnd)} was not published: deliver that change as a new slice."
            if reason in ("earlier_round_merged", "earlier_round_closed") else "")
    if state == S.MERGED:
        tail = f"merged as {commit[:40]}" if _is_sha(commit) else "merged"
        old = ""
        if differ:
            names = ", ".join(f"`{_clean_path(c)}`" for c in list(differ)[:5])
            more = f" and {len(differ) - 5} more" if len(differ) > 5 else ""
            old = (f" Your workspace may hold an older version of slice {int(number)}: these files "
                   f"differ from what merged: {names}{more}. If they hold old content by "
                   f"mistake, run: git fetch origin; git merge origin/{base}; then for each "
                   f"file. If this slice did not change the file itself: git checkout "
                   f"origin/{base} -- <file>, or git rm <file> when origin/{base} has no such "
                   f"file. If the file also holds your own changes: do NOT check it out; keep "
                   f"your own changes in it and take out only the old lines. Then git commit. "
                   f"If you restore content from the old version on purpose, submit with "
                   f"--brings-back \"<why>\".")
        return (f"slice {int(number)}: MERGED ({tail}). Before the next submit: commit your "
                f"work, fetch origin/{base}, merge it, commit the merge.{old}{late}")
    if state == S.CLOSED:
        return (f"slice {int(number)}: CLOSED (its pull request #{int(pr)} was closed "
                f"without a merge).{late}")
    text = _REASON_TEXT.get(reason)
    if text is None:
        return f"{head}. Read {d}/status.json"
    where = f" (pull request #{int(pr)})" if pr and state == S.NEEDS_OWNER else ""
    return f"{head}{where}: {text.format(dir=d, base=base)}."


def carried_text(number, rnd, parent, parent_round):
    """The note for the owner about a slice that the supervisor carried onto a
    new round of the slice it builds on (design §4, "Carry"). It wakes no one:
    the owner reads it in its next turn, which a different event started.
    Every part is a number from the supervisor's own records."""
    n, p, r = int(number), int(parent), int(parent_round)
    return (f"slice {n} round {int(rnd)}: carried onto round {r} of slice {p}. The supervisor "
            f"merged this slice's own change onto that round, with no round of yours used, and "
            f"validates it again. Your workspace does not hold this merge. When you submit "
            f"slice {n} again, or a slice that builds on it, it is measured against the "
            f"version that your workspace has, then put on round {r}: nothing of that round is "
            f"undone. To take back a change of round {r} on purpose, first merge that round "
            f"into your workspace. This works for one new version of slice {p}: if it gets "
            f"another before you submit slice {n}, you get an event that names what to merge.")


def parent_versions_text(number, rnd, parent, parent_round):
    """The event for a slice that was not carried: its parent has more than one
    version after the one that the owner's last submit of the slice stood on."""
    n, p, r = int(number), int(parent), int(parent_round)
    return (f"slice {n} round {int(rnd)}: STALE: slice {p} has more than one new version since "
            f"your last submit of this slice, so the supervisor did not carry it. Merge round "
            f"{r} of slice {p}, and the newest round of every slice below it, into your "
            f"workspace. Then submit slice {n} again.")


def _clean_line(text, limit=80):
    return _clean_path(text)[:limit]


_PLAIN_PATH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./+-]*")


def _what_to_do_with(path, pure, lines, in_base, base):
    """One file of the refusal: take it from the base branch only when the
    workspace file is an old version of the merged slice (`pure`); else take
    out only the old lines. A name with more than plain characters gets no
    command: only its cleaned name."""
    p = _clean_path(path)
    plain = _PLAIN_PATH_RE.fullmatch(str(path)) is not None
    q = shlex.quote(str(path))
    if pure and plain and in_base:
        return f"`{p}`: git checkout origin/{base} -- {q}"
    if pure and plain:
        return f"`{p}`: git rm {q}"
    if pure:
        return (f"`{p}`: the name has special characters, so no command is given; take the "
                f"file from origin/{base} by hand (or remove it when origin/{base} lacks it)")
    shown = "; ".join(f'"{_clean_line(x)}"' for x in list(lines)[:3])
    return (f"`{p}`: do NOT check it out. Keep your own changes in it and take out only the "
            f"old lines" + (f", for example {shown}" if shown else ""))


#: names in the answer of a submit; the rest is counted (the note of the run holds all)
ANSWER_FILES_MAX = 50
ANSWER_FILES_CHARS = 1300


def _file_items(items):
    """(text, shown, total): `items` is [(path, old lines)]. A file with old lines
    shows up to 3 of them (cut at 80 characters, cleaned); a file that is wholly
    old shows its name only. At most ANSWER_FILES_MAX files and
    ANSWER_FILES_CHARS characters are shown; the rest is counted."""
    parts, size = [], 0
    for path, lines in items[:ANSWER_FILES_MAX]:
        one = f"`{_clean_path(path)}`"
        if lines:
            one += " (old lines: " + "; ".join(f'"{_clean_line(x)}"' for x in list(lines)[:3]) + ")"
        if parts and size + len(one) > ANSWER_FILES_CHARS:
            break
        parts.append(one)
        size += len(one) + 2
    rest = len(items) - len(parts)
    text = ", ".join(parts)
    if rest > 0:
        text += (f" and {rest} more (the full list is in the note record of this submit in "
                 f"state.jsonl)")
    return text


def taken_from_base_text(items, base):
    """Said with the accepted answer: files in which the workspace held an
    older version of a merged slice, and the snapshot took the merged version
    from origin/<base> for the old content. `items` is [(path, old lines)]."""
    return (f"These files were taken from origin/{base}, because the workspace held an older "
            f"version of a slice that merged: {_file_items(items)}. If you wanted the old "
            f'content back on purpose, submit again with --brings-back "<why>".')


def brought_back_text(items):
    """Said with the accepted answer of a submit with --brings-back: every file
    in which the old version of a merged slice is kept as the slice's change.
    `items` is [(path, old lines)]."""
    return (f"--brings-back: these files hold an older version of a slice that merged, and it "
            f"is kept as your change: {_file_items(items)}. When you did not mean one of these "
            f"files, take the old lines out and submit again.")


def merged_conflict_text(conflicted, parent, rnd, base):
    """A submit after slice `parent` merged: the workspace holds an older version
    of it, and the own change does not merge with the merged version in these
    files."""
    names = ", ".join(f"`{_clean_path(c)}`" for c in list(conflicted)[:5])
    more = f" and {len(conflicted) - 5} more" if len(conflicted) > 5 else ""
    return (f"Slice {int(parent)} has merged, and your workspace holds an older version of it. "
            f"Your change does not merge with the merged version in: {names}{more}. What to do "
            f"next, in this order: 1. git fetch origin  2. git merge origin/{base}  3. for each "
            f"file: do NOT check it out; resolve the conflict, keep your own changes and the "
            f"merged version of slice {int(parent)} (git show origin/{base}:<file>)  "
            f"4. git commit  5. slice-check  6. slice-submit again. This request used no round.")


def reintroduced_text(hits, base):
    """The answer to a submit whose diff brings back content that a slice took
    out before it merged. `hits` is [(path, slice, round_had, round_out, pure,
    lines, in_base)]: the slice had the content in round `round_had` and took
    it out by round `round_out`. `pure`: the file differs from the base branch
    only by that old content, so it can be taken from the base branch; else
    only the old `lines` (3 at most, cut at 80 characters) are taken out. No
    round."""
    shown = list(hits)[:5]
    names = ", ".join(f"`{_clean_path(h[0])}` (slice {int(h[1])}, in round {int(h[2])}, taken "
                      f"out by round {int(h[3])})" for h in shown)
    more = f" and {len(hits) - 5} more" if len(hits) > 5 else ""
    todo = "; ".join(_what_to_do_with(h[0], h[4], h[5], h[6], base) for h in shown)
    return (f"the workspace holds content that a slice took out before it merged, and this "
            f"submit would bring it back as your change: {names}{more}. What to do next, if it "
            f"came from an old branch, in this order: 1. git fetch origin  2. git merge "
            f"origin/{base}  3. for each file: {todo}{more and '; the same for the others'}  "
            f"4. git commit  5. slice-check  6. slice-submit again. "
            f"If you bring it back on purpose (a part moved to this slice): "
            f'slice-submit again with --brings-back "<why>", for example '
            f'--brings-back "part of slice N moved here". The reason goes to the run state '
            f"only. This request used no round.")


def early_refusal_text(dev, conflicted, base):
    """The answer to a submit that stands on an unmerged parent and does not
    apply on the current base commit `dev` in files of its own. No round."""
    names = ", ".join(f"`{_clean_path(c)}`" for c in list(conflicted)[:5])
    more = f" and {len(conflicted) - 5} more" if len(conflicted) > 5 else ""
    return (f"this slice does not apply on the {base} commit {str(dev)[:12]} ({names}{more}). "
            f"Fetch origin/{base}, merge it in the workspace, fix the conflicts, commit the "
            f"merge, and submit again. This request used no round.")


def carried_submit_conflict_text(parent, parent_round, conflicted):
    """The answer to a submit that stands on a slice that was carried (or is a
    new round of one): the workspace does not merge with slice `parent` as the
    supervisor holds it now (its round `parent_round`, which may hold a newer
    round of a slice below it). No round is used."""
    names = ", ".join(f"`{_clean_path(c)}`" for c in list(conflicted)[:5])
    more = f" and {len(conflicted) - 5} more" if len(conflicted) > 5 else ""
    return (f"the workspace does not merge with slice {int(parent)} as the supervisor holds it "
            f"now (its round {int(parent_round)}, carried onto the newest round of the slices "
            f"below it): {names}{more}. Merge the newest round of slice {int(parent)} and of "
            f"the slices below it into your workspace, fix these files, and submit again. "
            f"This request used no round.")


def carry_waits_text(number, rnd, parent):
    """The note for the owner about a slice that waits, in CARRY, for the
    slice it builds on, which waits for the owner. It wakes no one."""
    return (f"slice {int(number)} round {int(rnd)}: waits for slice {int(parent)}, which needs "
            f"your submit first. You need not submit slice {int(number)} again: after your next "
            f"round of slice {int(parent)} the supervisor carries it onto that round, if its "
            f"change still applies. If it does not apply you get an event.")


def carry_conflict_text(number, rnd, parent, conflicted, *, dir=SLICES_DIR):
    """The event for a slice that the supervisor could not carry onto the new
    round of the slice it builds on. `conflicted` are the paths that git
    names; they are cleaned and at most 5 are named, the rest is in
    rejected.md."""
    names = [_clean_path(c) for c in conflicted[:5]]
    more = f" and {len(conflicted) - 5} more" if len(conflicted) > 5 else ""
    return (f"slice {int(number)} round {int(rnd)}: {S.STALE}: it does not apply on the new round of "
            f"slice {int(parent)} ({', '.join(names) or 'no file named'}{more}). Read "
            f"{dir}/{int(number)}/rejected.md. Submit this slice again.")


def _clean_path(p):
    return "".join(c if c.isprintable() and c not in "`'\"" else "?" for c in str(p))[:200]


def repeat_text(number, rnd, state, base):
    """The answer to a submit that repeats the tree and base of the round the
    slice is in, while the slice waits on the owner. `base` is the run's
    checked base branch name."""
    return (f"Slice {int(number)} stays {state}: round {int(rnd)} used this tree on this "
            f"{base} commit. Change the workspace, or merge a newer origin/{base} (commit "
            f"the merge), and submit again.")


def parent_newer_text(m, base_sha, under, base):
    """--builds-on m refused: slice m was submitted on a newer base commit
    than the one /workspace is built on."""
    return (f"--builds-on {int(m)}: /workspace is built on {base} commit {base_sha[:12]}. "
            f"Slice {int(m)} was submitted on a newer one ({under[:12]}). Merge origin/{base} "
            f"into /workspace, commit the merge, and submit again")


def parent_conflict_text(m, base_sha, conflicted, base):
    """--builds-on m refused: slice m does not apply on the base commit
    /workspace is built on."""
    m = int(m)
    return (f"--builds-on {m}: slice {m} as it was submitted does not apply on {base} "
            f"commit {base_sha[:12]}, which /workspace is built on (" + ", ".join(conflicted[:10])
            + f"). Submit slice {m} again first, with the files of slice {m} only: put "
              f"the files of this slice away for that submit (a branch, a stash), then "
              f"bring them back and submit this slice")


def sync_conflict_rejected(rnd, dev, conflicted, base):
    """(title, lines) of rejected.md for a round that does not apply on the
    current base commit `dev`."""
    return (f"Conflicts with {base}",
            [f"Round {int(rnd)} does not apply on the {base} commit `{dev}`. Files:", ""]
            + [f"- `{c}`" for c in conflicted]
            + ["", f"Fetch origin/{base}, merge it in the workspace, fix the conflicts, "
                   "commit the merge, and submit the slice again."])


def base_moved_text(number, rnd, pr, base):
    """The event line for a slice whose checks failed when the base branch
    moved since (slices.py `base_moved`). `base` is the run's checked base
    branch name (basebranch.check), never text from GitHub."""
    where = f" (pull request #{int(pr)})" if pr else ""
    return (f"slice {int(number)} round {int(rnd)}: {S.NEEDS_OWNER}{where}: its checks failed and "
            f"origin/{base} has moved since. Fetch origin/{base}, merge it, commit the merge, "
            f"and submit the slice again.")


def orc_note_text(number, rnd, pr, sha256):
    """The event line of an orc wake (wake.py, `po-act.sh wake`): orc wrote a
    note for slice `number`, and the supervisor copied its checked bytes to
    ORC_NOTES_DIR/<sha256>.md (read-only in the container). The note's text
    is never part of the event."""
    if not (isinstance(sha256, str) and len(sha256) == 64
            and all(c in "0123456789abcdef" for c in sha256)):
        raise ValueError("not a SHA-256")
    where = f" (pull request #{int(pr)})" if pr else ""
    return (f"slice {int(number)} round {int(rnd)}{where}: orc wrote a note for you. "
            f"Read {ORC_NOTES_DIR}/{sha256}.md.")


def given_up(s, book=None):
    """A slice the owner may leave behind: it waits for the owner and has no
    pull request. With `book`, a slice in CARRY that waits for a parent that
    needs the owner counts as well: it is a STALE slice that the supervisor
    would carry after the owner's next round of the parent."""
    if s.state in (S.REJECTED, S.STALE):
        return not s.ctx.published
    return (book is not None and s.state == S.CARRY and not s.ctx.published
            and waits_for_owner(book, s))


def waits_for_owner(book, s):
    """A slice in WAIT_PARENT or CARRY whose parent, or a parent further up,
    waits for the owner: it moves only when the owner submits something. For
    a CARRY slice only a parent that is REJECTED or STALE counts: a parent in
    NEEDS_OWNER has a candidate that the slice is carried onto at once."""
    seen = set()
    while s is not None and s.state in (S.WAIT_PARENT, S.CARRY) and s.number not in seen:
        seen.add(s.number)
        carry = s.state == S.CARRY
        s = book.get(s.ctx.builds_on) if s.ctx.builds_on else None
        if s is not None and s.state in ((S.REJECTED, S.STALE) if carry else S.OWNER_TURN):
            return True
    return False


def _is_sha(text):
    return isinstance(text, str) and len(text) == 40 and all(c in "0123456789abcdef" for c in text)


NUDGE_TEXT = (
    "Nothing is in flight and no event is waiting. Continue the epic: submit the next "
    "slice, or write /fsm/out/done.md when every success criterion is delivered by a "
    "merged slice, or write /fsm/out/blocked.md with the reason when you cannot continue. "
    "A second turn in a row with none of these ends the run."
)

TURN_FAILED_TEXT = ("Your last turn ended with an error before it finished. Check the "
                    "workspace and your state.md, then continue.")
TURN_TIMEOUT_TEXT = ("Your last turn reached its time limit and was stopped. Check the "
                     "workspace and your state.md, then continue.")

RESTART_TEXT = (
    "The container was restarted. Build caches and helper processes are gone. "
    "Read your state.md before you continue."
)


def done_refused_text(states_by_slice):
    """Why done.md was not accepted. `states_by_slice` is {number: state}."""
    open_ = [f"slice {n} is {s}" for n, s in sorted(states_by_slice.items())
             if s not in S.TERMINAL]
    if open_:
        why = "; ".join(open_)
    elif not states_by_slice:
        why = "no slice was submitted"
    else:
        why = "no slice has merged"
    return (f"/fsm/out/done.md was not accepted and was removed: {why}. The run ends only "
            "when every submitted slice is MERGED or CLOSED and at least one is MERGED.")


def render_turn(kind, events=(), extra=""):
    """The prompt text of one turn after the first (the first turn's prompt is
    the image-baked template; this text is appended to it when not empty)."""
    lines = []
    if events:
        lines.append("Events since your last turn:")
        lines += [f"- {e}" for e in events]
    if kind == NUDGE:
        lines.append(NUDGE_TEXT)
    if extra:
        lines.append(extra)
    return "\n".join(lines) + ("\n" if lines else "")


def drop_older(texts):
    """`texts` without its older half, for a turn text that is too long. Events
    that tell the owner what to do before its next submit (STALE) are never
    dropped: the supervisor counts every event of the turn as read. None when
    only such events are left."""
    keep = [e for e in texts if ": STALE: " in e]
    rest = [e for e in texts if ": STALE: " not in e]
    if not rest:
        return None
    rest = rest[(len(rest) + 1) // 2:]
    return [e for e in texts if e in keep or e in rest]


# --- queue and history --------------------------------------------------------

class OwnerLog:
    """The event queue and the turn history of one epic run.

    `run` is a state.RunDir (anything with `records()` and `append()`).
    """

    def __init__(self, run):
        self.run = run
        self.events = []        # [{"id", "text"}] in order
        self.delivered = 0      # events[:delivered] reached the owner in an ended turn
        self.turns = 0          # ended turns
        self.open_turn = None   # {"turn", "kind", "upto"} of a started, not ended turn
        self.idle_turns = 0
        self.failed_turns = 0
        self.login_failed = False
        self.done_refused = False
        self.session_id = ""
        for rec in run.records():
            self._replay(rec)

    def _replay(self, rec):
        kind = rec.get("type")
        if kind == "owner_event":
            self.events.append({"id": rec["id"], "text": rec["text"],
                                **({"wake": False} if rec.get("wake") is False else {})})
        elif kind == "owner_session":
            self.session_id = rec["session_id"]
        elif kind == "owner_turn_start":
            self.open_turn = {"turn": rec["turn"], "kind": rec["kind"], "upto": rec["upto"]}
        elif kind == "owner_turn_end":
            self._close(rec["turn"], rec["upto"], rec["ok"], rec["progress"], rec["kind"],
                        bool(rec.get("login_failed")), bool(rec.get("timed_out")))

    def _close(self, turn, upto, ok, progress, kind, login_failed=False, timed_out=False):
        self.turns = turn
        self.open_turn = None
        self.login_failed = login_failed and not ok
        if ok:
            self.delivered = max(self.delivered, upto)
            self.failed_turns = 0
        elif timed_out and progress:
            # Not a failed turn. A turn with an accepted submit made
            # progress; only its events stay undelivered. (Added when a turn
            # could run on after the owner ended it; since Issue #183 the
            # turn ends at most OWNER_BG_WAIT_CEILING_MS after that.)
            self.failed_turns = 0
        else:
            self.failed_turns += 1
        # done.md was refused once, whether that turn ended or failed: an
        # owner that makes the refusal turn fail must not get it again.
        if kind == DONE_REFUSED:
            self.done_refused = True
        # A nudge turn without progress counts whether it ended, failed or
        # timed out: an owner that lets every nudge run into the time limit
        # must not get a new nudge each time.
        if kind == NUDGE and not progress:
            self.idle_turns += 1
        if progress:
            self.idle_turns = 0
            self.done_refused = False

    # -- events --

    def push(self, text, wake=True):
        """Queue one event text for the owner. Returns its id. `wake=False`
        queues a note: the owner reads it in its next turn, but it starts no
        turn by itself (design §4, "Carry")."""
        eid = len(self.events) + 1
        extra = {} if wake else {"wake": False}
        self.run.append("owner_event", id=eid, text=text, **extra)
        self.events.append({"id": eid, "text": text, **extra})
        return eid

    def last_event_read(self, prefix):
        """None when no event starts with `prefix`; else whether the last such
        event reached the owner (a turn that ended, or the turn now open)."""
        ids = [e["id"] for e in self.events if e["text"].startswith(prefix)]
        if not ids:
            return None
        seen = max(self.delivered, self.open_turn["upto"] if self.open_turn else 0)
        return ids[-1] <= seen

    def pending(self):
        return [e["text"] for e in self.events[self.delivered:]]

    def waking_pending(self):
        """How many undelivered events wake the owner. A note (`push(text,
        wake=False)`) waits for the next turn that a waking event starts."""
        return sum(1 for e in self.events[self.delivered:] if e.get("wake", True))

    @staticmethod
    def _effective_state(book, s):
        """The state `next_step` sees: a slice in WAIT_PARENT or CARRY whose
        parent waits for the owner counts as STALE."""
        return S.STALE if waits_for_owner(book, s) else s.state

    # -- session --

    def set_session(self, session_id):
        self.run.append("owner_session", session_id=session_id)
        self.session_id = session_id

    # -- turns --

    def begin_turn(self, kind):
        """Record the start of the next turn. Returns (turn number, event texts).

        The turn takes every event queued so far.
        """
        if self.open_turn is not None:
            raise RuntimeError(f"turn {self.open_turn['turn']} was started and has not ended")
        turn, upto = self.turns + 1, len(self.events)
        texts = self.pending()
        self.run.append("owner_turn_start", turn=turn, kind=kind, upto=upto,
                        events=[e["id"] for e in self.events[self.delivered:]])
        self.open_turn = {"turn": turn, "kind": kind, "upto": upto}
        return turn, texts

    def end_turn(self, *, ok, progress, exit_code=None, timed_out=False, seconds=0,
                 login_failed=False):
        """Record the end of the open turn.

        ok        the session ended with exit code 0 inside its time limit
        progress  the supervisor accepted a snapshot during the turn. A
                  refused request, done.md and blocked.md are not progress.

        login_failed  the turn did not end ok and its output ends with Claude
                      Code's login error (owner_session.is_login_failure)

        A turn that did not end ok queues one event that says so, so the next
        turn tells the owner.
        """
        login_failed = bool(login_failed) and not ok
        if self.open_turn is None:
            raise RuntimeError("no turn is open")
        t = self.open_turn
        self.run.append("owner_turn_end", turn=t["turn"], kind=t["kind"], upto=t["upto"],
                        ok=bool(ok), progress=bool(progress), exit_code=exit_code,
                        timed_out=bool(timed_out), seconds=int(seconds),
                        login_failed=login_failed)
        self._close(t["turn"], t["upto"], bool(ok), bool(progress), t["kind"], login_failed,
                    bool(timed_out))
        if not ok:
            self.push(TURN_TIMEOUT_TEXT if timed_out else TURN_FAILED_TEXT)

    def resume_turn(self):
        """After a supervisor restart: the turn that was open, to run again.

        Returns (turn number, kind, event texts) -- the same events the turn
        was started with -- or None when no turn is open. Nothing is recorded:
        the turn is still the open turn and `end_turn` closes it.
        """
        if self.open_turn is None:
            return None
        t = self.open_turn
        texts = [e["text"] for e in self.events[self.delivered:t["upto"]]]
        return t["turn"], t["kind"], texts

    def facts(self, book, *, done, blocked):
        """The Facts for `next_step`, from this log and a slices.SliceBook.

        A slice that waits for the owner in REJECTED or STALE and never had a
        pull request is not counted: nothing of it is on GitHub, and the owner
        may give it up (for example, deliver the change in another slice). It
        has no way to an end state other than a new round, so counting it
        would make done.md impossible to accept.

        A slice in WAIT_PARENT whose parent waits for the owner is counted as
        waiting for the owner too (as STALE): nothing will happen to it by
        itself, so it is not "in flight".
        """
        states = tuple(self._effective_state(book, s) for s in book.slices.values()
                       if s.state != S.NEW and not given_up(s, book))
        failed = next((s.reason for s in book.slices.values() if s.state == S.FAILED), "")
        return Facts(turns=self.turns, pending=self.waking_pending(),
                     states=states, failed_reason=failed, done=done, blocked=blocked,
                     idle_turns=self.idle_turns, failed_turns=self.failed_turns,
                     login_failed=self.login_failed,
                     done_refused=self.done_refused)
