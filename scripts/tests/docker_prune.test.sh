#!/usr/bin/env bash
# Hermetic tests for the automatic Docker and podman space reclaim run from
# cleanup-stale (Issue #4861). `docker` and `podman` shims on PATH record every invocation and
# returns canned output — the repo's shell-test convention (see cleanup_reap),
# not a mock of a CFGMS component.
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
mkdir -p "$TMP/bin"
cat > "$TMP/bin/docker" <<'SHIM'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$DOCKER_LOG"
case "$1 $2" in
  "image prune") echo "Total reclaimed space: 16.63GB" ;;
  "builder prune") echo "Total reclaimed space: 74.61GB" ;;
  "image inspect") [[ "${DOCKER_INSPECT_RC:-0}" == 0 ]] || { echo "Error: daemon" >&2; exit "$DOCKER_INSPECT_RC"; } ;;
  "images cfg-agent")
    [[ -n "${DOCKER_IMAGES_FAIL:-}" ]] && { echo "Error: list" >&2; exit 1; }
    printf '%s\n' ${DOCKER_TAGS:-latest backup-20261212103134 backup-20261219162845} ;;
  "info --format") echo "$TMP_ROOT" ;;
  "run --rm")
    [[ -n "${GOCACHE_FAIL:-}" ]] && exit 1
    echo "${GOCACHE_OUT:-300 100}" ;;
esac
exit 0
SHIM
chmod +x "$TMP/bin/docker"
mkdir -p "$TMP/pbin"
cat > "$TMP/pbin/podman" <<'SHIM'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$PODMAN_LOG"
case "$1 $2" in
  "image exists")
    [[ -n "${PODMAN_EXISTS_RC:-}" ]] && { echo "Error: store"; exit "$PODMAN_EXISTS_RC"; }
    [[ " ${PODMAN_MISSING:-} " == *" $3 "* ]] && exit 1; exit 0 ;;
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
  "run --rm") echo "300 100" ;;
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
FUNCS="$(sed -n '/^# _rt <prog/,/^# _image_rebuild__body/p' "$DISPATCH" | sed '$d')"$'\n'"$FUNCS"
# The prune functions call the container program through the runtime library
# (the `docker` function, CFGMS_CONTAINER_RUNTIME, container_runtime_root).
FUNCS="source '$(dirname "$DISPATCH")/lib/container-runtime.sh'"$'\n'"$FUNCS"

run_prune() {
  # run_prune <disk-frac> [extra env...] — prints stdout; log in $DOCKER_LOG
  local frac="$1"; shift
  : > "$TMP/docker.log"; : > "$TMP/podman.log"
  # Pin the runtime, or on a podman host (the host setting file) the Docker
  # prune runs against the real podman store. Extra env may override PATH.
  env PATH="$TMP/bin:$TMP/pbin:$PATH" DOCKER_LOG="$TMP/docker.log" PODMAN_LOG="$TMP/podman.log" CFGMS_CONTAINER_RUNTIME=docker TMP_ROOT="$TMP" \
    CFGMS_TEST_DOCKER_PRUNE_DISK_FRAC="$frac" IMAGE_REBUILD_LOCK="$TMP/rebuild.lock" "$@" \
    bash -c "set -euo pipefail; _image_rebuild_write_holder() { :; }; ${FUNCS}"$'\n_docker_prune_reclaim'
}

echo ""
echo "docker_prune.test.sh — automatic Docker reclaim"
echo "-----------------------------------------------"

echo ""
echo "== threshold trigger =="
out="$(run_prune 0.50)"; log="$(cat "$TMP/docker.log")"
check_not_contains "below threshold: no DOCKER_PRUNED line" "$out" "DOCKER_PRUNED"
check_not_contains "below threshold: no prune invoked" "$log" "prune"
out="$(run_prune 0.85)"; log="$(cat "$TMP/docker.log")"
check_contains "above threshold: reports bytes" "$out" "DOCKER_PRUNED:images=16630000000:cache=74610000000"
check_contains "above threshold: image prune runs" "$log" "image prune -a -f --filter until=168h"
check_contains "above threshold: builder prune runs" "$log" "builder prune -f --filter until=168h"
out="$(run_prune 0.85 CFGMS_AGENT_DOCKER_PRUNE_AT=0.90)"
check_not_contains "env raises the threshold" "$out" "DOCKER_PRUNED"
out="$(run_prune 0.85 CFGMS_AGENT_DOCKER_PRUNE_IMAGE_AGE=24h CFGMS_AGENT_DOCKER_PRUNE_CACHE_AGE=48h)"; log="$(cat "$TMP/docker.log")"
check_contains "image age env honoured" "$log" "image prune -a -f --filter until=24h"
check_contains "cache age env honoured" "$log" "builder prune -f --filter until=48h"
out="$(run_prune 0.85 'CFGMS_AGENT_DOCKER_PRUNE_IMAGE_AGE=1;rm -rf /')"; log="$(cat "$TMP/docker.log")"
check_contains "malformed age falls back to default" "$log" "image prune -a -f --filter until=168h"

echo ""
echo "== never-remove list =="
run_prune 0.95 >/dev/null; log="$(cat "$TMP/docker.log")"
check_not_contains "never passes --volumes" "$log" "--volumes"
check_not_contains "never runs system prune" "$log" "system prune"
check_not_contains "never prunes volumes" "$log" "volume"
check_not_contains "never force-removes images" "$(grep '^rmi' "$TMP/docker.log" || true)" "-f"
check_contains "cfg-agent:latest pinned by a guard container" "$log" "create --name cfg-prune-guard --entrypoint /bin/true cfg-agent:latest"
create_line="$(grep -n 'create --name' "$TMP/docker.log" | head -1 | cut -d: -f1)"
prune_line="$(grep -n 'image prune' "$TMP/docker.log" | head -1 | cut -d: -f1)"
rm_line="$(grep -n 'rm -f cfg-prune-guard' "$TMP/docker.log" | tail -1 | cut -d: -f1)"
ran=$((ran + 1))
if [[ -n "$create_line" && "$create_line" -lt "$prune_line" && "$prune_line" -lt "$rm_line" ]]; then
  printf '  ok    guard created before prune and removed after\n'
else printf '  FAIL  guard ordering create=%s prune=%s rm=%s\n' "$create_line" "$prune_line" "$rm_line"; fail=$((fail + 1)); fi

echo ""
echo "== no prune during a build =="
if command -v flock >/dev/null 2>&1; then
  : > "$TMP/rebuild.lock"
  (
    exec 200>"$TMP/rebuild.lock"; flock 200
    out="$(run_prune 0.95)"; log="$(cat "$TMP/docker.log")"
    check_contains "held rebuild lock skips" "$out" "DOCKER_PRUNED:skipped=build_in_progress"
    check_not_contains "held rebuild lock: no prune invoked" "$log" "prune"
    echo "$fail $ran" > "$TMP/counts"
  )
  read -r fail ran < "$TMP/counts"
else
  : > "$TMP/rebuild.lock.held"
  out="$(run_prune 0.95)"; log="$(cat "$TMP/docker.log")"
  check_contains "held rebuild lock skips" "$out" "DOCKER_PRUNED:skipped=build_in_progress"
  check_not_contains "held rebuild lock: no prune invoked" "$log" "prune"
fi
out="$(run_prune 0.95)"
check_contains "lock released: prune proceeds" "$out" "DOCKER_PRUNED:images="

echo ""
echo "== go build cache trim =="
out="$(run_prune 0.50)"; log="$(cat "$TMP/docker.log")"
check_not_contains "below threshold: no trim" "$out" "GO_CACHE_TRIMMED"
check_not_contains "below threshold: no trim container" "$log" "cfgms-go-build-cache"
out="$(run_prune 0.85)"; log="$(cat "$TMP/docker.log")"
check_contains "above threshold: trim reports bytes" "$out" "GO_CACHE_TRIMMED:before=300:after=100"
check_contains "trim mounts the volume, default 24h = 1440m" "$log" "-v cfgms-go-build-cache:/cache cfg-agent:latest -c"
check_contains "default age passed as 1440 minutes" "$log" " sh 1440"
check_not_contains "trim never removes the volume" "$log" "volume"
check_not_contains "trim never runs go clean" "$log" "go clean"
run_prune 0.85 CFGMS_AGENT_GO_CACHE_MAX_AGE=2h >/dev/null; log="$(cat "$TMP/docker.log")"
check_contains "age knob honoured (2h = 120m)" "$log" " sh 120"
run_prune 0.85 CFGMS_AGENT_GO_CACHE_MAX_AGE=30m >/dev/null; log="$(cat "$TMP/docker.log")"
check_contains "age knob honoured in minutes" "$log" " sh 30"
for bad in "" "abc" "0h" "-5h" "1;rm -rf /"; do
  run_prune 0.85 "CFGMS_AGENT_GO_CACHE_MAX_AGE=$bad" >/dev/null; log="$(cat "$TMP/docker.log")"
  check_contains "bad age '$bad' falls back to default" "$log" " sh 1440"
done
out="$(run_prune 0.85 GOCACHE_FAIL=1)"
check_contains "failing trim reports skipped" "$out" "GO_CACHE_TRIMMED:skipped=trim_failed"
check_contains "failing trim does not fail prune" "$out" "DOCKER_PRUNED:images="
out="$(run_prune 0.85 GOCACHE_OUT=garbage)"
check_contains "garbled trim output reports skipped" "$out" "GO_CACHE_TRIMMED:skipped=trim_failed"
if run_prune 0.85 GOCACHE_FAIL=1 >/dev/null; then rc=0; else rc=1; fi
check_contains "failing trim exits 0" "rc=$rc" "rc=0"
if command -v flock >/dev/null 2>&1; then
  (
    exec 200>"$TMP/rebuild.lock"; flock 200
    out="$(run_prune 0.95)"; log="$(cat "$TMP/docker.log")"
    check_not_contains "held build lock: no go cache trim" "$out" "GO_CACHE_TRIMMED"
    check_not_contains "held build lock: no trim container" "$log" "cfgms-go-build-cache"
    echo "$fail $ran" > "$TMP/counts"
  )
  read -r fail ran < "$TMP/counts"
fi

echo ""
echo "== podman reclaim =="
out="$(run_prune 0.50)"; plog="$(cat "$TMP/podman.log")"
check_not_contains "podman: below threshold, no line" "$out" "PODMAN_PRUNED"
check_not_contains "podman: below threshold, no prune" "$plog" "prune"
out="$(run_prune 0.85)"; plog="$(cat "$TMP/podman.log")"
check_contains "podman: counts removed IDs" "$out" "PODMAN_PRUNED:images=3:cache=2"
check_contains "podman: docker prune still runs" "$out" "DOCKER_PRUNED:images="
check_contains "podman: unused images older than the age" "$plog" "image prune -a -f --filter until=168h"
check_contains "podman: dangling images pruned at any age" $'\n'"$plog"$'\n' $'\nimage prune -f\n'
check_not_contains "podman: no age filter on dangling" "$plog" "image prune -f --filter"
check_not_contains "podman: never --external (build containers keep theirs)" "$plog" "--external"
check_not_contains "podman: rmi never forced" "$(grep '^rmi' "$TMP/podman.log" || true)" "-f"
check_not_contains "podman: never volumes" "$plog" "volume"
check_not_contains "podman: never system prune" "$plog" "system prune"
for ref in cfg-agent:latest cfgms-test-runner:latest; do
  check_contains "podman: $ref pinned by a guard" "$plog" "--entrypoint /bin/true $ref"
done
first_create="$(grep -n '^create --name' "$TMP/podman.log" | tail -1 | cut -d: -f1)"
first_prune="$(grep -n '^image prune' "$TMP/podman.log" | head -1 | cut -d: -f1)"
last_prune="$(grep -n '^image prune' "$TMP/podman.log" | tail -1 | cut -d: -f1)"
last_rm="$(grep -n '^rm -f cfg-podman-prune-guard' "$TMP/podman.log" | tail -1 | cut -d: -f1)"
ran=$((ran + 1))
if [[ -n "$first_create" && -n "$last_rm" && "$first_create" -lt "$first_prune" && "$last_prune" -lt "$last_rm" ]]; then
  printf '  ok    podman: guards created before prune and removed after\n'
else printf '  FAIL  podman guard ordering create=%s prune=%s..%s rm=%s\n' "$first_create" "$first_prune" "$last_prune" "$last_rm"; fail=$((fail + 1)); fi
run_prune 0.85 CFGMS_AGENT_DOCKER_PRUNE_IMAGE_AGE=24h CFGMS_AGENT_DOCKER_PRUNE_CACHE_AGE=48h >/dev/null; plog="$(cat "$TMP/podman.log")"
check_contains "podman: image age env honoured" "$plog" "image prune -a -f --filter until=24h"
check_not_contains "podman: cache age does not hold dangling" "$plog" "until=48h"
if command -v flock >/dev/null 2>&1; then
  (
    exec 200>"$TMP/rebuild.lock"; flock 200
    out="$(run_prune 0.95)"; plog="$(cat "$TMP/podman.log")"
    check_contains "podman: running build skips" "$out" "skipped=build_in_progress"
    check_not_contains "podman: running build, no prune" "$plog" "prune"
    echo "$fail $ran" > "$TMP/counts"
  )
  read -r fail ran < "$TMP/counts"
fi
run_prune 0.85 PODMAN_MISSING=cfgms-test-runner:latest >/dev/null; plog="$(cat "$TMP/podman.log")"
check_not_contains "podman: absent tag gets no guard" "$plog" "/bin/true cfgms-test-runner:latest"
check_contains "podman: absent tag still prunes" "$plog" "image prune -a"
out="$(run_prune 0.85 PODMAN_GUARD_FAIL=1)"; plog="$(cat "$TMP/podman.log")"
check_contains "podman: guard failure skips" "$out" "PODMAN_PRUNED:skipped=guard_failed"
check_not_contains "podman: guard failure, no prune" "$plog" "image prune"
if out="$(run_prune 0.85 PODMAN_PRUNE_FAIL=1)"; then rc=0; else rc=1; fi
check_contains "podman: failure printed" "$out" "PODMAN_PRUNE_FAILED:images:Error: boom"
check_contains "podman: failure still reports" "$out" "PODMAN_PRUNED:images=0:cache=0"
check_contains "podman: failure keeps docker prune" "$out" "DOCKER_PRUNED:images="
check_contains "podman: failure keeps go cache trim" "$out" "GO_CACHE_TRIMMED:before="
check_contains "podman: failure exits 0" "rc=$rc" "rc=0"
out="$(run_prune 0.85 PATH="$TMP/bin:$TMP/sys")"
check_not_contains "podman absent: skipped quietly" "$out" "PODMAN"
check_contains "podman absent: docker prune runs" "$out" "DOCKER_PRUNED:images="
out="$(run_prune 0.85 CFGMS_CONTAINER_RUNTIME=podman)"; plog="$(cat "$TMP/podman.log")"; log="$(cat "$TMP/docker.log")"
check_not_contains "runtime podman: no docker prune" "$out" "DOCKER_PRUNED"
check_contains "runtime podman: podman prune" "$out" "PODMAN_PRUNED:images=3:cache=2"
check_contains "runtime podman: go cache trim via podman" "$plog" "cfgms-go-build-cache"
check_not_contains "runtime podman: docker untouched" "$log" "prune"

echo ""
echo "== newest backup kept =="
run_prune 0.85 >/dev/null; log="$(cat "$TMP/docker.log")"; plog="$(cat "$TMP/podman.log")"
check_contains "docker: newest backup pinned" "$log" "create --name cfg-prune-guard-backup --entrypoint /bin/true cfg-agent:backup-20261219162845"
check_contains "podman: newest backup pinned" "$plog" "create --name cfg-podman-prune-guard-backup --entrypoint /bin/true cfg-agent:backup-20261219162845"
for f in docker podman; do
  g="$(grep -n 'guard-backup --entrypoint' "$TMP/$f.log" | head -1 | cut -d: -f1)"
  pr="$(grep -n '^image prune -a' "$TMP/$f.log" | head -1 | cut -d: -f1)"
  ran=$((ran + 1))
  if [[ -n "$g" && -n "$pr" && "$g" -lt "$pr" ]]; then printf '  ok    %s: backup guard before prune -a\n' "$f"
  else printf '  FAIL  %s: backup guard before prune -a (guard=%s prune=%s)\n' "$f" "$g" "$pr"; fail=$((fail + 1)); fi
done
run_prune 0.85 DOCKER_TAGS=latest PODMAN_TAGS=latest >/dev/null; log="$(cat "$TMP/docker.log")"
check_not_contains "no backup: no backup guard" "$log" "guard-backup --entrypoint"
check_contains "no backup: still prunes" "$log" "image prune -a"

echo ""
echo "== backup trim in cleanup-stale =="
run_prune 0.85 >/dev/null; log="$(cat "$TMP/docker.log")"; plog="$(cat "$TMP/podman.log")"
check_contains "docker: older backup removed over the trigger" "$log" "rmi cfg-agent:backup-20261212103134"
check_contains "podman: older backup removed over the trigger" "$plog" "rmi cfg-agent:backup-20261212103134"
check_not_contains "docker: newest backup not removed" "$log" "rmi cfg-agent:backup-20261219162845"
check_not_contains "podman: newest backup not removed" "$plog" "rmi cfg-agent:backup-20261219162845"
run_prune 0.50 >/dev/null; log="$(cat "$TMP/docker.log")$(cat "$TMP/podman.log")"
check_not_contains "under the trigger: no backup trim" "$log" "rmi"
three="backup-20261210000000 backup-20261211000000 backup-20261212000000"
run_prune 0.85 DOCKER_TAGS="latest $three" PODMAN_TAGS="latest $three" >/dev/null
for f in docker podman; do
  rmis="$(grep "^rmi" "$TMP/$f.log" | tr "\n" " ")"
  check_eq_d "$f: 3 backups, the oldest 2 removed" "$rmis" "rmi cfg-agent:backup-20261210000000 rmi cfg-agent:backup-20261211000000 "
done
if command -v flock >/dev/null 2>&1; then
  (
    exec 200>"$TMP/rebuild.lock"; flock 200
    run_prune 0.95 >/dev/null; log="$(cat "$TMP/docker.log")$(cat "$TMP/podman.log")"
    check_not_contains "running build: no backup trim" "$log" "rmi"
    echo "$fail $ran" > "$TMP/counts"
  )
  read -r fail ran < "$TMP/counts"
fi

echo ""
echo "== lookup errors fail closed =="
out="$(run_prune 0.85 DOCKER_INSPECT_RC=125)"; log="$(cat "$TMP/docker.log")"
check_contains "docker: inspect error skips" "$out" "DOCKER_PRUNED:skipped=lookup_failed:125:Error: daemon"
check_not_contains "docker: inspect error, no prune" "$log" "image prune"
check_contains "docker: inspect error, podman still prunes" "$out" "PODMAN_PRUNED:images=3"
out="$(run_prune 0.85 PODMAN_EXISTS_RC=125)"; plog="$(cat "$TMP/podman.log")"
check_contains "podman: exists error skips" "$out" "PODMAN_PRUNED:skipped=lookup_failed:125:Error: store"
check_not_contains "podman: exists error, no prune" "$plog" "image prune"
check_not_contains "podman: exists error, no guard made" "$plog" "create --name"
check_contains "podman: exists error, docker still prunes" "$out" "DOCKER_PRUNED:images="
out="$(run_prune 0.85 DOCKER_INSPECT_RC=1 PODMAN_MISSING=cfg-agent:latest)"
check_contains "docker: missing image (1) still prunes" "$out" "DOCKER_PRUNED:images="
out="$(run_prune 0.85 PODMAN_IMAGES_FAIL=1)"; plog="$(cat "$TMP/podman.log")"
check_contains "podman: list error skips" "$out" "PODMAN_PRUNED:skipped=list_failed:Error: list"
check_not_contains "podman: list error, no prune" "$plog" "image prune"
out="$(run_prune 0.85 DOCKER_IMAGES_FAIL=1)"; log="$(cat "$TMP/docker.log")"
check_contains "docker: list error skips" "$out" "DOCKER_PRUNED:skipped=list_failed:Error: list"
check_not_contains "docker: list error, no prune" "$log" "image prune"

echo ""
echo "== trigger per store =="
out="$(run_prune 0.95 CFGMS_TEST_PODMAN_PRUNE_DISK_FRAC=0.50)"; plog="$(cat "$TMP/podman.log")"
check_contains "docker full: docker prunes" "$out" "DOCKER_PRUNED:images="
check_not_contains "docker full, podman not: no podman prune" "$out" "PODMAN_PRUNED"
check_not_contains "docker full, podman not: podman untouched" "$plog" "prune"
out="$(run_prune 0.50 CFGMS_TEST_PODMAN_PRUNE_DISK_FRAC=0.95)"; log="$(cat "$TMP/docker.log")"
check_contains "podman full: podman prunes" "$out" "PODMAN_PRUNED:images="
check_not_contains "podman full, docker not: no docker prune" "$out" "DOCKER_PRUNED"
check_not_contains "podman full, docker not: docker untouched" "$log" "prune"
check_not_contains "podman full, docker runtime not: no go cache trim" "$out" "GO_CACHE_TRIMMED"
: > "$TMP/docker.log"; : > "$TMP/podman.log"
env PATH="$TMP/bin:$TMP/pbin:$PATH" DOCKER_LOG="$TMP/docker.log" PODMAN_LOG="$TMP/podman.log" TMP_ROOT="$TMP" \
  bash -c "${FUNCS}"$'\n_store_disk_frac podman; _store_disk_frac docker' >/dev/null
check_contains "podman store measured at its graph root" "$(cat "$TMP/podman.log")" "info --format {{.Store.GraphRoot}}"
check_contains "docker store measured at its root dir" "$(cat "$TMP/docker.log")" "info --format {{.DockerRootDir}}"

echo ""
echo "== wired into cleanup-stale =="
body="$(sed -n '/^  cleanup-stale)/,/CLEANUP_STALE_DONE/p' "$DISPATCH")"
check_contains "cleanup-stale calls the reclaim" "$body" "_docker_prune_reclaim"

echo ""
echo "docker_prune: ${ran} checks, ${fail} failed"
[[ "$fail" -eq 0 ]]
