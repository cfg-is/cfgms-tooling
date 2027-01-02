#!/usr/bin/env bash
# Fake pipeline-helper.sh for the FSM tests: logs argv, answers lease and create-story.
#   FSM_FAKE_LEASE=held|free          lease-status answer (default held)
#   FSM_FAKE_LEASE_HELD_CALLS=N       lease-status answers HELD for the first N calls, then FREE
#   FSM_FAKE_RENEW=ok|lost            lease-renew answer (default ok)
printf '{"tool":"pipeline-helper","argv":%s}\n' "$(python3 -c 'import json,sys;print(json.dumps(sys.argv[1:]))' "$@")" >> "${FSM_FAKE_LOG:-/dev/null}"
# FSM_FAKE_HANG=<subcommand>: that call does not answer (the test sets a short
# CFGMS_FSM_SCRIPT_TIMEOUT_SECS). exec: the caller's kill stops the sleep too.
[[ -n "${FSM_FAKE_HANG:-}" && "${FSM_FAKE_HANG}" == "$1" ]] && exec sleep 30
if [[ "$1" == create-* || "$1" == file-private-fix ]]; then
  # FSM_FAKE_HELPER_KILL_ON=N: the Nth create-* (or file-private-fix) call
  # SIGKILLs its caller (the supervisor) before doing anything: a crash
  # between two filings.
  if [[ -n "${FSM_FAKE_HELPER_KILL_ON:-}" ]]; then
    f="${FSM_FAKE_STATE:-/nonexistent}/helper-create-calls" n=0
    mkdir -p "$(dirname "$f")"; [[ -f "$f" ]] && n=$(cat "$f"); n=$((n + 1)); echo "$n" > "$f"
    if [[ "$n" -eq "$FSM_FAKE_HELPER_KILL_ON" ]]; then kill -KILL "$PPID"; exit 1; fi
  fi
  # FSM_FAKE_REAL_HELPER=<path>: create-* runs the real pipeline-helper.sh
  # (a directory copy), which reaches GitHub only through the fake gh on PATH.
  [[ -n "${FSM_FAKE_REAL_HELPER:-}" ]] && exec bash "$FSM_FAKE_REAL_HELPER" "$@"
fi
held() {
  if [[ -n "${FSM_FAKE_LEASE_HELD_CALLS:-}" ]]; then
    local f="${FSM_FAKE_STATE:-/nonexistent}/lease-status-calls" n=0
    mkdir -p "$(dirname "$f")"; [[ -f "$f" ]] && n=$(cat "$f"); n=$((n + 1)); echo "$n" > "$f"
    [[ "$n" -le "$FSM_FAKE_LEASE_HELD_CALLS" ]]; return
  fi
  [[ "${FSM_FAKE_LEASE:-held}" == "held" ]]
}
case "$1" in
  lease-status)
    # a story-<item> lease seen by an epic run's story check:
    # FSM_FAKE_STORY_LEASE=held|error|free|old_held (the epic suites set
    # free by default; unset, a story key answers like any other lease;
    # old_held: only the old name `story-PVTI_...` is held)
    if [[ "$2" == story-* && -n "${FSM_FAKE_STORY_LEASE:-}" ]]; then
      mode="${FSM_FAKE_STORY_LEASE:-free}"
      if [[ "$mode" == old_held ]]; then
        [[ "$2" == story-PVTI_* ]] && mode=held || mode=free
      fi
      case "$mode" in
        held) echo "HELD:$2:other-host:exp=9999999999:expired=false" ;;
        error) echo "ERROR:$2:gh failed"; exit 1 ;;
        *) echo "FREE:$2" ;;
      esac
      exit 0
    fi
    # a lease name of the old form (`story-<ITEM_ID>`, `draft-<ITEM_ID>`):
    # FSM_FAKE_LEGACY_LEASE=me|other|error; unset, free (no older host)
    if [[ "$2" =~ ^(story|draft)-PVTI_ ]]; then
      case "${FSM_FAKE_LEGACY_LEASE:-free}" in
        me) echo "HELD:$2:${CFGMS_HOST_ID}:exp=9999999999:expired=false" ;;
        other) echo "HELD:$2:other-host:exp=9999999999:expired=false" ;;
        error) echo "ERROR:$2:gh failed"; exit 1 ;;
        *) echo "FREE:$2" ;;
      esac
      exit 0
    fi
    if held; then echo "HELD:$2:${CFGMS_HOST_ID}:exp=9999999999:expired=false"
    else echo "FREE:$2"; fi ;;
  lease-acquire)
    # FSM_FAKE_ACQUIRE=held: another host holds the lease
    if [[ "${FSM_FAKE_ACQUIRE:-ok}" == "held" ]]; then echo "HELD:$2:other-host"; exit 1; fi
    echo "ACQUIRED:$2:${CFGMS_HOST_ID}:exp=9999999999" ;;
  lease-release) echo "RELEASED:$2" ;;
  lease-renew)
    if [[ "${FSM_FAKE_RENEW:-ok}" == "ok" ]]; then echo "RENEWED:$2:${CFGMS_HOST_ID}:exp=9999999999"
    else echo "NOT_HOLDER:$2:other-host"; exit 1; fi ;;
  create-story) echo "CREATED_DRAFT:PVTI_fake" ;;
  file-private-fix)
    # FSM_FAKE_PRIVATE_FIX=ok: the verb files a private draft; =half: the
    # draft was made but its status was not set (the real verb's two lines);
    # unset, the helper does not know the verb (a helper from before it existed)
    case "${FSM_FAKE_PRIVATE_FIX:-}" in
      ok) echo "CREATED_DRAFT:PVTI_fakeprivate" ;;
      half)
        echo "ERROR: file-private-fix — the private draft could not be created (create-story failed; its output is not shown, it can hold private text)"
        echo "draft PVTI_fakehalf exists without a status"
        exit 1 ;;
      *) echo "ERROR: unknown command: $1" >&2; exit 1 ;;
    esac ;;
  *) echo OK ;;
esac
