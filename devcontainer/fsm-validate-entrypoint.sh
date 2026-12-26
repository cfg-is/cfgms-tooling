#!/usr/bin/env bash
# FSM validator entrypoint (scripts/fsm/DESIGN.md §7).
#
# The authoritative `make test-agent-complete` run on a candidate tree, in a
# container no agent ever ran in and that holds no credential of any kind.
# scripts/fsm/validator.py launches it with:
#
#   /fsm/candidate                      private clone of (BASE, candidate tree), ro
#   /workspace                          empty tmpfs
#   /home/agent/.cache/go-build         Go build cache: the validator-only
#                                       shared cache, or a per-run folder
#   /home/agent/.cache/golangci-lint    shared lint cache (only with the
#   /home/agent/.cache/staticcheck      shared cache; absent otherwise)
#   /home/agent/.cache/fsm-tmp          per-run temp dir
#
# make sees CFGMS_VALIDATOR=1: the cfgms Makefile keeps the build and test
# cache (no `go clean -testcache`) only in this container. make also sees
# CFGMS_API_TEST_SHARDS, derived from the container's cgroup CPU and memory
# limits (fsv_api_test_shards), when either is set.
#
# Order of operations:
#   1. as root: init-firewall.sh (a validator egress fragment with no model
#      provider), then make the tmpfs /workspace agent-owned;
#   2. one-way drop to `agent` with a scrubbed environment: `env -i` plus a
#      fixed allowlist (fsv_env_assignments below). No variable of the
#      launcher's environment reaches make: every name and value make sees is
#      set here;
#   3. as agent: copy the read-only candidate into /workspace (keeping its
#      private .git, so `git diff --cached` and merge-base gates work);
#   4. run `make test-agent-complete`: the container's exit code is make's.
#
# Timing, so a long run can be split later (no change in what runs): each
# phase prints a line with its UTC time and length. With the timing files of
# the image (fsm-validate-timing.mk, fsm-validate-make-shell.sh) the
# top-level make reads the timing makefile after the candidate's own, and a
# line goes to stderr each time its target changes (fsv_make_args). Every
# such line starts with `fsm-validate: `; scripts/fsm/validator.py reads the
# log without them when it classifies a failure.
#
# Nothing in the candidate tree is read, sourced or executed before step 3.
# The verdict is the supervisor's `docker wait`; the evidence is `docker logs`.
set -euo pipefail

# --- Fixed locations and environment (not taken from the environment) -------
FSV_CANDIDATE=/fsm/candidate
FSV_WORKSPACE=/workspace
FSV_RESOLV_CONF=/etc/resolv.conf
FSV_TARGET=test-agent-complete
FSV_HOME=/home/agent
FSV_PATH=/go/bin:/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
FSV_GOCACHE="${FSV_HOME}/.cache/go-build"
FSV_TMPDIR="${FSV_HOME}/.cache/fsm-tmp"
FSV_FIREWALL_HARNESS=validator
FSV_CGROUP_DIR=/sys/fs/cgroup
FSV_API_SHARDS_MAX=8
FSV_TIMING_MK=/usr/local/share/cfgms-agent/fsm/fsm-validate-timing.mk
FSV_TIMING_SHELL=/usr/local/bin/fsm-validate-make-shell.sh
# The same path as FSV_TIMING_STATE in fsm-validate-timing.mk.
FSV_TIMING_STATE=/tmp/fsm-validate-timing
# Memory budget per api.test shard: one -race api.test shard plus its share of
# the link. An estimate, not a measurement: 8 shards in a 4 GiB container were
# OOM-killed, so a shard needs more than 512 MiB; 1 GiB is the working figure.
FSV_API_SHARD_BYTES=1073741824

# fsv_cgroup_line <file> -- the first line of a cgroup interface file, or
# nothing when the file is missing or unreadable. Never fails.
fsv_cgroup_line() {
    local line=""
    [[ -r "$1" ]] || return 0
    { IFS= read -r line || true; } < "$1" 2>/dev/null || true
    printf '%s' "$line"
}

# fsv_api_test_shards -- the api.test shard count for the cfgms Makefile
# (CFGMS_API_TEST_SHARDS), from this container's own cgroup v2 limits. The
# Makefile's default is $(nproc), which inside the container is the host's
# core count: --cpus is a CFS quota, not a cpuset.
#   cpus   = floor(quota / period) of cpu.max, at least 1
#   memory = floor(memory.max / FSV_API_SHARD_BYTES), at least 1
#   shards = min(cpus, memory), clamped to 1..FSV_API_SHARDS_MAX
# A missing file or "max" leaves that dimension unlimited. With both unlimited
# nothing is printed, and the Makefile's default applies. Content that is not
# the cgroup v2 format yields 1: the slowest run, but never an OOM kill and
# never a failed start. Values longer than 18 digits (beyond 2^59) count as
# unlimited, so the arithmetic cannot overflow. Prints one digit or nothing;
# like fsv_base_branch, the digits are listed one by one under LC_ALL=C.
# Called as root before the drop and again as agent: cpu.max and memory.max
# are world-readable (0644), so both passes compute the same value.
fsv_api_test_shards() {
    local LC_ALL=C d='0123456789' cpu mem quota period
    local num="^[${d}]{1,18}\$" big="^[${d}]{19,}\$"
    local bad=0 cpus="" mems="" n=""
    cpu="$(fsv_cgroup_line "${FSV_CGROUP_DIR}/cpu.max")"
    mem="$(fsv_cgroup_line "${FSV_CGROUP_DIR}/memory.max")"
    if [[ -n "$cpu" ]]; then
        quota="${cpu%% *}"
        period="${cpu#* }"
        if [[ "$cpu" != *" "* || ! "$period" =~ $num ]] || (( 10#$period == 0 )); then
            bad=1
        elif [[ "$quota" =~ $num ]]; then
            cpus=$(( 10#$quota / 10#$period ))
            (( cpus >= 1 )) || cpus=1
        elif [[ "$quota" != max && ! "$quota" =~ $big ]]; then
            bad=1
        fi
    fi
    if [[ -n "$mem" ]]; then
        if [[ "$mem" =~ $num ]]; then
            mems=$(( 10#$mem / FSV_API_SHARD_BYTES ))
            (( mems >= 1 )) || mems=1
        elif [[ "$mem" != max && ! "$mem" =~ $big ]]; then
            bad=1
        fi
    fi
    if (( bad )); then
        echo "WARNING: unrecognised cgroup cpu.max/memory.max content; api.test shards = 1" >&2
        n=1
    elif [[ -n "$cpus" || -n "$mems" ]]; then
        n="${cpus:-$mems}"
        if [[ -n "$mems" ]] && (( mems < n )); then
            n="$mems"
        fi
        (( n <= FSV_API_SHARDS_MAX )) || n="$FSV_API_SHARDS_MAX"
        (( n >= 1 )) || n=1
    fi
    if [[ "$n" =~ ^[12345678]$ ]]; then
        printf '%s\n' "$n"
    fi
    return 0
}

# fsv_base_branch -- the launcher's CFGMS_BASE_BRANCH (validator.py sets the
# run's base branch), else main. A value that is not a plain branch name
# (the rule of scripts/lib/base-branch.sh) fails: nothing runs.
# The letters and digits are listed one by one (not as ranges, which match
# non-ASCII characters under a UTF-8 locale), and the check runs with LC_ALL=C.
fsv_base_branch() {
    local LC_ALL=C v="${CFGMS_BASE_BRANCH:-main}"
    local a='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
    local re="^[${a}][${a}._-]*(/[${a}][${a}._-]*)*\$"
    if [[ ${#v} -ge 1 && ${#v} -le 100 \
          && "$v" =~ $re \
          && "$v" != *..* && "$v" != *.lock && "$v" != *. && "$v" != HEAD ]]; then
        printf '%s\n' "$v"
        return 0
    fi
    echo "ERROR: CFGMS_BASE_BRANCH is not a plain branch name" >&2
    return 1
}

# fsv_env_assignments -- prints the scrubbed environment, NAME=VALUE per line.
# Values are constants, except TMPDIR/GOCACHE, which fall back to private
# directories when the per-run mounts are missing or not writable, and
# CFGMS_BASE_BRANCH, which is the validated launcher value (fsv_base_branch):
# the cfgms gates read the base as origin/<base>. CFGMS_API_TEST_SHARDS is
# printed only when fsv_api_test_shards derives a value from the cgroup limits.
# CFGMS_VALIDATOR_SKIP_GO_RACE=1 is printed only when the launcher set exactly
# that value (validator.py: every changed path is on the non-Go allowlist), for the cfgms
# Makefile to skip its Go -race test groups. Any other value is dropped.
fsv_env_assignments() {
    local tmpdir="$FSV_TMPDIR" gocache="$FSV_GOCACHE" base shards
    [[ -d "$tmpdir" && -w "$tmpdir" ]] || tmpdir=/tmp
    [[ -d "$gocache" && -w "$gocache" ]] || gocache="${FSV_HOME}/.cache/fsm-go-build"
    base="$(fsv_base_branch)" || return 1
    shards="$(fsv_api_test_shards)"
    printf '%s\n' \
        "PATH=${FSV_PATH}" \
        "HOME=${FSV_HOME}" \
        "USER=agent" \
        "LOGNAME=agent" \
        "SHELL=/bin/bash" \
        "LANG=C.UTF-8" \
        "TMPDIR=${tmpdir}" \
        "GOPATH=/go" \
        "GOMODCACHE=${FSV_HOME}/go/pkg/mod" \
        "GOCACHE=${gocache}" \
        "GOFLAGS=-modcacherw" \
        "GOTOOLCHAIN=local" \
        "TRIVY_CACHE_DIR=${FSV_HOME}/.cache/trivy" \
        "UV_OFFLINE=1" \
        "CFGMS_AGENT_MODE=true" \
        "CFGMS_AUTONOMOUS=true" \
        "CFGMS_VALIDATOR=1" \
        "CFGMS_BASE_BRANCH=${base}"
    if [[ -n "$shards" ]]; then
        printf '%s\n' "CFGMS_API_TEST_SHARDS=${shards}"
    fi
    if [[ "${CFGMS_VALIDATOR_SKIP_GO_RACE:-}" == "1" ]]; then
        printf '%s\n' "CFGMS_VALIDATOR_SKIP_GO_RACE=1"
    fi
}

# fsv_env_matches <NAME=VALUE>...
# True when the exported environment is exactly the given assignments (bash's
# own PWD, OLDPWD, SHLVL and _ aside): no other name, no other value.
fsv_env_matches() {
    local kv name
    local -A want=()
    for kv in "$@"; do
        want["${kv%%=*}"]="${kv#*=}"
    done
    while IFS= read -r name; do
        case "$name" in PWD | OLDPWD | SHLVL | _) continue ;; esac
        [[ -n "${want[$name]+x}" ]] || return 1
        [[ "${!name}" == "${want[$name]}" ]] || return 1
    done < <(compgen -e)
    for name in "${!want[@]}"; do
        [[ -n "${!name+x}" ]] || return 1
    done
    return 0
}

# fsv_firewall_active -- the post-conditions of init-firewall.sh a non-root
# process can observe (same check as scripts/setup-env.sh).
fsv_firewall_active() {
    grep -qE '^[[:space:]]*nameserver[[:space:]]+127\.0\.0\.1[[:space:]]*$' "$FSV_RESOLV_CONF" 2>/dev/null \
        && pgrep -x dnsmasq >/dev/null 2>&1
}

# fsv_copy_candidate <src> <dest>
# Copies the candidate clone, its .git included, into <dest> (which must be
# empty). Symlinks are copied as symlinks, never followed.
fsv_copy_candidate() {
    local src="$1" dest="$2"
    if [[ ! -d "${src}/.git" ]]; then
        echo "ERROR: no candidate clone at ${src} (missing .git)" >&2
        return 1
    fi
    if [[ -n "$(ls -A "$dest" 2>/dev/null)" ]]; then
        echo "ERROR: ${dest} is not empty" >&2
        return 1
    fi
    cp -RP --preserve=mode,timestamps -- "${src}/." "${dest}/"
}

# fsv_utc <epoch> -- the time as 2026-01-02T03:04:05Z (a bash builtin, no fork).
fsv_utc() {
    local ts
    TZ=UTC printf -v ts '%(%Y-%m-%dT%H:%M:%SZ)T' "$1"
    printf '%s' "$ts"
}

# fsv_phase <name> <start epoch> -- one line: the phase ended, and its length.
fsv_phase() {
    local now="$EPOCHSECONDS"
    printf 'fsm-validate: %s phase %s ended after %ss\n' "$(fsv_utc "$now")" "$1" "$((now - $2))"
}

# fsv_make_args -- the arguments of the top-level make, one per line: the
# target alone, or `-f <the makefile make would read> -f FSV_TIMING_MK
# <target>` when the image has the timing files and the makefile names
# neither $(SHELL) nor $(.SHELLFLAGS) (the timing makefile replaces both for
# the top-level recipes; a recipe that ran them by name would get the
# wrapper). make's own choice of makefile is GNUmakefile, makefile, Makefile.
fsv_make_args() {
    local f mk=""
    for f in GNUmakefile makefile Makefile; do
        if [[ -f "$f" ]]; then
            mk="$f"
            break
        fi
    done
    if [[ -n "$mk" && -r "$FSV_TIMING_MK" && -x "$FSV_TIMING_SHELL" ]] \
            && ! grep -qE '\$[({](SHELL|\.SHELLFLAGS)[)}]' "$mk" 2>/dev/null; then
        printf '%s\n' -f "$mk" -f "$FSV_TIMING_MK"
    fi
    printf '%s\n' "$FSV_TARGET"
}

# fsv_make_end <exit code> <start epoch> -- after make, on stderr: the last
# timed target's length and make's own.
fsv_make_end() {
    local now="$EPOCHSECONDS" start="" cur="" last=""
    if [[ -f "${FSV_TIMING_STATE}/current" ]]; then
        read -r start cur < "${FSV_TIMING_STATE}/current" || true
        if [[ -n "$cur" && "$start" =~ ^[0-9]+$ ]]; then
            last="target ${cur} ended after $((now - start))s; "
        fi
    fi
    printf 'fsm-validate: %s %smake %s exited %s after %ss\n' "$(fsv_utc "$now")" "$last" \
        "$FSV_TARGET" "$1" "$((now - $2))" >&2
}

# Testability hook: fsm-entrypoints_test.sh sources this file to reach the
# functions above without running anything.
if [[ "${CFGMS_FSM_ENTRYPOINT_SOURCE_ONLY:-}" == "1" ]]; then
    return 0 2>/dev/null || exit 0
fi

# A process substitution hides a failure, so the base branch is checked here:
# an invalid value stops the run instead of falling back to develop.
fsv_base_branch >/dev/null || exit 2
mapfile -t FSV_ENV < <(fsv_env_assignments)

# --- 1+2. Root: firewall, workspace ownership, then the scrubbed drop --------
if [[ "$(id -u)" -eq 0 ]]; then
    fsv_t0="$EPOCHSECONDS"
    printf 'fsm-validate: %s phase firewall starts\n' "$(fsv_utc "$fsv_t0")"
    CFGMS_SECURITY_REVIEW_HARNESS="$FSV_FIREWALL_HARNESS" init-firewall.sh
    fsv_phase firewall "$fsv_t0"
    if [[ -d "$FSV_WORKSPACE" ]]; then
        chown agent:agent "$FSV_WORKSPACE"
    fi
    exec runuser -u agent -- env -i "${FSV_ENV[@]}" "$0"
fi

# Reached as non-root. The environment is recomputed as `agent` (the per-run
# mounts' writability is judged by the uid that will use them) and anything
# else -- including a launcher that started the container as `agent` and so
# skipped the drop above -- is replaced. Loop-free: the re-exec arrives with
# exactly these assignments.
mapfile -t FSV_ENV < <(fsv_env_assignments)
if ! fsv_env_matches "${FSV_ENV[@]}"; then
    exec env -i "${FSV_ENV[@]}" "$0"
fi
if ! fsv_firewall_active; then
    echo "ERROR: egress firewall is not established and this process ($(id -un)) cannot establish it." >&2
    echo "       Launch the container without -u so this entrypoint starts as root." >&2
    exit 1
fi

# --- 3. Candidate copy ---------------------------------------------------------
fsv_t0="$EPOCHSECONDS"
fsv_copy_candidate "$FSV_CANDIDATE" "$FSV_WORKSPACE"
fsv_phase copy "$fsv_t0"
cd "$FSV_WORKSPACE"

# --- 4. The target; make's exit code is the container's -----------------------
mapfile -t FSV_MAKE_ARGS < <(fsv_make_args)
rm -rf "$FSV_TIMING_STATE"
mkdir -p "$FSV_TIMING_STATE" 2>/dev/null || true
fsv_t0="$EPOCHSECONDS"
echo "fsm-validate: running make ${FSV_TARGET} in ${FSV_WORKSPACE}"
printf 'fsm-validate: %s phase make starts\n' "$(fsv_utc "$fsv_t0")"
fsv_rc=0
# One stream for both: the container log holds stdout and stderr apart, and the
# reader (validator.py) gets them one after the other. With two streams the
# error of a check and make's error line are thousands of lines apart.
make "${FSV_MAKE_ARGS[@]}" 2>&1 || fsv_rc=$?
fsv_make_end "$fsv_rc" "$fsv_t0" 2>&1
exit "$fsv_rc"
