#!/usr/bin/env bash
# Tests: shard-compare.sh is green only when the shards' ran files are exactly the
# expected list. Mutations: a unit dropped from one shard, a unit run twice (in one shard
# and in two shards), a shard that prints nothing or has no file, a unit that is not in
# the list.
set -uo pipefail

# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=lib-test-runtime.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cmp="$here/shard-compare.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fails=0
checks=0

expect_rc() {
    local want="$1" name="$2"
    shift 2
    local rc=0
    "$cmp" "$@" > "$tmp/out" 2>&1 || rc=$?
    checks=$((checks + 1))
    if [[ "$rc" -ne "$want" ]]; then
        echo "FAIL: $name: exit $rc, wanted $want"
        sed 's/^/    /' "$tmp/out"
        fails=$((fails + 1))
    fi
}

printf 'fn:a\nfn:b\nsuite:c.test.sh\nsuite:d.py\ndev:e_test.sh\n' > "$tmp/exp"
printf 'fn:a\nsuite:c.test.sh\n' > "$tmp/s1"
printf 'fn:b\nsuite:d.py\n' > "$tmp/s2"
printf 'dev:e_test.sh\n' > "$tmp/s3"

expect_rc 0 "all three shards together are the list" "$tmp/exp" "$tmp/s1" "$tmp/s2" "$tmp/s3"

printf 'fn:a\n' > "$tmp/s1x"
expect_rc 1 "one suite dropped in one shard" "$tmp/exp" "$tmp/s1x" "$tmp/s2" "$tmp/s3"

printf 'fn:a\nsuite:c.test.sh\nsuite:d.py\n' > "$tmp/s1d"
expect_rc 1 "one suite run in two shards" "$tmp/exp" "$tmp/s1d" "$tmp/s2" "$tmp/s3"

printf 'fn:a\nsuite:c.test.sh\nsuite:c.test.sh\n' > "$tmp/s1t"
expect_rc 1 "one suite run twice in one shard" "$tmp/exp" "$tmp/s1t" "$tmp/s2" "$tmp/s3"

: > "$tmp/empty"
expect_rc 1 "a shard that prints nothing" "$tmp/exp" "$tmp/s1" "$tmp/s2" "$tmp/empty"
expect_rc 1 "a shard with no file" "$tmp/exp" "$tmp/s1" "$tmp/s2" "$tmp/no-such-file"

printf 'fn:a\nsuite:c.test.sh\nsuite:zz.test.sh\n' > "$tmp/s1e"
expect_rc 1 "a unit that is not in the list" "$tmp/exp" "$tmp/s1e" "$tmp/s2" "$tmp/s3"

expect_rc 1 "an empty expected list" "$tmp/empty" "$tmp/s1" "$tmp/s2" "$tmp/s3"
expect_rc 2 "too few arguments" "$tmp/exp"

if [[ $fails -ne 0 ]]; then
    echo "shard_compare.test.sh: $fails of $checks checks failed"
    exit 1
fi
echo "shard_compare.test.sh: $checks checks passed"
