#!/usr/bin/env bash
# shard-compare.sh <expected-list> <ran-file>...
#
# The proof that the shards of run-tooling-tests.sh together ran the whole list. It reads
# what RAN, not the plan: <expected-list> is the output of `run-tooling-tests.sh
# --list-units` (a full run, no shard) and each <ran-file> is the TOOLING_RAN_FILE of one
# shard (one finished unit per line).
#
# Exit 0 only when: every ran file exists and is not empty, no unit is in two shards or
# twice in one, no listed unit is missing, and no unit ran that is not listed.
# Anything else prints the reason and exits 1.
set -euo pipefail

if [[ $# -lt 2 ]]; then
    echo "usage: $0 <expected-list> <ran-file>..." >&2
    exit 2
fi

expected="$1"
shift
if [[ ! -s "$expected" ]]; then
    echo "SHARD_COMPARE_FAIL: the expected list '$expected' is missing or empty" >&2
    exit 1
fi

fail=0
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
: > "$tmp/all"
n=0
for f in "$@"; do
    n=$((n + 1))
    if [[ ! -s "$f" ]]; then
        echo "SHARD_COMPARE_FAIL: ran file '$f' is missing or empty (the shard ran nothing or did not report)" >&2
        fail=1
        continue
    fi
    echo "shard file $f: $(grep -c . "$f") units"
    cat "$f" >> "$tmp/all"
done

LC_ALL=C sort "$tmp/all" > "$tmp/ran_sorted"
LC_ALL=C sort -u "$tmp/all" > "$tmp/ran_uniq"
LC_ALL=C sort -u "$expected" > "$tmp/exp_uniq"

dups=$(LC_ALL=C uniq -d < "$tmp/ran_sorted")
if [[ -n "$dups" ]]; then
    echo "SHARD_COMPARE_FAIL: ran more than once:" >&2
    sed 's/^/  /' <<< "$dups" >&2
    fail=1
fi
missing=$(LC_ALL=C comm -23 "$tmp/exp_uniq" "$tmp/ran_uniq")
if [[ -n "$missing" ]]; then
    echo "SHARD_COMPARE_FAIL: listed but ran in no shard ($(grep -c . <<< "$missing")):" >&2
    sed 's/^/  /' <<< "$missing" | head -50 >&2
    fail=1
fi
extra=$(LC_ALL=C comm -13 "$tmp/exp_uniq" "$tmp/ran_uniq")
if [[ -n "$extra" ]]; then
    echo "SHARD_COMPARE_FAIL: ran but not in the list:" >&2
    sed 's/^/  /' <<< "$extra" | head -50 >&2
    fail=1
fi

echo "expected units: $(grep -c . "$tmp/exp_uniq"); ran: $(grep -c . "$tmp/ran_sorted") in $n shard files"
if [[ $fail -ne 0 ]]; then
    exit 1
fi
echo "SHARD_COMPARE_OK"
