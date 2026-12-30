#!/bin/bash
# starts.sh: start owners in the order of $D/start-list.txt (one entry per line, # = comment):
#   <issue> | <issue>@<audited run>@<base sha> | resume:<run id>
# The file is read again before every try: change the list by editing the file, never by stopping this job.
# An entry leaves the list when it started or cannot start. One instance only. CAP = open owners at most.
source "$(dirname "${BASH_SOURCE[0]}")/orc-lib.sh"
source "$(dirname "${BASH_SOURCE[0]}")/prestart-lib.sh"
CAP=${CAP:-13}; L="$D/start-list.txt"; touch "$L"
exec 8> "$D/.starts.lock"; flock -n 8 || { echo "another starts.sh runs"; exit 1; }
F='^(DISPATCH|FSM_|IMAGE_STALE|LAUNCH_FAILED|ERROR)'
last=
while :; do
  # raw is the line as written (to take it out); t is the entry without blanks and a comment.
  raw=$(grep -vE '^\s*(#|$)' "$L" | head -1)
  t=$(sed 's/[[:space:]]*#.*$//; s/^[[:space:]]*//; s/[[:space:]]*$//' <<< "$raw")
  [ -n "$t" ] || { sleep 60; continue; }
  { [ "$(names | grep -c '^cfg-owner-')" -lt "$CAP" ] && room; } || { sleep 40; continue; }
  n=$(sed 's/^resume:epic-//' <<< "$t" | grep -oE '^[0-9]+')
  [ -n "$n" ] || { say "no issue number in the entry, removed: $t"; drop_line "$L" "$raw"; continue; }

  # A lost run: the entry goes out. A clash: it goes to the end. Main not good: wait. A reason is said once.
  w=$(entry_ok "$t" "$n"); c=$?
  if [ $c = 1 ]; then say "#$n NOT STARTED: $w, removed"; drop_line "$L" "$raw"; continue; fi
  if [ $c = 2 ]; then
    [ "$w#$n" = "$last" ] || say "#$n $w"
    last="$w#$n"; drop_line "$L" "$raw"; echo "$raw" >> "$L"; sleep 60; continue
  fi
  w=$(main_ok) || { [ "$w" = "$last" ] || say "NO START, main: $w"; last=$w; sleep 300; continue; }
  last=

  # Each owner has its own ceiling file: open for its start only. balance.sh sets it back within a
  # minute, and the owner's tests obey it.
  ceil="$CONF/cpu-load-ceiling-owner-$n"; echo "${CFGMS_ORC_START_CEILING:-38}" > "$ceil"
  run=("${NOGATE[@]}" "CFGMS_FSM_VALIDATE_TIMEOUT_MIN=${CFGMS_FSM_VALIDATE_TIMEOUT_MIN:-110}" "CFGMS_CPU_LOAD_CEILING_FILE=$ceil")
  case $t in
    resume:*)
      o=$(launch "${run[@]}" "$S/po-act.sh" dispatch resume "${t#resume:}" 2>&1 | grep -E "$F") ;;
    *)
      fix=()
      if [[ "$t" == *@* ]]; then
        r=${t#*@}; fix=(--audit-fix "${r%@*}" --audit-base "${r#*@}")
        [ -f "$D/fix-$n-diagnosis.md" ] && fix+=(--diagnosis-file "$D/fix-$n-diagnosis.md" --change-file "$D/fix-$n-change.md")
      fi
      id=$("$S/project-queue.sh" item-for-issue "$n" 2>/dev/null)
      if [ ${#fix[@]} = 0 ] && [ "$("$S/project-queue.sh" get-item "$id" 2>/dev/null | jq -r .status)" != Ready ]; then
        say "#$n not at Ready, removed"; drop_line "$L" "$raw"; continue
      fi
      "$S/pipeline-helper.sh" protected-status "$n" 2>/dev/null | grep -qE ':(no_section|approved)$' \
        || { say "#$n protected paths not approved, removed"; drop_line "$L" "$raw"; continue; }
      o=$(launch "${run[@]}" "$S/po-act.sh" dispatch --epic "$n" --item-id "$id" "${fix[@]}" 2>&1 | grep -E "$F") ;;
  esac
  if grep -q '^DISPATCH_DEFERRED' <<< "$o"; then sleep 40; continue; fi
  r=$(grep -oE 'run_resumable:epic-[0-9]+-[0-9TZ]+-[0-9a-f]+' <<< "$o" | head -1 | cut -d: -f2)
  if [ -n "$r" ]; then
    drop_line "$L" "$raw"; { echo "resume:$r"; cat "$L"; } > "$L.new"; mv "$L.new" "$L"
    say "#$n resumable, resume first"; continue
  fi
  say "#$n $o"; drop_line "$L" "$raw"
  if grep -qE '^(DISPATCHED_EPIC|FSM_RESUMED)' <<< "$o"; then
    podman update --cpu-quota "${CFGMS_ORC_START_QUOTA:-80000}" --cpu-period 100000 --cpu-shares 256 "cfg-owner-$n" >/dev/null 2>&1
    sleep 240
  fi
done
