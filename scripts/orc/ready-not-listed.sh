#!/bin/bash
# ready-not-listed.sh: Ready items that are neither in $D/start-list.txt nor in $D/ready-known.txt
# ("<issue or item id> <why it waits>", the ones that orc knows and leaves for later).
source "$(dirname "${BASH_SOURCE[0]}")/orc-lib.sh"
"$S/project-queue.sh" list-by-status Ready 2>/dev/null \
  | jq -r '.[]|"\(.issue_num // .number // "draft") \(.item_id) \(.title[0:110])"' | while read -r n id t; do
  grep -qE "^(resume:epic-)?$n([^0-9]|$)" "$D/start-list.txt" 2>/dev/null && continue
  grep -qE "^($n|$id)( |$)" "$D/ready-known.txt" 2>/dev/null && continue
  echo "NEW READY $n $id $t"
done
