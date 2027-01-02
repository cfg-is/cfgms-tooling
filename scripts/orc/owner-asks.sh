#!/bin/bash
# owner-asks.sh: requests from owners to orc that no watcher event shows. Prints each new file or line
# once ($D/.owner-asks-seen). Reads the notes folder: CFGMS_MEMORY_DIR, else <checkout>/../cfgms-memory.
source "$(dirname "${BASH_SOURCE[0]}")/orc-lib.sh"
seen="$D/.owner-asks-seen"; touch "$seen"
cd "${CFGMS_MEMORY_DIR:-$PWD/../cfgms-memory}/areas" || exit 2
{ find . \( -name 'owner-to-orc*' -o -name 'owner-request*' \) -newermt "${CFGMS_ORC_ASKS_SINCE:-14 days ago}" -printf 'FILE %p\n'
  find . -name state.md -mmin -2880 -exec grep -HnE '(owner to orc|WAITING for orc|\*\*orc: please)' {} + \
    | cut -c1-300 | sed 's/:[0-9]*:/ | /'
} | grep -viE 'thank you|thanks' | while IFS= read -r l; do
  grep -qxF -- "$l" "$seen" || { echo "$l"; echo "$l" >> "$seen"; }
done
