#!/usr/bin/env bash
# Shared by agent-dispatch.sh (which po-act.sh sources). One name test for the
# branches of a private run.
#
# _keyed_slice_branch <branch> — 0 for a branch in the feature/slice- space
#   (any case, anywhere in the name): the slice branches of a private run
#   (`feature/slice-<T>-<n>`, fsm/workkey.py slice_branch) and any other name
#   there. A public epic's slices are `feature/epic-<N>-slice-<n>`. A private
#   item's branch never goes through a plain branch, fix, conflict, clone or
#   interactive run. The exact form (the eight-character token and the slice
#   number) is read only by the keyed review (agent-dispatch.sh
#   resolve_pr_story_or_item, private_review.py); a name in this space that is
#   not that form is refused everywhere, not treated as a plain branch.
_keyed_slice_branch() {
  [[ "${1,,}" == *feature/slice-* ]]
}
