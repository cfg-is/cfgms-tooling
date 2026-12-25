#!/usr/bin/env bash
# Shared by agent-dispatch.sh (which po-act.sh sources) and rebase-pr.sh. The
# name tests for the branches of a private run. The Python callers use
# keyed_branch.py, which holds the same two tests (test-private-review.py checks
# that the two agree).
#
# _keyed_slice_branch <branch> — 0 for a branch in the feature/slice- space
#   (any case, anywhere in the name): the slice branches of a private run
#   (`feature/slice-<T>-<n>`, fsm/workkey.py slice_branch) and any other name
#   there. A public epic's slices are `feature/epic-<N>-slice-<n>`. A private
#   item's branch never goes through a plain branch, fix, conflict, clone or
#   interactive run.
#
# The exact form (feature/slice-<T>-<n>, <T> eight characters of a-z2-7, <n> a
# number from 1) is read only where its parts are needed: agent-dispatch.sh
# resolve_pr_story_or_item (KEYED:<T>:<n>), and keyed_branch.py for the Python
# callers. test-private-review.py checks that the two agree. A name in the
# space that is not exact (a near miss) is refused everywhere, not treated as a
# plain branch.
_keyed_slice_branch() {
  [[ "${1,,}" == *feature/slice-* ]]
}
