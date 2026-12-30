#!/bin/bash
# balance.sh: every 60 s give the owner containers a CPU quota that fits the number of running
# validators, and hold new validators back (the ceiling files) when many run. Touches only cfg-owner-*
# and cfg-validate-* containers. One instance only. Ends after HOURS. State files in $D:
#   prio-tests.txt  "<validator container name or pattern> [cpu shares]": goes first, with the shares
#                   given here (default: the shares of the oldest ones)
#   red-main        while it exists the base branch fails every test: new owner tests are held (not prtests.sh), running ones
#                   get little CPU. A line "repair <issue>" names the epic that repairs it: its owner,
#                   its tests and its ceiling file stay open.
source "$(dirname "${BASH_SOURCE[0]}")/orc-lib.sh"
exec 9> "$D/.balance.lock"; flock -n 9 || { echo "another balance runs"; exit 1; }
# Owner quota (us per 100000) and load ceiling for 0, 1, 2, ... validators; the last value serves all above.
# Owners have a low CPU weight, so validators go first already; a small quota only made owners submit untested work.
read -ra QUOTA <<< "${CFGMS_ORC_OWNER_QUOTAS:-250000 250000 200000 160000 120000 90000 60000}"
read -ra CEIL <<< "${CFGMS_ORC_CEILINGS:-36 36 36 34 12 12 10}"
FIRST=${CFGMS_ORC_FIRST_TESTS:-4}; HI=8192; LO=1024
REPAIR_SHARES=${CFGMS_ORC_REPAIR_SHARES:-40000}; REPAIR_QUOTA=600000
PROC=${CFGMS_ORC_PROC_DIR:-/proc}; CGROUP=${CFGMS_ORC_CGROUP_DIR:-/sys/fs/cgroup}
step() { local i=$1; shift; [ "$i" -lt $# ] || i=$(($#-1)); shift "$i"; echo "$1"; }
# cg CONTAINER FILE: the first word of a cgroup file of the container; fails when it does not run
cg() {
  local p
  p=$(podman inspect -f '{{.State.Pid}}' "$1" 2>/dev/null); [ -n "$p" ] && [ "$p" != 0 ] || return 1
  cut -d' ' -f1 "$CGROUP$(cut -d: -f3 "$PROC/$p/cgroup" 2>/dev/null | sed 's#/container$##')/$2" 2>/dev/null || true
}
shares() { # CONTAINER SHARES
  [ "$(podman inspect -f '{{.HostConfig.CpuShares}}' "$1" 2>/dev/null)" = "$2" ] || podman update --cpu-shares "$2" "$1" >/dev/null 2>&1
}
# prio TEST: the shares that prio-tests.txt gives it ("first" = no number); fails when it is not listed
prio() {
  local pat s
  while read -r pat s; do
    [[ -n "$pat" && "$pat" != \#* ]] || continue
    # shellcheck disable=SC2053 # a pattern is meant
    [[ "$1" == $pat ]] && { [[ "$s" =~ ^[0-9]+$ ]] && echo "$s" || echo first; return 0; }
  done 2>/dev/null < "$D/prio-tests.txt"
  return 1
}
end=$(( $(date +%s) + ${HOURS:-14}*3600 )); last=""; touch "$D/prio-tests.txt"
while [ "$(date +%s)" -lt $end ]; do
  n=$(names); v=$(grep -c '^cfg-validate-' <<< "$n")
  q=$(step "$v" "${QUOTA[@]}"); c=$(step "$v" "${CEIL[@]}")
  # One new test at a time: the ceiling is just above the load now, so waiting tests do not start together.
  if [ "$v" -le 3 ]; then d=$(awk '{print int($2)+3}' "$LOADAVG"); [ "$d" -ge "$c" ] || c=$d; fi
  red=; repair=()
  if [ -e "$D/red-main" ]; then red=1; mapfile -t repair < <(sed -nE 's/^repair #?([0-9]+).*/\1/p' "$D/red-main"); fi
  for x in "$CONF/cpu-load-ceiling" "$CONF/cpu-load-ceiling-starts" "$CONF"/cpu-load-ceiling-owner-*; do
    [[ "$x" != *'*' ]] || continue
    y=$c
    if [ -n "$red" ]; then
      y=1; [[ "$x" != *-starts ]] || y=60
      for e in "${repair[@]}"; do [[ "$x" != *-owner-$e ]] || y=60; done
    fi
    echo "$y" > "$x"
  done
  for o in $(grep '^cfg-owner-' <<< "$n"); do
    cur=$(cg "$o" cpu.max) || continue
    want=$q; w=256
    for e in "${repair[@]}"; do [ "$o" != "cfg-owner-$e" ] || { want=$REPAIR_QUOTA; w=4096; }; done
    [ "$cur" = "$want" ] || podman update --cpu-quota "$want" --cpu-period 100000 --cpu-shares $w "$o" >/dev/null 2>&1
  done
  # The oldest tests first: a test that runs out of time wastes the whole run.
  k=0
  for t in $(podman ps --format '{{.Created}}|{{.Names}}' 2>/dev/null | grep '|cfg-validate-' | sort | cut -d'|' -f2); do
    k=$((k+1)); [ $k -le "$FIRST" ] && w=$HI || w=$LO
    for e in "${repair[@]}"; do [[ "$t" != cfg-validate-epic-$e && "$t" != cfg-validate-epic-$e-* ]] || { shares "$t" "$REPAIR_SHARES"; continue 2; }; done
    if [ -n "$red" ]; then shares "$t" 512; continue; fi
    if s=$(prio "$t"); then [ "$s" = first ] && w=$HI || { shares "$t" "$s"; continue; }; fi
    a=$(cg "$t" cpu.weight) && [ -n "$a" ] || continue
    if [ "$w" = "$HI" ]; then [ "$a" -ge 300 ]; else [ "$a" -lt 200 ] && [ "$a" -gt 30 ]; fi \
      || podman update --cpu-shares "$w" "$t" >/dev/null 2>&1
  done
  [ "$v" = "$last" ] || { say "validators=$v owner_quota=$q ceiling=$c load=$(cut -d' ' -f1-3 "$LOADAVG")"; last=$v; }
  sleep 60
done
echo BALANCE_END
