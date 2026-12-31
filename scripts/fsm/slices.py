#!/usr/bin/env python3
"""
slices: the per-slice state machine of `epic` mode.

An epic run holds one owner session and many slices. Each slice is a small
state machine of its own. This module is that machine and its records; it
starts no container and runs no git command. The supervisor drives it.

    NEW ─submitted─▶ SNAPSHOT ─ok─▶ SYNC ─▶ VALIDATE ─pass─▶ PUBLISH ─▶ LANDING
                        │ ok, parent slice not merged
                        ▼
                    VALIDATE ─pass─▶ WAIT_PARENT ─parent_merged─▶ SYNC

Carry. A slice in VALIDATE or WAIT_PARENT whose parent gets a new round, or is
refused, goes to CARRY, a state of the supervisor: epic.py `do_slice_carry`
puts the slice's own change on the parent's new candidate and the slice is
validated again (`carried`), with no wake and no round used. A change that
does not apply, a second newer version of the parent, a parent that ended or
merged another version: STALE as before. A silent carry is allowed only when
exactly one version of the parent exists after the version that the slice's
own last submit stood on (`Slice.versions`, epic.py `do_slice_carry`).
CARRY waits for a parent that waits for the owner; every wait ends (see
EPIC-DESIGN.md section 4).

Where a story run starts a fix or resolve session, a slice stops in a state
that hands the work back to the owner: REJECTED, STALE or NEEDS_OWNER. The
owner repairs its workspace and submits the same slice number again. That is
a new round. A `submitted` event consumes one round of `round_budget`
(default 3); every loop in the table passes through `submitted`, so each
slice terminates.

Free resubmit. One kind of new round uses no round of the budget: the owner
merged the base branch tip (or resolved a conflict with it) and the slice's
own diff is the same patch as before. The supervisor decides that from git
data it computes itself (epic.py `free_resubmit`) and names the new base in
`take(..., free_base=)`. The book allows it once per base commit
(`free_bases`); a second request on the same base takes a round. A free round
never adds to `round_budget`. A slice still terminates: each free round needs
a base commit it never had a free round on, and the run's base branch has a
finite number of commits. A private run (epic.py `guard_free_base`) also
gives a free round to the submit after a refusal by its public-text check
alone, keyed `guard:<round>`, at most epic.GUARD_FREE_ROUNDS for each slice.
Any run (epic.py `kill_free_base`) gives one to the submit after an OOM kill or
Go test timeout that repeated on the same head, keyed `kill:<round>`, at most
epic.KILL_FREE_ROUNDS for each slice.

Table rules are those of transitions.py: `TABLE` maps (state, event) to an
ordered list of edges, `transition()` takes the first edge whose guard holds,
and it raises `InvalidTransition` for a pair that is not in the table and for
a pair whose guards all fail. There are no implicit edges.

Records. `SliceBook` keeps every slice of a run in the run's `state.jsonl`
under record types of its own (`slice_transition`, `slice_candidate`,
`slice_pr`), keyed by slice and round, so a restarted supervisor rebuilds the
book from the file. The story-run reader (`RunDir.last_transition`) only
reads `transition` records and does not see them.

Parent rule. `resolve_parent()` decides what a slice's diff is measured
against: the base commit, or the snapshot commit of the current round of
the slice it builds on while that slice has not merged.

Parent events. `parent_merged`, `parent_new_round`, `parent_closed` and
`parent_rejected` are sent by the book itself, to the slices that build on a
slice that changed.
`take()` refuses them from a caller. A crash can cut the book's records
between a slice's transition and the events of its dependents;
`SliceBook.reconcile()` sends what is missing and the supervisor calls it at
every start.

Pull request events. `merged` and `closed` are valid in every state of a
slice that has a pull request: the pull request of an earlier round stays
open, and can merge or be closed, while a later round is on its way. The
signals `checks_failed`, `review_findings` and `queue_kicked` are valid in
LANDING only; the caller sends none of them while the slice waits for the
owner in NEEDS_OWNER.
"""

import re
from dataclasses import dataclass, asdict, field

from transitions import InvalidTransition, DEFAULT_VALIDATOR_RETRIES

NEW = "NEW"
SNAPSHOT = "SNAPSHOT"
VALIDATE = "VALIDATE"
WAIT_PARENT = "WAIT_PARENT"
SYNC = "SYNC"
PUBLISH = "PUBLISH"
LANDING = "LANDING"
REJECTED = "REJECTED"
STALE = "STALE"
NEEDS_OWNER = "NEEDS_OWNER"
CARRY = "CARRY"
MERGED = "MERGED"
CLOSED = "CLOSED"
FAILED = "FAILED"

STATES = (NEW, SNAPSHOT, VALIDATE, WAIT_PARENT, SYNC, PUBLISH, LANDING,
          REJECTED, STALE, NEEDS_OWNER, CARRY, MERGED, CLOSED, FAILED)
#: No event leaves these. FAILED pauses the whole epic run.
TERMINAL = frozenset({MERGED, CLOSED, FAILED})
#: The supervisor is working on the slice; no owner action is expected.
ACTIVE = frozenset({SNAPSHOT, VALIDATE, SYNC, PUBLISH})
#: The slice waits for the owner to submit a new round.
OWNER_TURN = frozenset({REJECTED, STALE, NEEDS_OWNER})
NON_TERMINAL = tuple(s for s in STATES if s not in TERMINAL)

#: A transition into one of these states wakes the owner (design §5).
WAKES_OWNER = frozenset({REJECTED, STALE, NEEDS_OWNER, MERGED, CLOSED})

DEFAULT_ROUND_BUDGET = 3
#: Times one round of a published slice may wake the owner for its pull
#: request (failed checks, review findings, a queue removal, a conflict). What
#: woke the owner can go away and come back without a new round; each wake is
#: an owner turn, so the number is bounded. After the last one the round only
#: waits: for a merge, a close, or a new round.
DEFAULT_WAKE_BUDGET = 5
#: Times one round of a slice may be carried onto a new round of the slice it
#: builds on (design §4, "Carry"). A carry uses no round of the budget and
#: wakes no one, but each one starts a full validation, so the number is
#: bounded. After the last one the next new round of the parent takes the
#: slice to STALE, as before carry existed. A new round of the slice itself
#: starts the count again.
MAX_SLICE = 999
#: Sent only by the book, to the slices that build on a slice that changed.
PARENT_EVENTS = frozenset({"parent_merged", "parent_new_round", "parent_closed",
                           "parent_rejected"})
#: A slice in one of these states can still be told that its parent changed.
ON_PARENT = frozenset({SNAPSHOT, VALIDATE, WAIT_PARENT, CARRY})


@dataclass
class SliceCtx:
    """Everything a guard may read. Serialised into every slice_transition record."""
    slice: int = 0
    round: int = 0                 # 0 before the first submit
    round_budget: int = DEFAULT_ROUND_BUDGET   # rounds still allowed
    validator_retries: int = DEFAULT_VALIDATOR_RETRIES
    builds_on: int = 0             # slice number this round is built on; 0 = none
    parent_round: int = 0          # the round of `builds_on` this round stands on
    parent_merged: bool = False    # the slice in `builds_on` has merged
    synced: bool = False           # candidate is on the develop tip it will be published on
    published: bool = False        # a PR exists for this slice
    #: The round and carry count that the latest publish pushed. The pull
    #: request that merges is this version, whatever round the slice is in now.
    published_round: int = 0
    published_carries: int = 0
    wakes: int = DEFAULT_WAKE_BUDGET  # wakes for the pull request left in this round
    #: Carries of this round onto a new round of the parent (CARRY). The pair
    #: (parent_round, parent_carries) names the version of the parent that
    #: this round stands on: a parent changes version by a new round and by
    #: being carried itself.
    carries: int = 0
    parent_carries: int = 0
    #: Base commits on which this slice had a free resubmit (one each), and
    #: the `guard:<round>` and `kill:<round>` keys of its other free rounds.
    free_bases: list = field(default_factory=list)
    #: The base commit of a free resubmit the supervisor asks for. Set by
    #: SliceBook.take for one `submitted` transition only; always "" in a record.
    free_base: str = ""

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        known = {k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__}
        return cls(**known)


def _waits_for_parent(c):
    return bool(c.builds_on) and not c.parent_merged


GUARDS = {
    "always": lambda c: True,
    "free_resubmit": lambda c: bool(c.free_base) and c.free_base not in c.free_bases,
    "round_left": lambda c: c.round_budget > 0,
    "round_spent": lambda c: c.round_budget <= 0,
    "synced": lambda c: c.synced,
    "ready_for_sync": lambda c: (not c.synced) and not _waits_for_parent(c),
    "on_unmerged_parent": lambda c: (not c.synced) and _waits_for_parent(c),
    "validator_retry_left": lambda c: c.validator_retries > 0,
    "validator_retry_spent": lambda c: c.validator_retries <= 0,
    "published": lambda c: c.published,
    "wake_left": lambda c: c.wakes > 0,
}


@dataclass(frozen=True)
class Edge:
    guard: str
    to: str
    reason: str = ""
    consume: str = ""          # "round" | "free_round" | "validator_retry" | "wake" | "carry"
    sets_synced: bool = False
    sets_published: bool = False
    sets_parent_merged: bool = False


_SUBMIT = [
    # Checked first: a free resubmit is allowed at 0 rounds left too.
    Edge("free_resubmit", SNAPSHOT, consume="free_round"),
    Edge("round_left", SNAPSHOT, consume="round"),
    Edge("round_spent", FAILED, reason="slice_budget"),
]

TABLE = {
    # A new round. Allowed where the owner may act; SNAPSHOT, SYNC and PUBLISH
    # are short supervisor steps, so a submit request waits for them to end.
    (NEW, "submitted"): _SUBMIT,
    (REJECTED, "submitted"): _SUBMIT,
    (STALE, "submitted"): _SUBMIT,
    (NEEDS_OWNER, "submitted"): _SUBMIT,
    (WAIT_PARENT, "submitted"): _SUBMIT,
    (LANDING, "submitted"): _SUBMIT,
    # VALIDATE can take over an hour: a new round replaces the running one.
    (VALIDATE, "submitted"): _SUBMIT,

    # SNAPSHOT ------------------------------------------------------------
    # A slice with no unmerged parent goes onto the develop tip first, so the
    # validator runs once, on the tree that is published. A slice on an
    # unmerged parent is validated on that parent now and synced later.
    (SNAPSHOT, "ok"): [
        Edge("ready_for_sync", SYNC),
        Edge("on_unmerged_parent", VALIDATE),
    ],
    (SNAPSHOT, "bad_request"): [Edge("always", REJECTED, reason="bad_request")],
    (SNAPSHOT, "unchanged"): [Edge("always", REJECTED, reason="no_change")],
    (SNAPSHOT, "violation"): [Edge("always", REJECTED, reason="export_rejected")],
    # (An early look at the base branch at a submit refuses the request before
    # a round is taken: it is no event of the slice.)

    # VALIDATE ------------------------------------------------------------
    (VALIDATE, "pass"): [
        Edge("synced", PUBLISH),
        Edge("on_unmerged_parent", WAIT_PARENT),
        Edge("ready_for_sync", SYNC),
    ],
    # (The supervisor names the reason `repeated_kill` instead when the next
    # submit is free, epic.py `_collect_one`.)
    (VALIDATE, "fail"): [Edge("always", REJECTED, reason="validation")],
    (VALIDATE, "infra_error"): [
        Edge("validator_retry_left", VALIDATE, consume="validator_retry"),
        Edge("validator_retry_spent", FAILED, reason="validator_error"),
    ],
    # The parent got a new round or was closed while this slice was validated
    # on top of it: the result would describe a tree that no longer exists.
    # The slice is not given back to the owner at once. It goes to CARRY: the
    # supervisor puts the slice's own change on the parent's new candidate
    # (epic.py `do_slice_carry`) and validates that. Only when that cannot be
    # done (a conflict, the limit, a parent that is gone) it is STALE, as before.
    (VALIDATE, "parent_new_round"): [
        Edge("on_unmerged_parent", CARRY, reason="parent_new_round"),
    ],
    (VALIDATE, "parent_closed"): [Edge("on_unmerged_parent", STALE, reason="parent_closed")],

    # The parent merged while this slice is still in SNAPSHOT or VALIDATE: the
    # slice only learns it, and goes to SYNC at its next event (`ok`, `pass`).
    (SNAPSHOT, "parent_merged"): [Edge("on_unmerged_parent", SNAPSHOT, sets_parent_merged=True)],
    (VALIDATE, "parent_merged"): [Edge("on_unmerged_parent", VALIDATE, sets_parent_merged=True)],
    (SNAPSHOT, "parent_new_round"): [Edge("on_unmerged_parent", STALE, reason="parent_new_round")],
    (SNAPSHOT, "parent_closed"): [Edge("on_unmerged_parent", STALE, reason="parent_closed")],
    # The parent's current round was REJECTED while this slice stood on it.
    # Every way out of REJECTED (a new round, an earlier round that merges or
    # closes, the budget) makes this slice STALE; it goes there now, so no
    # validator runs (or keeps running) on a tree that will not ship. A
    # validation in flight is cancelled and its result does not count
    # (epic.py). Sent only at the rejection: a round the owner submits later
    # on the REJECTED slice is the owner's choice, and reconcile() does not
    # send it (a crash between the two records leaves the dependent to be
    # validated, as before this event). The slice does not go to STALE and
    # does not wake the owner (the REJECTED parent does): it waits in CARRY,
    # with its validator stopped, for a new round of the parent.
    (SNAPSHOT, "parent_rejected"): [Edge("on_unmerged_parent", STALE, reason="parent_rejected")],
    (VALIDATE, "parent_rejected"): [Edge("on_unmerged_parent", CARRY, reason="parent_rejected")],

    # WAIT_PARENT ---------------------------------------------------------
    (WAIT_PARENT, "parent_merged"): [Edge("always", SYNC, sets_parent_merged=True)],
    (WAIT_PARENT, "parent_new_round"): [
        Edge("always", CARRY, reason="parent_new_round"),
    ],
    (WAIT_PARENT, "parent_closed"): [Edge("always", STALE, reason="parent_closed")],
    (WAIT_PARENT, "parent_rejected"): [Edge("always", CARRY, reason="parent_rejected")],

    # CARRY ---------------------------------------------------------------
    # The slice stands on a round of its parent that has been replaced. The
    # supervisor carries it onto the parent's current candidate when that
    # exists and the parent is not waiting for the owner; until then the slice
    # waits, and nothing wakes the owner for the wait. Every wait ends: by a
    # carry, by STALE (conflict, limit, parent merged earlier, closed or gone,
    # or a host error), or by the owner's own submit of the slice.
    (CARRY, "carried"): [Edge("always", VALIDATE, consume="carry")],
    (CARRY, "carry_conflict"): [Edge("always", STALE, reason="carry_conflict")],
    (CARRY, "carry_failed"): [Edge("always", STALE, reason="parent_new_round")],
    (CARRY, "early_conflict"): [Edge("always", REJECTED, reason="conflict")],
    # (A new round or a rejection of the parent is no event for a slice in
    # CARRY: it waits for the parent's current candidate anyway, so the book
    # does not send those two events to it.)
    (CARRY, "parent_closed"): [Edge("always", STALE, reason="parent_closed")],
    # The round of the parent that merged is exactly the one this slice stands
    # on (the book sends this event for no other): nothing is left to carry,
    # the slice goes on to SYNC as a slice that waited for its parent. A
    # parent round that merged and is not the one the slice stands on is no
    # event for it: the carry step finds the parent merged and the slice is
    # STALE.
    (CARRY, "parent_merged"): [Edge("always", SYNC, sets_parent_merged=True)],
    (CARRY, "submitted"): _SUBMIT,

    # SYNC ----------------------------------------------------------------
    (SYNC, "up_to_date"): [Edge("always", VALIDATE, sets_synced=True)],
    (SYNC, "rebased"): [Edge("always", VALIDATE, sets_synced=True)],
    (SYNC, "conflict"): [Edge("always", REJECTED, reason="conflict")],

    # PUBLISH -------------------------------------------------------------
    (PUBLISH, "published"): [Edge("always", LANDING, sets_published=True)],
    (PUBLISH, "secret_detected"): [Edge("always", REJECTED, reason="secret_detected")],
    # A private run (fsm/workkey.py): a text of the publish names the item
    # or its weakness (fsm/publicguard.py). Nothing was published.
    (PUBLISH, "public_text_refused"): [Edge("always", REJECTED, reason="public_text_refused")],
    # A private run whose public-text check data is gone or unreadable at
    # publish: nothing was published, and the slice's text is not at fault.
    (PUBLISH, "guard_unavailable"): [Edge("always", REJECTED, reason="guard_unavailable")],
    # The slice's branch on GitHub is not what the supervisor pushed (an
    # earlier run used the name, or someone replaced it). The owner delivers
    # the change under another slice number; the run goes on.
    (PUBLISH, "branch_moved"): [Edge("always", REJECTED, reason="branch_moved")],
    (PUBLISH, "step_failed"): [Edge("always", FAILED, reason="publish")],
    (PUBLISH, "lease_lost"): [Edge("always", FAILED, reason="lease_lost")],

    # LANDING -------------------------------------------------------------
    (LANDING, "checks_failed"): [Edge("wake_left", NEEDS_OWNER, reason="checks_failed", consume="wake")],
    (LANDING, "review_findings"): [Edge("wake_left", NEEDS_OWNER, reason="review_findings", consume="wake")],
    (LANDING, "queue_kicked"): [Edge("wake_left", NEEDS_OWNER, reason="queue_kicked", consume="wake")],
    (LANDING, "merged"): [Edge("always", MERGED)],
    (LANDING, "closed"): [Edge("always", CLOSED)],

    # The branch conflicts with develop: no workflow runs on it, so no check
    # will ever report. Only the owner can repair that.
    (LANDING, "conflicting"): [Edge("wake_left", NEEDS_OWNER, reason="conflicting", consume="wake")],

    # NEEDS_OWNER: the PR is still open and can still merge or be closed. And
    # what the owner was woken for can go away without the owner: a check that
    # is run again and passes, a pull request that is put back in the merge
    # queue. Then the slice is in LANDING again, and the owner is not woken.
    (NEEDS_OWNER, "cleared"): [Edge("always", LANDING)],
    # Another thing happens to the pull request while the slice waits for the
    # owner (it was removed from the queue, and now it conflicts): the owner
    # is told that too. It uses a wake, so this is not a loop.
    (NEEDS_OWNER, "checks_failed"): [Edge("wake_left", NEEDS_OWNER, reason="checks_failed", consume="wake")],
    (NEEDS_OWNER, "review_findings"): [Edge("wake_left", NEEDS_OWNER, reason="review_findings", consume="wake")],
    (NEEDS_OWNER, "queue_kicked"): [Edge("wake_left", NEEDS_OWNER, reason="queue_kicked", consume="wake")],
    (NEEDS_OWNER, "conflicting"): [Edge("wake_left", NEEDS_OWNER, reason="conflicting", consume="wake")],
    # The checks failed and the base branch moved since: a run again of the
    # checks reuses the old merge ref, so a failure that the base branch
    # caused and then fixed never goes away by itself. The owner is told to
    # merge the base branch and submit again. The reason stays checks_failed:
    # the failure still stands, and it is not a new signal to wake for.
    (NEEDS_OWNER, "base_moved"): [Edge("wake_left", NEEDS_OWNER, reason="checks_failed", consume="wake")],
    (NEEDS_OWNER, "merged"): [Edge("always", MERGED)],
    (NEEDS_OWNER, "closed"): [Edge("always", CLOSED)],
}

# A slice with a pull request can merge or close while a later round is still
# on its way: the earlier round's commit is the pull request's head. The later
# round is then never published; the reason says so.
for _s in (SNAPSHOT, VALIDATE, WAIT_PARENT, SYNC, PUBLISH, REJECTED, STALE, CARRY):
    TABLE[(_s, "merged")] = [Edge("published", MERGED, reason="earlier_round_merged")]
    TABLE[(_s, "closed")] = [Edge("published", CLOSED, reason="earlier_round_closed")]

# any ─supervisor signal / host error─▶ FAILED(<state>_error), as in a story
# run, for the states where the supervisor is doing work for the slice.
for _s in sorted(ACTIVE):
    TABLE[(_s, "error")] = [Edge("always", FAILED, reason=f"{_s.lower()}_error")]

EVENTS = sorted({e for (_, e) in TABLE})


@dataclass
class Result:
    state: str
    reason: str = ""
    guard: str = ""
    consume: str = ""
    sets_synced: bool = False
    sets_published: bool = False
    sets_parent_merged: bool = False
    #: (slice number, Result) of the transitions this one caused in the slices
    #: that build on it. Filled by SliceBook.take.
    cascade: list = field(default_factory=list)
    #: The state the slice was in before this transition. Filled by SliceBook.take.
    frm: str = ""

    @property
    def wakes_owner(self):
        return self.state in WAKES_OWNER


def transition(state, event, ctx):
    """Return the Result of taking `event` in `state`; raise on any non-edge."""
    if state in TERMINAL:
        raise InvalidTransition(f"slice state {state} is terminal; no transition on {event!r}")
    edges = TABLE.get((state, event))
    if edges is None:
        raise InvalidTransition(f"no edge ({state}, {event!r}) in the slice transition table")
    for edge in edges:
        if GUARDS[edge.guard](ctx):
            return Result(edge.to, edge.reason, edge.guard, edge.consume,
                          edge.sets_synced, edge.sets_published, edge.sets_parent_merged)
    raise InvalidTransition(
        f"({state}, {event!r}): no guard holds (tried {[e.guard for e in edges]})"
    )


def apply(result, ctx, *, builds_on=0, parent_merged=False, parent_round=0, parent_carries=0):
    """Apply a Result to `ctx` (in place).

    `builds_on`, `parent_merged` and `parent_round` are read only for a
    `round` consumption: a new round starts from the new submit request, not
    from the old round. A `free_round` is a new round that leaves
    `round_budget` as it is and records its base in `free_bases`. A `carry`
    keeps the round and the budget, counts one carry, and moves the version of
    the parent that the round stands on (`parent_round`, `parent_carries`).
    """
    if result.consume in ("round", "free_round"):
        if result.consume == "round":
            ctx.round_budget -= 1
        else:
            ctx.free_bases = list(ctx.free_bases) + [ctx.free_base]
        ctx.round += 1
        ctx.validator_retries = DEFAULT_VALIDATOR_RETRIES
        ctx.wakes = DEFAULT_WAKE_BUDGET
        ctx.synced = False
        ctx.builds_on = int(builds_on or 0)
        ctx.parent_merged = bool(parent_merged)
        ctx.parent_round = int(parent_round or 0) if ctx.builds_on else 0
        ctx.parent_carries = int(parent_carries or 0) if ctx.builds_on else 0
        ctx.carries = 0
    elif result.consume == "carry":
        ctx.carries += 1
        ctx.parent_round = int(parent_round or 0)
        ctx.parent_carries = int(parent_carries or 0)
        ctx.synced = False
    elif result.consume == "validator_retry":
        ctx.validator_retries -= 1
    elif result.consume == "wake":
        ctx.wakes -= 1
    if result.sets_synced:
        ctx.synced = True
    if result.sets_published:
        ctx.published = True
        ctx.published_round = ctx.round
        ctx.published_carries = ctx.carries
    if result.state == REJECTED and result.reason == "branch_moved":
        # somebody else pushed to the branch: when its pull request merges,
        # that is not a version this supervisor published
        ctx.published_round = ctx.published_carries = 0
    if result.sets_parent_merged:
        ctx.parent_merged = True
    ctx.free_base = ""
    return ctx


# --- parent rule ------------------------------------------------------------

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class BadRequest(Exception):
    """A submit request the supervisor refuses; the text goes to the owner."""


@dataclass(frozen=True)
class Parent:
    commit: str        # what the slice's diff is measured against
    builds_on: int     # slice number while that slice is unmerged, else 0


def resolve_parent(book, slice_no, base, builds_on, is_on_develop):
    """Decide the parent commit of a new round of `slice_no` (design §3).

    `is_on_develop(sha)` answers whether `sha` is on origin/develop; it is the
    only git question this rule asks and the caller owns the git call.

      no builds_on                  -> the base commit; it must be on develop
      builds_on m, m not merged     -> the snapshot commit of m's current round
                                       (what the owner built, not what SYNC made
                                       of it); the base must be on develop. The
                                       caller brings that commit onto the base
                                       when the base is newer.
      builds_on m, m already merged -> as if builds_on was not given

    Every value of the request comes from the owner container (the base is
    what slice-submit read from git in the workspace). A value of the wrong
    type is a BadRequest like any other wrong value.
    """
    if not _is_slice_number(slice_no):
        raise BadRequest("the slice number must be a number from 1 to 999")
    if not isinstance(base, str) or not _SHA_RE.fullmatch(base):
        raise BadRequest("the base must be a full 40-character commit id")
    if builds_on is None:
        builds_on = 0
    if builds_on != 0 and not _is_slice_number(builds_on):
        raise BadRequest("--builds-on must be a slice number from 1 to 999")
    if builds_on:
        if builds_on == slice_no:
            raise BadRequest(f"slice {slice_no} cannot build on itself")
        parent = book.get(builds_on)
        if parent is None:
            raise BadRequest(f"--builds-on {builds_on}: no such slice has been submitted")
        if parent.state in (CLOSED, FAILED):
            raise BadRequest(f"--builds-on {builds_on}: that slice is {parent.state}")
        if parent.state == STALE:
            # what it stood on is gone; its candidate is not a base for more work
            raise BadRequest(f"--builds-on {builds_on}: that slice is STALE; submit it again first")
        if parent.state == CARRY:
            # its candidate is the tree of a round of its parent that was replaced
            raise BadRequest(f"--builds-on {builds_on}: that slice waits to be carried onto a "
                             f"new round of its parent; submit it again, or wait for the carry")
        if parent.state != MERGED:
            # Walk the chain of unmerged parents: a slice may not, through any
            # number of steps, build on itself.
            seen, cur = set(), parent
            while cur is not None and cur.state != MERGED and cur.number not in seen:
                if cur.number == slice_no:
                    raise BadRequest(f"--builds-on {builds_on}: that slice builds on "
                                     f"slice {slice_no}; that is a loop")
                seen.add(cur.number)
                cur = book.get(cur.ctx.builds_on) if cur.ctx.builds_on else None
            # Only the parent's current round counts. The candidate of an
            # earlier round is a tree the parent has already replaced.
            cand = parent.candidates.get(parent.ctx.round)
            if not cand:
                raise BadRequest(f"--builds-on {builds_on}: that slice has no accepted "
                                 f"snapshot of its current round; submit it again first")
            # The snapshot, not what SYNC made of it: the caller measures the
            # workspace against "slice m on this base", and it builds that
            # from the owner's own tree of slice m.
            if not is_on_develop(base):
                raise BadRequest(f"the base {base[:12]} is not a commit on origin/develop")
            return Parent(cand["snap_commit"], builds_on)
    if not is_on_develop(base):
        raise BadRequest(f"the base {base[:12]} is not a commit on origin/develop")
    return Parent(base, 0)


def _is_slice_number(n):
    return isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= MAX_SLICE


# --- records ----------------------------------------------------------------

class Slice:
    def __init__(self, number, round_budget=DEFAULT_ROUND_BUDGET):
        self.number = number
        self.state = NEW
        self.reason = ""
        self.ctx = SliceCtx(slice=number, round_budget=round_budget)
        self.candidate = ""     # commit of the latest candidate record
        #: round -> {"commit", "tree", "parent", "snap_commit", "snap_tree",
        #: "snap_parent"}. The first three are what is validated and
        #: published; SYNC replaces them. The `snap_` values are the snapshot
        #: of the owner's workspace on the owner's parent and never change in
        #: a round. A slice that builds on this one is measured against
        #: `snap_commit`, or a merge of it onto a later develop commit
        #: (epic.parent_for_workspace); the "no change" rule reads both.
        #: "own_commit", "own_tree", "own_parent": the owner's own snapshot
        #: (the workspace tree on the parent version it stands on), which a
        #: carry and SYNC never change. They equal the snap_ values until
        #: the slice is carried, or a submit of it had to be merged onto a
        #: newer version of its parent (see `set_candidate`).
        #: `snap_patch_id` is the `git patch-id --verbatim` of the snapshot's
        #: diff (snap_parent -> snap_tree), as "verbatim:<id>"; "" when it
        #: was not computed.
        #: "own_ver": [round, carries] of the version of the parent that the
        #: owner's own snapshot stands on ([0, 0] without a parent).
        self.candidates = {}
        #: Every version this slice ever had a candidate in, in order, as
        #: (round, carries): a snapshot is (round, 0), a carry (round, k). A
        #: round that was rejected after its snapshot, or never carried onto,
        #: is in it too: the owner's workspace may hold any of them. SYNC
        #: makes no version (the tree is the same change on a newer base).
        self.versions = []
        self.pr = 0
        self.branch = ""

    def versions_after(self, version):
        """How many versions this slice got after `version` (a pair), or a
        large number when `version` is not one of them."""
        v = tuple(version)
        return len(self.versions) - 1 - self.versions.index(v) if v in self.versions else 10 ** 6

    def status(self):
        """The content of /fsm/context/slices/<n>/status.json (design §5)."""
        cand = self.candidates.get(self.ctx.round, {})
        return {
            "slice": self.number, "state": self.state, "reason": self.reason,
            "round": self.ctx.round, "rounds_left": self.ctx.round_budget,
            "builds_on": self.ctx.builds_on, "synced": self.ctx.synced,
            "wakes_left": self.ctx.wakes, "carries": self.ctx.carries,
            "commit": cand.get("commit", ""), "tree": cand.get("tree", ""),
            "parent": cand.get("parent", ""), "branch": self.branch, "pr": self.pr,
        }


class SliceBook:
    """Every slice of one epic run, rebuilt from and appended to state.jsonl.

    `run` is a state.RunDir (anything with `records()` and `append()`).
    """

    def __init__(self, run, round_budget=DEFAULT_ROUND_BUDGET):
        self.run = run
        self.round_budget = round_budget
        self.limited = []        # slices that reconcile() gave up on (see there)
        self.slices = {}
        for rec in run.records():
            self._replay(rec)

    def _replay(self, rec):
        kind = rec.get("type")
        if kind not in ("slice_transition", "slice_candidate", "slice_pr"):
            return
        s = self._slice(rec["slice"])
        if kind == "slice_transition":
            s.state, s.reason = rec["to"], rec.get("reason", "")
            s.ctx = SliceCtx.from_dict(rec.get("ctx"))
        elif kind == "slice_candidate":
            cand = {k: rec[k] for k in ("commit", "tree", "parent")}
            # A record from before the snap_ values: the first one of a round
            # is the snapshot, a later one is what SYNC made of it.
            old = s.candidates.get(rec["round"])
            for k in ("commit", "tree", "parent"):
                cand[f"snap_{k}"] = rec.get(f"snap_{k}") or (old[f"snap_{k}"] if old else rec[k])
            cand["snap_patch_id"] = rec.get("snap_patch_id") or (
                old.get("snap_patch_id", "") if old else "")
            # a record from before the own_ values: the snapshot is the owner's
            for k in ("commit", "tree", "parent"):
                cand[f"own_{k}"] = rec.get(f"own_{k}") or cand[f"snap_{k}"]
            cand["own_ver"] = list(rec.get("own_ver") or (old["own_ver"] if old else [0, 0]))
            cand["own_on"] = int(rec.get("own_on", old["own_on"] if old else 0))
            s.candidates[rec["round"]] = cand
            s.candidate = rec["commit"]
            if not old or rec.get("carry"):
                s.versions.append((rec["round"], int(rec.get("carry") or 0)))
        else:
            s.pr, s.branch = rec.get("pr", 0), rec.get("branch", "")

    def _slice(self, number):
        if not _is_slice_number(number):
            raise ValueError(f"invalid slice number {number!r}")
        if number not in self.slices:
            self.slices[number] = Slice(number, self.round_budget)
        return self.slices[number]

    def get(self, number):
        return self.slices.get(number)

    def _parent_facts(self, number, builds_on):
        """(builds_on, parent round, parent carries) of a new round, from the
        book itself.

        The caller names the parent; the book knows whether it exists, whether
        it merged and which round it is in. A parent the book cannot stand a
        round on is a caller error: `resolve_parent` refuses it first.
        """
        if not builds_on:
            return 0, 0, 0
        if not _is_slice_number(builds_on) or builds_on == number:
            raise ValueError(f"slice {number}: invalid builds_on {builds_on!r}")
        parent = self.get(builds_on)
        if parent is None or parent.state == NEW:
            raise ValueError(f"slice {number}: builds_on {builds_on} was never submitted")
        if parent.state in (CLOSED, FAILED, STALE, CARRY):
            raise ValueError(f"slice {number}: builds_on {builds_on} is {parent.state}")
        if parent.state == MERGED:
            return 0, 0, 0
        seen, cur = set(), parent
        while cur is not None and cur.state != MERGED and cur.number not in seen:
            if cur.number == number:
                raise ValueError(f"slice {number}: builds_on {builds_on} is a loop")
            seen.add(cur.number)
            cur = self.get(cur.ctx.builds_on) if cur.ctx.builds_on else None
        return builds_on, parent.ctx.round, parent.ctx.carries

    def latest_candidate(self, number):
        """The candidate of the latest round of slice `number` that recorded
        a snapshot, or None."""
        s = self.get(number)
        if s is None or not s.candidates:
            return None
        return s.candidates[max(s.candidates)]

    def take(self, number, event, info=None, *, builds_on=0, free_base="", carried_onto=None,
             _from_book=False):
        """Take `event` on slice `number`, record it, return the Result.

        `builds_on` and `free_base` describe the new round and are read only
        for a `submitted` event. `free_base` is the base commit of a free
        resubmit that the supervisor verified (epic.py `free_resubmit`); the
        book allows one per base commit. `carried_onto` is the version
        (round, carries) of the parent that a `carried` event puts the slice
        on. Parent events come from the book only.
        """
        if event in PARENT_EVENTS and not _from_book:
            raise InvalidTransition(f"{event!r} is sent by the book, not by a caller")
        info = dict(info or {})
        s = self._slice(number)
        frm = s.state
        parent_round = parent_carries = 0
        if event == "submitted":
            builds_on, parent_round, parent_carries = self._parent_facts(number, builds_on)
        elif event == "carried":
            if not carried_onto:
                raise ValueError(f"slice {number}: a carried event names the parent version")
            parent_round, parent_carries = carried_onto
        s.ctx.free_base = str(free_base or "") if event == "submitted" else ""
        try:
            res = transition(frm, event, s.ctx)      # raises before anything changes
        except InvalidTransition:
            s.ctx.free_base = ""
            raise
        res.frm = frm
        apply(res, s.ctx, builds_on=builds_on, parent_round=parent_round,
              parent_carries=parent_carries)
        s.state = res.state
        s.reason = info.pop("reason", "") or res.reason
        res.reason = s.reason
        self.run.append("slice_transition", slice=number, round=s.ctx.round, frm=frm,
                        event=event, to=res.state, reason=s.reason, guard=res.guard,
                        wake=res.wakes_owner, info=info, ctx=s.ctx.to_dict())
        # What happens to this slice decides the slices that build on it.
        if res.state == MERGED:
            # A dependent stands on this slice's current round. When it is an
            # earlier round that merged, that round is not on develop and
            # never will be: the dependent is stale, not ready to sync.
            earlier = res.reason == "earlier_round_merged"
            res.cascade = self._parent_event(
                number, "parent_new_round" if earlier else "parent_merged",
                merged=self._merged_version(s, earlier))
        elif res.state in (CLOSED, FAILED):
            res.cascade = self._parent_event(number, "parent_closed")
        elif res.state == REJECTED:
            res.cascade = self._parent_event(number, "parent_rejected")
        elif res.consume in ("round", "free_round") or res.state == STALE \
                or (res.state == CARRY and frm != CARRY):
            # STALE too: what stood on this slice stood on a round that is gone.
            # So does a slice that starts to wait for its carry: its candidate
            # is about to change, and a slice that stands on it must stop at
            # once. (The carry itself needs no event: the slices on it are
            # waiting in CARRY already, and a slice that never heard of it is
            # told by reconcile(), which compares the parent's carries.)
            res.cascade = self._parent_event(number, "parent_new_round")
        return res

    def set_candidate(self, number, commit, tree, parent, synced=False, patch_id="", carry=0,
                      own=None, own_ver=None, own_on=None):
        """Record the candidate of the slice's current round.

        A call without `synced` records the snapshot, and `patch_id` is the
        patch-id of its diff. A call with `synced=True` records what SYNC
        made of it and keeps the snapshot values of the round. `carry` is
        the number of the carry that made this candidate (0: a snapshot of the
        owner's workspace); a carried candidate replaces the snapshot values of
        the round, because what a slice that builds on this one is measured
        against is the commit the supervisor carried.

        `own` is (commit, tree, parent) of the owner's own snapshot: the
        workspace tree as the owner has it, on the parent version the owner's
        workspace stands on. It is what a later submit that stands on this
        slice is measured against (epic.py `submit_one`): a carry and SYNC
        change the snapshot values, never these. Without `own` they are the
        snapshot values. `own_ver` is the [round, carries] of that parent
        version; a carry or SYNC keeps it. `own_on` is the number of the slice
        that parent version belongs to (0: none); it stays after that slice
        merged. A snapshot and a carry make a new version of this slice
        (`versions`)."""
        s = self._slice(number)
        cand = {"commit": commit, "tree": tree, "parent": parent}
        keep = bool(synced or carry)
        old = s.candidates.get(s.ctx.round) if keep else None
        if synced and not old:
            raise ValueError(f"slice {number} round {s.ctx.round}: no snapshot to sync")
        for k in ("commit", "tree", "parent"):
            cand[f"snap_{k}"] = old[f"snap_{k}"] if (old and synced) else cand[k]
        cand["snap_patch_id"] = old.get("snap_patch_id", "") if (old and synced) else (patch_id or "")
        if old and keep:
            own = (old["own_commit"], old["own_tree"], old["own_parent"])
            own_ver = old["own_ver"]
            own_on = old["own_on"]
        own = own or (cand["snap_commit"], cand["snap_tree"], cand["snap_parent"])
        cand["own_commit"], cand["own_tree"], cand["own_parent"] = own
        cand["own_ver"] = list(own_ver or [0, 0])
        cand["own_on"] = int(own_on or 0)
        s.candidates[s.ctx.round] = cand
        s.candidate = commit
        if not synced:
            s.versions.append((s.ctx.round, int(carry or 0)))
        extra = {"carry": int(carry)} if carry else {}
        self.run.append("slice_candidate", slice=number, round=s.ctx.round, **cand, **extra)

    def set_pr(self, number, pr, branch):
        s = self._slice(number)
        s.pr, s.branch = pr, branch
        self.run.append("slice_pr", slice=number, round=s.ctx.round, pr=pr, branch=branch)

    def dependents(self, number):
        """Slices whose current round stands on the unmerged slice `number`."""
        return [s for s in self.slices.values()
                if s.ctx.builds_on == number and not s.ctx.parent_merged
                and not s.ctx.synced and s.state in ON_PARENT]

    @staticmethod
    def _merged_version(parent, earlier):
        """(round, carries) of the version of slice `parent` that merged: the
        round its pull request holds when an earlier round merged, else the
        current one."""
        c = parent.ctx
        return (c.published_round, c.published_carries) if earlier else (c.round, c.carries)

    def _parent_event(self, number, event, merged=None):
        """Tell every dependent of slice `number` that its parent changed.

        `event` is parent_merged, parent_new_round, parent_closed or
        parent_rejected. Returns
        the (slice number, Result) pairs of the dependents that changed
        state. A dependent still in SNAPSHOT or VALIDATE when the parent
        merges stays there: it only learns that the parent merged, and goes
        to SYNC when it passes.
        """
        out = []
        for s in sorted(self.dependents(number), key=lambda x: x.number):
            if s not in self.dependents(number):
                continue            # an event sent a moment ago already moved it
            if s.state == CARRY and merged is None and event in ("parent_new_round",
                                                                 "parent_rejected"):
                continue            # it waits for the parent's current candidate anyway
            send = event
            if s.state == CARRY and merged is not None:
                # a slice that waits to be carried hears of a merge only when
                # it stands on exactly the version that merged; else it has
                # nothing to do with it, and the carry step makes it STALE
                if (s.ctx.parent_round, s.ctx.parent_carries) != merged:
                    continue
                send = "parent_merged"
            frm = s.state
            res = self.take(s.number, send, _from_book=True)
            if res.state != frm:
                out.append((s.number, res))
        return out

    def _pending_event(self, s):
        """The parent event that slice `s` still has to hear, or None: what it
        stands on, compared with what its parent is now."""
        c = s.ctx
        if s.state not in ON_PARENT or not c.builds_on or c.parent_merged or c.synced:
            return None
        parent = self.get(c.builds_on)
        if parent is None:
            return None
        if s.state == CARRY and parent.state not in (MERGED, CLOSED, FAILED):
            return None             # it waits; the supervisor's carry step decides
        if parent.state == MERGED:
            earlier = parent.reason == "earlier_round_merged"
            if s.state == CARRY:
                # only when it stands on exactly the version that merged
                same = (c.parent_round, c.parent_carries) == self._merged_version(parent, earlier)
                return "parent_merged" if same else None
            return "parent_new_round" if earlier else "parent_merged"
        if parent.state in (CLOSED, FAILED):
            return "parent_closed"
        if (parent.state in (STALE, CARRY) or parent.ctx.round != c.parent_round
                or parent.ctx.carries != c.parent_carries):
            return None if s.state == CARRY else "parent_new_round"
        return None

    def reconcile(self):
        """Send the parent events that a crash cut off. Returns the
        (slice number, Result) pairs of the slices that changed state.

        `take()` records a slice's transition first and its dependents'
        events after it. A process that died in between left dependents that
        wait for an event nobody will send again. For every such slice this
        compares what it stands on with what its parent is now.

        Every pass moves a slice one step along a chain of parents, and a
        state never comes back (the table is acyclic, tested). When the passes
        are not enough, a record or the table is wrong: the loop stops, a
        `note` record says so (`reconcile_limit`, `self.limited` holds the
        slices), and each slice that still has an event to hear goes to STALE
        with the reason `reconcile_limit`. It is returned like any other
        change, so the owner is woken and told.
        """
        out = []
        changed = True
        passes = len(self.slices) * (len(STATES) + 1) + 2
        while changed and passes > 0:
            passes -= 1
            changed = False
            for s in sorted(self.slices.values(), key=lambda x: x.number):
                event = self._pending_event(s)
                if event is None:
                    continue
                frm = s.state
                res = self.take(s.number, event, _from_book=True)
                changed = True
                if res.state != frm:
                    out.append((s.number, res))
        self.limited = []
        stuck = [s.number for s in sorted(self.slices.values(), key=lambda x: x.number)
                 if self._pending_event(s)]        # [] unless the passes ran out
        if stuck:
            self.limited = stuck
            self.run.append("note", warning="reconcile_limit: the parent events of the slices "
                            f"{stuck} did not settle; they are STALE now", slices=stuck)
            for n in stuck:
                s = self.get(n)
                if s.state not in ON_PARENT:
                    continue            # an event sent a moment ago moved it
                frm = s.state
                res = self.take(n, "parent_closed", info={"reason": "reconcile_limit"},
                                _from_book=True)
                if res.state != frm:
                    out.append((n, res))
        return out

    def unfinished(self):
        return [s for s in self.slices.values() if s.state not in TERMINAL]
