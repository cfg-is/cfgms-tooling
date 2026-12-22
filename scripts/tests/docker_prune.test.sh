#!/usr/bin/env bash
# Hermetic tests for the automatic podman space reclaim run from cleanup-stale
# (Issue #4861). A `podman` shim on PATH records every invocation and returns
# canned output — the repo's shell-test convention (see cleanup_reap), not a
# mock of a CFGMS component.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DISPATCH="${SCRIPT_DIR}/../agent-dispatch.sh"

fail=0; ran=0
check_contains() {
  local d="$1" hay="$2" needle="$3"; ran=$((ran + 1))
  if [[ "$hay" == *"$needle"* ]]; then printf '  ok    %s\n' "$d"
  else printf '  FAIL  %s\n        want substr: %q\n        actual:      %q\n' "$d" "$needle" "$hay"; fail=$((fail + 1)); fi
}
check_eq_d() {
  local d="$1" got="$2" want="$3"; ran=$((ran + 1))
  if [[ "$got" == "$want" ]]; then printf '  ok    %s\n' "$d"
  else printf '  FAIL  %s\n        want: %q\n        got:  %q\n' "$d" "$want" "$got"; fail=$((fail + 1)); fi
}
check_not_contains() {
  local d="$1" hay="$2" needle="$3"; ran=$((ran + 1))
  if [[ "$hay" != *"$needle"* ]]; then printf '  ok    %s\n' "$d"
  else printf '  FAIL  %s — should NOT contain %q\n        actual: %q\n' "$d" "$needle" "$hay"; fail=$((fail + 1)); fi
}

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/pbin"
cat > "$TMP/pbin/podman" <<'SHIM'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$PODMAN_LOG"
case "$1 $2" in
  "image exists")
    [[ -n "${PODMAN_EXISTS_RC:-}" ]] && { echo "Error: store"; exit "$PODMAN_EXISTS_RC"; }
    [[ " ${PODMAN_MISSING:-} " == *" $3 "* ]] && exit 1; exit 0 ;;
  "image inspect") [[ " ${PODMAN_MISSING:-} " == *" $3 "* ]] && exit 1; exit 0 ;;
  "images cfg-agent")
    [[ -n "${PODMAN_IMAGES_FAIL:-}" ]] && { echo "Error: list" >&2; exit 125; }
    printf '%s\n' ${PODMAN_TAGS:-latest backup-20261212103134 backup-20261219162845} ;;
  "info --format") echo "$TMP_ROOT" ;;
  "create --name") [[ -n "${PODMAN_GUARD_FAIL:-}" ]] && exit 125; exit 0 ;;
  "image prune")
    [[ -n "${PODMAN_PRUNE_FAIL:-}" ]] && { echo "Error: boom"; exit 125; }
    echo "WARN[0000] a warning line"
    n=2; [[ " $* " == *" -a "* ]] && n=3
    for i in $(seq "$n"); do printf '%064d\n' "$i"; done ;;
  "run --init"|"run --rm")
    [[ -n "${GOCACHE_FAIL:-}" ]] && exit 1
    echo "${GOCACHE_OUT:-300 100}" ;;
esac
exit 0
SHIM
chmod +x "$TMP/pbin/podman"
# A PATH with no podman at all (the runtime guard has one too).
mkdir -p "$TMP/sys"
for t in bash env python3 flock mkdir dirname rm cat head grep sed tail cut seq sort; do
  p="$(command -v "$t" 2>/dev/null)" && ln -s "$p" "$TMP/sys/$t"
done

# Source only the prune functions so no subcommand dispatch runs.
FUNCS="$(sed -n '/^_docker_prune_age()/,/^# gate_image_staleness_for_launch/p' "$DISPATCH" | sed '$d')"
# ...and the backup-tag helpers the prune shares with the rebuild.
FUNCS="$(sed -n '/^# _image_backup_tags/,/^# _image_rebuild__body/p' "$DISPATCH" | sed '$d')"$'\n'"$FUNCS"
# The prune functions call podman through the runtime library (the `docker`
# function, container_runtime_root).
FUNCS="source '$(dirname "$DISPATCH")/lib/container-runtime.sh'"$'\n'"$FUNCS"

run_prune() {
  # run_prune <disk-frac> [extra env...] — prints stdout; log in $TMP/podman.log
  local frac="$1"; shift
  : > "$TMP/podman.log"
  env PATH="$TMP/pbin:$PATH" PODMAN_LOG="$TMP/podman.log" TMP_ROOT="$TMP" \
    CFGMS_TEST_PODMAN_PRUNE_DISK_FRAC="$frac" IMAGE_REBUILD_LOCK="$TMP/rebuild.lock" "$@" \
    bash -c "set -euo pipefail; _image_rebuild_write_holder() { :; }; ${FUNCS}"$'\n_docker_prune_reclaim'
}

echo ""
echo "docker_prune.test.sh — automatic podman reclaim"
echo "-----------------------------------------------"

echo ""
echo "== threshold trigger =="
out="$(run_prune 0.50)"; log="$(cat "$TMP/podman.log")"
check_not_contains "below threshold: no PODMAN_PRUNED line" "$out" "PODMAN_PRUNED"
check_not_contains "below threshold: no prune invoked" "$log" "prune"
out="$(run_prune 0.85)"; log="$(cat "$TMP/podman.log")"
check_contains "above threshold: counts removed IDs" "$out" "PODMAN_PRUNED:images=3:cache=2"
check_contains "unused images older than the age" "$log" "image prune -a -f --filter until=168h"
check_contains "dangling images pruned at any age" $'\n'"$log"$'\n' $'\nimage prune -f\n'
check_not_contains "no age filter on dangling" "$log" "image prune -f --filter"
out="$(run_prune 0.85 CFGMS_AGENT_DOCKER_PRUNE_AT=0.90)"
check_not_contains "env raises the threshold" "$out" "PODMAN_PRUNED"
run_prune 0.85 CFGMS_AGENT_DOCKER_PRUNE_IMAGE_AGE=24h >/dev/null; log="$(cat "$TMP/podman.log")"
check_contains "image age env honoured" "$log" "image prune -a -f --filter until=24h"
run_prune 0.85 'CFGMS_AGENT_DOCKER_PRUNE_IMAGE_AGE=1;rm -rf /' >/dev/null; log="$(cat "$TMP/podman.log")"
check_contains "malformed age falls back to default" "$log" "image prune -a -f --filter until=168h"
out="$(run_prune 0.85 PATH="$TMP/sys")"
check_not_contains "podman absent: skipped quietly" "$out" "PODMAN"

echo ""
echo "== never-remove list =="
run_prune 0.95 >/dev/null; log="$(cat "$TMP/podman.log")"
check_not_contains "never passes --volumes" "$log" "--volumes"
check_not_contains "never --external (build containers keep theirs)" "$log" "--external"
check_not_contains "never runs system prune" "$log" "system prune"
check_not_contains "never prunes volumes" "$log" "volume"
check_not_contains "never force-removes images" "$(grep '^rmi' "$TMP/podman.log" || true)" "-f"
for ref in cfg-agent:latest cfgms-test-runner:latest; do
  check_contains "$ref pinned by a guard" "$log" "--entrypoint /bin/true $ref"
done
first_create="$(grep -n '^create --name' "$TMP/podman.log" | tail -1 | cut -d: -f1)"
first_prune="$(grep -n '^image prune' "$TMP/podman.log" | head -1 | cut -d: -f1)"
last_prune="$(grep -n '^image prune' "$TMP/podman.log" | tail -1 | cut -d: -f1)"
last_rm="$(grep -n '^rm -f cfg-podman-prune-guard' "$TMP/podman.log" | tail -1 | cut -d: -f1)"
ran=$((ran + 1))
if [[ -n "$first_create" && -n "$last_rm" && "$first_create" -lt "$first_prune" && "$last_prune" -lt "$last_rm" ]]; then
  printf '  ok    guards created before prune and removed after\n'
else printf '  FAIL  guard ordering create=%s prune=%s..%s rm=%s\n' "$first_create" "$first_prune" "$last_prune" "$last_rm"; fail=$((fail + 1)); fi
run_prune 0.85 PODMAN_MISSING=cfgms-test-runner:latest >/dev/null; log="$(cat "$TMP/podman.log")"
check_not_contains "absent tag gets no guard" "$log" "/bin/true cfgms-test-runner:latest"
check_contains "absent tag still prunes" "$log" "image prune -a"

echo ""
echo "== no prune during a build =="
if command -v flock >/dev/null 2>&1; then
  : > "$TMP/rebuild.lock"
  (
    exec 200>"$TMP/rebuild.lock"; flock 200
    out="$(run_prune 0.95)"; log="$(cat "$TMP/podman.log")"
    check_contains "held rebuild lock skips" "$out" "PODMAN_PRUNED:skipped=build_in_progress"
    check_not_contains "held rebuild lock: no prune invoked" "$log" "prune"
    check_not_contains "held rebuild lock: no go cache trim" "$out" "GO_CACHE_TRIMMED"
    check_not_contains "held rebuild lock: no backup trim" "$log" "rmi"
    echo "$fail $ran" > "$TMP/counts"
  )
  read -r fail ran < "$TMP/counts"
else
  : > "$TMP/rebuild.lock.held"
  out="$(run_prune 0.95)"; log="$(cat "$TMP/podman.log")"
  check_contains "held rebuild lock skips" "$out" "PODMAN_PRUNED:skipped=build_in_progress"
  check_not_contains "held rebuild lock: no prune invoked" "$log" "prune"
  rm -f "$TMP/rebuild.lock.held"
fi
out="$(run_prune 0.95)"
check_contains "lock released: prune proceeds" "$out" "PODMAN_PRUNED:images="

echo ""
echo "== go build cache trim =="
out="$(run_prune 0.50)"; log="$(cat "$TMP/podman.log")"
check_contains "below threshold: size limit only (age 0, 60 GB)" "$log" " sh 0 64424509440 /cache"
check_contains "below threshold: freed bytes reported" "$out" "GO_CACHE_TRIMMED:before=300:after=100"
out="$(run_prune 0.50 GOCACHE_OUT="100 100")"
check_not_contains "below threshold, nothing freed: quiet" "$out" "GO_CACHE_TRIMMED"
out="$(run_prune 0.85)"; log="$(cat "$TMP/podman.log")"
check_contains "above threshold: trim reports bytes" "$out" "GO_CACHE_TRIMMED:before=300:after=100"
check_contains "trim mounts the volume" "$log" "-v cfgms-go-build-cache:/cache cfg-agent:latest -c"
check_contains "default age passed as 1440 minutes" "$log" " sh 1440"
check_not_contains "trim never runs go clean" "$log" "go clean"
run_prune 0.85 CFGMS_AGENT_GO_CACHE_MAX_AGE=2h >/dev/null; log="$(cat "$TMP/podman.log")"
check_contains "age knob honoured (2h = 120m)" "$log" " sh 120"
run_prune 0.85 CFGMS_AGENT_GO_CACHE_MAX_AGE=30m >/dev/null; log="$(cat "$TMP/podman.log")"
check_contains "age knob honoured in minutes" "$log" " sh 30"
for bad in "" "abc" "0h" "-5h" "1;rm -rf /"; do
  run_prune 0.85 "CFGMS_AGENT_GO_CACHE_MAX_AGE=$bad" >/dev/null; log="$(cat "$TMP/podman.log")"
  check_contains "bad age '$bad' falls back to default" "$log" " sh 1440"
done
out="$(run_prune 0.85 GOCACHE_FAIL=1)"
check_contains "failing trim reports skipped" "$out" "GO_CACHE_TRIMMED:skipped=trim_failed"
check_contains "failing trim does not fail prune" "$out" "PODMAN_PRUNED:images="
out="$(run_prune 0.85 GOCACHE_OUT=garbage)"
check_contains "garbled trim output reports skipped" "$out" "GO_CACHE_TRIMMED:skipped=trim_failed"
if run_prune 0.85 GOCACHE_FAIL=1 >/dev/null; then rc=0; else rc=1; fi
check_contains "failing trim exits 0" "rc=$rc" "rc=0"
out="$(run_prune 0.85 PODMAN_MISSING=cfg-agent:latest)"
check_contains "no image: trim skipped" "$out" "GO_CACHE_TRIMMED:skipped=no_image"

echo ""
echo "== go build cache size limit =="
out="$(run_prune 0.85 CFGMS_AGENT_GO_CACHE_MAX_GB=5)"; log="$(cat "$TMP/podman.log")"
check_contains "above threshold: age and size passed" "$log" " sh 1440 5368709120 /cache"
run_prune 0.50 CFGMS_AGENT_GO_CACHE_MAX_GB=0 >/dev/null; log="$(cat "$TMP/podman.log")"
check_not_contains "below threshold, limit 0: no trim container" "$log" "cfgms-go-build-cache"
run_prune 0.85 CFGMS_AGENT_GO_CACHE_MAX_GB=0 >/dev/null; log="$(cat "$TMP/podman.log")"
check_contains "above threshold, limit 0: age rule only" "$log" " sh 1440 0 /cache"
out="$(run_prune 0.50 GOCACHE_FAIL=1)"
check_contains "below threshold: failing trim reports skipped" "$out" "GO_CACHE_TRIMMED:skipped=trim_failed"
if run_prune 0.50 GOCACHE_FAIL=1 >/dev/null; then rc=0; else rc=1; fi
check_contains "below threshold: failing trim exits 0" "rc=$rc" "rc=0"
out="$(run_prune 0.50 PODMAN_MISSING=cfg-agent:latest)"
check_not_contains "below threshold, no image: quiet" "$out" "GO_CACHE_TRIMMED"
for bad in "" abc -5 1.5 "1;rm -rf /" "5 " 100001 99999999999999999999 9999999999999999; do
  got="$(bash -c "${FUNCS}"$'\n_docker_go_cache_limit_bytes "$1"' _ "$bad")"
  check_eq_d "bad limit '$bad' falls back to 60 GB" "$got" "64424509440"
done
check_eq_d "limit 100000 is accepted" "$(bash -c "${FUNCS}"$'\n_docker_go_cache_limit_bytes 100000')" "$((100000 * 1073741824))"
check_eq_d "limit 0 is off" "$(bash -c "${FUNCS}"$'\n_docker_go_cache_limit_bytes 0')" "0"
check_eq_d "limit 2 is 2 GB" "$(bash -c "${FUNCS}"$'\n_docker_go_cache_limit_bytes 2')" "2147483648"

# The trim script itself, on a temp dir (never the real volume).
bash -c "${FUNCS}"$'\n_docker_go_cache_script' > "$TMP/trim.sh"
mkfile() { # mkfile <dir> <name> <hours-ago> [bytes]
  mkdir -p "$1/$(dirname "$2")"; truncate -s "${4:-1000}" "$1/$2"
  touch -d "$3 hours ago" "$1/$2"
}
left() { (cd "$1" && find . -type f | sort | tr '\n' ' '); }

d="$TMP/c1"; for i in 1 2 3 4 5 6; do mkfile "$d" "a/f$i" $((11 - i)); done
out="$(sh "$TMP/trim.sh" 0 4000 "$d")"
check_eq_d "over limit: oldest go first, stops at 80% of limit" "$(left "$d")" "./a/f4 ./a/f5 ./a/f6 "
check_eq_d "over limit: before and after reported" "$out" "6000 3000"

d="$TMP/c2"; mkfile "$d" old 3; for i in 1 2 3; do mkfile "$d" "n$i" 1; done
sh "$TMP/trim.sh" 0 1000 "$d" >/dev/null
check_eq_d "recent files stay even when over the limit" "$(left "$d")" "./n1 ./n2 ./n3 "
d="$TMP/c2b"; for i in 1 2 3; do mkfile "$d" "n$i" 1; done; mkfile "$d" edge 1; touch -d "114 minutes ago" "$d/edge"
sh "$TMP/trim.sh" 0 1000 "$d" >/dev/null
check_eq_d "a file changed 1.9 h ago stays" "$(left "$d")" "./edge ./n1 ./n2 ./n3 "

d="$TMP/c3"; for i in 1 2 3; do mkfile "$d" "f$i" $((20 + i)); done
sh "$TMP/trim.sh" 0 0 "$d" >/dev/null
check_eq_d "limit 0 is off: nothing deleted" "$(left "$d")" "./f1 ./f2 ./f3 "
sh "$TMP/trim.sh" 0 3000 "$d" >/dev/null
check_eq_d "at the limit: nothing deleted" "$(left "$d")" "./f1 ./f2 ./f3 "

d="$TMP/c4"; mkfile "$d" old 30 3000; mkfile "$d" mid 20 3000; mkfile "$d" new 10 3000
sh "$TMP/trim.sh" 0 8000 "$d" >/dev/null
check_eq_d "stops once at the target (6400)" "$(left "$d")" "./mid ./new "

d="$TMP/c5"; out5="$TMP/outside"; mkfile "$out5" big/f 50 5000; mkfile "$d" a 40; mkfile "$d" b 30
ln -s "$out5" "$d/dirlink"; ln -s "$out5/big/f" "$d/filelink"
sh "$TMP/trim.sh" 0 1500 "$d" >/dev/null
check_eq_d "symlink target dir is untouched" "$(left "$out5")" "./big/f "
check_eq_d "symlinks themselves are kept, real files trimmed" "$(cd "$d" && find . -type l | sort | tr '\n' ' ')" "./dirlink ./filelink "
check_eq_d "the one real file left is the newest" "$(left "$d")" "./b "

d="$TMP/c6"; mkfile "$d" "x y/f 1" 9; mkfile "$d" "x y/f 2" 8; mkfile "$d" z 7
sh "$TMP/trim.sh" 0 1500 "$d" >/dev/null
check_eq_d "names with spaces are handled" "$(left "$d")" "./z "
d="$TMP/c8"; mkfile "$d" "ab/old" 30; mkfile "$d" "cd/old" 40; mkfile "$d" "ef/new" 0
sh "$TMP/trim.sh" 0 1500 "$d" >/dev/null
check_eq_d "size rule keeps every folder" "$(cd "$d" && find . -type d | sort | tr '\n' ' ')" ". ./ab ./cd ./ef "
sh "$TMP/trim.sh" 60 0 "$d" >/dev/null
check_eq_d "age rule keeps every folder" "$(cd "$d" && find . -type d | sort | tr '\n' ' ')" ". ./ab ./cd ./ef "

d="$TMP/c9"; mkfile "$d" "-dash name" 30; mkfile "$d" "sp ace/--x" 31; mkfile "$d" "q'uote\\b" 32; mkfile "$d" keep 0
sh "$TMP/trim.sh" 0 1500 "$d" >/dev/null
check_eq_d "dashes, spaces, quotes and backslashes are safe" "$(left "$d")" "./keep "

# A file used after the listing must stay: the delete step tests the age again.
d="$TMP/c10"; mkfile "$d" old 30; mkfile "$d" old2 31; mkfile "$d" new 0
mkdir -p "$TMP/fbin"
real_find="$(command -v find)"
cat > "$TMP/fbin/find" <<SH
#!/bin/sh
case "\$*" in *-printf*) out=\$("$real_find" "\$@"); touch "$d/old2"; printf '%s\n' "\$out" ;; *) exec "$real_find" "\$@" ;; esac
SH
chmod +x "$TMP/fbin/find"
PATH="$TMP/fbin:$PATH" sh "$TMP/trim.sh" 0 1500 "$d" >/dev/null
check_eq_d "a file used after the listing stays" "$(left "$d")" "./new ./old2 "

d="$TMP/c7"; mkfile "$d" old 30; mkfile "$d" new 0; mkfile "$d" older 40
sh "$TMP/trim.sh" 60 0 "$d" >/dev/null
check_eq_d "age rule still works alone (60 min)" "$(left "$d")" "./new "

echo ""
echo "== failures =="
out="$(run_prune 0.85 PODMAN_GUARD_FAIL=1)"; log="$(cat "$TMP/podman.log")"
check_contains "guard failure skips" "$out" "PODMAN_PRUNED:skipped=guard_failed"
check_not_contains "guard failure, no prune" "$log" "image prune"
if out="$(run_prune 0.85 PODMAN_PRUNE_FAIL=1)"; then rc=0; else rc=1; fi
check_contains "prune failure printed" "$out" "PODMAN_PRUNE_FAILED:images:Error: boom"
check_contains "prune failure still reports" "$out" "PODMAN_PRUNED:images=0:cache=0"
check_contains "prune failure keeps go cache trim" "$out" "GO_CACHE_TRIMMED:before="
check_contains "prune failure exits 0" "rc=$rc" "rc=0"
out="$(run_prune 0.85 PODMAN_EXISTS_RC=125)"; log="$(cat "$TMP/podman.log")"
check_contains "exists error skips" "$out" "PODMAN_PRUNED:skipped=lookup_failed:125:Error: store"
check_not_contains "exists error, no prune" "$log" "image prune"
check_not_contains "exists error, no guard made" "$log" "create --name"
out="$(run_prune 0.85 PODMAN_IMAGES_FAIL=1)"; log="$(cat "$TMP/podman.log")"
check_contains "list error skips" "$out" "PODMAN_PRUNED:skipped=list_failed:Error: list"
check_not_contains "list error, no prune" "$log" "image prune"

echo ""
echo "== newest backup kept =="
run_prune 0.85 >/dev/null; log="$(cat "$TMP/podman.log")"
check_contains "newest backup pinned" "$log" "create --name cfg-podman-prune-guard-backup --entrypoint /bin/true cfg-agent:backup-20261219162845"
g="$(grep -n 'guard-backup --entrypoint' "$TMP/podman.log" | head -1 | cut -d: -f1)"
pr="$(grep -n '^image prune -a' "$TMP/podman.log" | head -1 | cut -d: -f1)"
ran=$((ran + 1))
if [[ -n "$g" && -n "$pr" && "$g" -lt "$pr" ]]; then printf '  ok    backup guard before prune -a\n'
else printf '  FAIL  backup guard before prune -a (guard=%s prune=%s)\n' "$g" "$pr"; fail=$((fail + 1)); fi
run_prune 0.85 PODMAN_TAGS=latest >/dev/null; log="$(cat "$TMP/podman.log")"
check_not_contains "no backup: no backup guard" "$log" "guard-backup --entrypoint"
check_contains "no backup: still prunes" "$log" "image prune -a"

echo ""
echo "== backup trim in cleanup-stale =="
run_prune 0.85 >/dev/null; log="$(cat "$TMP/podman.log")"
check_contains "older backup removed over the trigger" "$log" "rmi cfg-agent:backup-20261212103134"
check_not_contains "newest backup not removed" "$log" "rmi cfg-agent:backup-20261219162845"
run_prune 0.50 >/dev/null; log="$(cat "$TMP/podman.log")"
check_not_contains "under the trigger: no backup trim" "$log" "rmi"
three="backup-20261210000000 backup-20261211000000 backup-20261212000000"
run_prune 0.85 PODMAN_TAGS="latest $three" >/dev/null
rmis="$(grep "^rmi" "$TMP/podman.log" | tr "\n" " ")"
check_eq_d "3 backups, the oldest 2 removed" "$rmis" "rmi cfg-agent:backup-20261210000000 rmi cfg-agent:backup-20261211000000 "

echo ""
echo "== store measured at the podman graph root =="
: > "$TMP/podman.log"
env PATH="$TMP/pbin:$PATH" PODMAN_LOG="$TMP/podman.log" TMP_ROOT="$TMP" \
  bash -c "${FUNCS}"$'\n_store_over_trigger || true' >/dev/null
check_contains "podman store measured at its graph root" "$(cat "$TMP/podman.log")" "info --format {{.Store.GraphRoot}}"

echo ""
echo "== wired into cleanup-stale =="
body="$(sed -n '/^  cleanup-stale)/,/CLEANUP_STALE_DONE/p' "$DISPATCH")"
check_contains "cleanup-stale calls the reclaim" "$body" "_docker_prune_reclaim"

echo ""
echo "docker_prune: ${ran} checks, ${fail} failed"
[[ "$fail" -eq 0 ]]
