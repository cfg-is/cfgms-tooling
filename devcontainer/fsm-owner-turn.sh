#!/usr/bin/env bash
# One owner turn (`epic` mode; epic-mode design §2).
#
#   fsm-owner-turn.sh <turn>
#   fsm-owner-turn.sh keepalive|compact   (a warm call, not a turn; see below)
#
# Started by the host supervisor with `exec` in the running owner container,
# as user `agent`. It runs ONE `claude -p` session turn in /workspace.
#
# Exit code: 0 the session ended; 124 the turn reached its time limit; 75
# another turn is still running; 64 bad input or the container is not ready;
# any other value is the session's own. A session that itself exits 75 or 124
# is reported as 1, so those two values always mean what this script says.
# A warm call exits 0, 1 (failed; the transcript is as before), 75 (a turn
# holds the lock), 64, or 66 (the session has no transcript yet), and prints
# one `FSM_WARM {...}` line of token numbers.
#
# Everything this script acts on comes from files the supervisor wrote, under
# the read-only /fsm/context mount -- never from its arguments or environment,
# apart from the turn number:
#
#   /fsm/context/owner.json      {"epic", "session_id", "model", "effort", "timeout_min"}
#   /fsm/context/turns/<turn>.md the events of this turn (may be empty; must exist)
#   /fsm/context/agents.json     optional: agent definitions from the harness
#
# First turn or later turn: when the session's transcript exists, the turn
# resumes it. When it does not, the turn starts the session with the
# image-baked epic prompt, followed by the events. So a turn that was lost
# before it started, or a session that was lost, heals by itself.
#
# This script runs no git or GitHub write (fsm-entrypoints_test.sh greps).
set -euo pipefail

FOT_WORKSPACE=/workspace
FOT_CONTEXT_DIR=/fsm/context
FOT_PROMPT=/usr/local/share/cfgms-agent/fsm/prompts/epic.md
# Made by the entrypoint as root, read-only for `agent`: the owner cannot
# replace the lock with something that blocks.
FOT_LOCK=/run/fsm-owner/turn.lock
FOT_READY_FILE=/tmp/fsm-owner-ready
FOT_TURN_MAX_BYTES=65536
FOT_OWNER_AGENT=owner

# The turn ends when the owner ends it (founder decision 2026-12-16, Issue
# #183). In `claude -p`, CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS is how long the
# session waits for background helper sub agents after the owner's last
# message; 0 means no limit. With 0, a helper that finished resumed the owner
# inside the same exec, so the turn ran on, under the same time limit, after
# the owner had ended it (epic 6900, run edcf6f: four turn ends, then the
# 180-minute kill). With this ceiling, `claude -p` exits at most this long
# after the owner's last message, and a helper that still runs is stopped.
# owner_session.py OWNER_BG_WAIT_CEILING_MS sets the same value on the
# container (a test compares them).
FOT_BG_WAIT_CEILING_MS=30000

# Warm calls (`fsm-owner-turn.sh keepalive|compact`, owner_session.py
# run_warm). Not owner turns: the supervisor starts them while it waits.
#
# keepalive: one tiny request on the session with the flags of a real resume,
# so the request prefix (tools, system, messages) is the same and its cache
# is read and kept for another hour. --no-session-persistence leaves the
# transcript as it was (measured: same SHA-256 before and after, and a cache
# read of the whole prefix). The hook stops every tool call: a keep-alive
# writes no file. --output-format, --settings hooks and
# --no-session-persistence do not change the request prefix (measured).
#
# compact: `/compact` with fixed instructions, on the session itself, with
# the same hook. The transcript is copied first; when the compact fails or
# writes no compact boundary, the copy is put back. A copy left by a compact
# that was stopped (the container removed) is put back by the next call
# (fot_restore_compact), under the lock, before anything else.
#
# A keep-alive has one minute: a turn that waits for it waits no longer.
FOT_KEEPALIVE_PROMPT="Reply with OK. Use no tools."
FOT_KEEPALIVE_LIMIT_MIN=1
FOT_WARM_SETTINGS='{"hooks":{"PreToolUse":[{"matcher":"*","hooks":[{"type":"command","command":"echo no tool in a warm call >&2; exit 2"}]}]}}'
FOT_COMPACT_LIMIT_MIN=5
FOT_COMPACT_PROMPT="/compact A slice has merged. Keep what you need for the rest of the epic: the Goal; the state of each success criterion (which merged slice delivered it, or still open); the decisions made and why, with the judge's answers; the files and symbols you changed; the open slices and what each one waits for; what you wait for now; the traps you found (commands, tests or rules that failed, and how you got past them). Leave out file contents you can read again and tool output."
FOT_NO_SESSION=66

# The rule the owner's first prompt ends with. Owner-specific: the one-shot
# rule of agent-context.sh (AC_HEADLESS_NO_BG_WAIT_RULE) says the session is
# "never woken up again", which is false for an owner.
FOT_TURN_END_RULE="## How your turn ends (mandatory)

You run headless (\`claude -p\`). Your turn ENDS when you send a message with
no tool call. The supervisor starts your next turn, in this same session,
when it has events for you.

- A helper sub agent that still runs when your turn ends is STOPPED about
  $(( FOT_BG_WAIT_CEILING_MS / 1000 )) seconds later, and its work that is not
  saved is lost. A background command (\`run_in_background\`, a background
  Monitor, \`&\`) is stopped a few seconds after your turn ends.
- Let every helper finish before you end your turn. When a helper must stop
  early, have it commit its work in \`/workspace\` first.
- Run every command whose result you need in the FOREGROUND, or in a helper
  that you wait for.
- NEVER end your turn to wait for a helper, a background task or a
  notification. A helper that finishes before it is stopped may still resume
  you, but do not rely on it. The next turn comes only with the supervisor's
  events."

# fot_read_owner <owner.json>
# Prints five lines: epic, session_id, model, effort, timeout_min. Prints
# nothing and returns 1 when the file is not a regular file or a field has a
# wrong shape.
fot_read_owner() {
    local f="$1"
    [[ -f "$f" && ! -L "$f" ]] || return 1
    python3 -I - "$f" <<'PY'
import json, re, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(1)
if not isinstance(d, dict):
    sys.exit(1)
epic, sid, model = d.get("epic"), d.get("session_id"), d.get("model")
effort, tmo = d.get("effort", ""), d.get("timeout_min")
ok = (isinstance(epic, int) and not isinstance(epic, bool) and 0 < epic < 10**9
      and isinstance(sid, str)
      and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", sid)
      and isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]*", model)
      and effort in ("", "low", "medium", "high", "xhigh", "max")
      and isinstance(tmo, int) and not isinstance(tmo, bool) and 1 <= tmo <= 1440)
if not ok:
    sys.exit(1)
print(epic, sid, model, effort, tmo, sep="\n")
PY
}

# fot_turn_ok <turn> -- a turn number: 1 to 99999, no leading zero.
fot_turn_ok() {
    [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]]
}

# fot_session_exists <home> <session_id>
# True when a transcript of the session exists. Claude Code names the project
# directory after the working directory, so /workspace is `-workspace`.
fot_session_exists() {
    [[ -s "$1/.claude/projects/-workspace/$2.jsonl" ]]
}

# fot_turn_text <context_dir> <turn>
# Prints the events of the turn. The supervisor writes the file for every
# turn, also when it is empty: a missing file, a link, a non-regular file or
# an oversized file is refused (returns 1). A turn without its file would
# count as "events delivered" with nothing delivered.
fot_turn_text() {
    local f="$1/turns/$2.md"
    [[ -f "$f" && ! -L "$f" ]] || return 1
    (( $(wc -c < "$f") <= FOT_TURN_MAX_BYTES )) || return 1
    cat "$f"
}

# fot_exit_code <session exit code> <seconds run> <limit in seconds>
# The exit code of the turn. `timeout` reports 124, or 137 when the session
# ignored TERM and was killed; both mean "time limit" only when the time is up.
fot_exit_code() {
    local rc="$1"
    if (( $2 >= $3 )) && [[ "$rc" == 124 || "$rc" == 137 ]]; then
        echo 124
    elif [[ "$rc" == 124 || "$rc" == 75 ]]; then
        echo 1
    else
        echo "$rc"
    fi
}

# fot_first_prompt <template> <epic> <turn text>
fot_first_prompt() {
    local out
    out=$(cat "$1")
    shopt -u patsub_replacement 2>/dev/null || true
    out=${out//\{\{SUBJECT_REF\}\}/Epic #$2}
    if [[ -n "$3" ]]; then
        out+=$'\n\n'"## Events"$'\n\n'"$3"
    fi
    printf '%s\n' "$out"
}

# fot_run_claude <timeout_min> <claude arguments...>
# Runs the session under the turn's time limit, with the owner's environment.
# Not `exec`: the script holds the turn lock (fd 9) until the session has
# ended. 9<&- keeps the lock out of the session, so a helper process it
# leaves behind cannot hold the lock after the turn.
fot_run_claude() {
    local timeout_min="$1"
    shift
    CFGMS_AGENT_MODE=true CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS="$FOT_BG_WAIT_CEILING_MS" \
        timeout --signal=TERM --kill-after=60 "${timeout_min}m" claude "$@" 9<&-
}

# fot_warm_line <kind> <exit code> [transcript]
# Reads the `--output-format json` result of a warm call on stdin and prints
# one line `FSM_WARM {...}`: numbers and booleans only, never the reply text.
# For a compact, the sizes come from the last compact boundary of the
# transcript.
IFS= read -r -d '' FOT_WARM_PY <<'PY' || true
import json, sys
kind, rc, tx = sys.argv[1], sys.argv[2], sys.argv[3]
res = {}
for line in sys.stdin.read().splitlines()[::-1]:
    try:
        d = json.loads(line)
    except ValueError:
        continue
    if isinstance(d, dict):
        res = d
        break
def num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
u = res.get("usage") if isinstance(res.get("usage"), dict) else {}
out = {"kind": kind, "exit": int(rc) if rc.isdigit() else 0,
       "error": bool(res.get("is_error", True)),
       "input": num(u.get("input_tokens")), "cache_read": num(u.get("cache_read_input_tokens")),
       "cache_write": num(u.get("cache_creation_input_tokens")), "output": num(u.get("output_tokens"))}
if tx:
    meta = {}
    try:
        with open(tx, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4 * 1024 * 1024))
            for raw in f.read().splitlines():
                if b"compact_boundary" not in raw:
                    continue
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("subtype") == "compact_boundary":
                    meta = r.get("compactMetadata") or {}
    except OSError:
        pass
    if isinstance(meta, dict):
        out.update(pre_tokens=num(meta.get("preTokens")), post_tokens=num(meta.get("postTokens")),
                   compact_ms=num(meta.get("durationMs")))
print("FSM_WARM " + json.dumps(out, sort_keys=True))
PY
fot_warm_line() {
    python3 -I -c "$FOT_WARM_PY" "$1" "$2" "${3:-}"
}

# fot_compact_count <transcript> -- how many compact boundaries it holds.
fot_compact_count() {
    local n
    n=$(grep -c '"subtype":"compact_boundary"' "$1" 2>/dev/null) || true
    echo "${n:-0}"
}

# fot_keepalive <claude arguments of a resume...>
fot_keepalive() {
    local out line rc=0
    out=$(fot_run_claude "$FOT_KEEPALIVE_LIMIT_MIN" "$@" --no-session-persistence \
        --output-format json --settings "$FOT_WARM_SETTINGS" -p "$FOT_KEEPALIVE_PROMPT") || rc=$?
    line=$(printf '%s\n' "$out" | fot_warm_line keepalive "$rc")
    printf '%s\n' "$line"
    (( rc == 0 )) && [[ "$line" == *'"error": false'* ]]
}

# fot_compact <transcript> <claude arguments of a resume...>
# A failed compact (an error exit, or no new compact boundary) leaves the
# transcript as it was before: the copy is put back.
fot_compact() {
    local tx="$1" keep="$1.pre-compact" before after out rc=0
    shift
    before=$(fot_compact_count "$tx")
    cp -p -- "$tx" "$keep" || return 1
    out=$(fot_run_claude "$FOT_COMPACT_LIMIT_MIN" "$@" --output-format json \
        --settings "$FOT_WARM_SETTINGS" -p "$FOT_COMPACT_PROMPT") || rc=$?
    after=$(fot_compact_count "$tx")
    if (( rc == 0 && after > before )); then
        rm -f -- "$keep"
        printf '%s\n' "$out" | fot_warm_line compact 0 "$tx"
        return 0
    fi
    mv -f -- "$keep" "$tx"
    printf '%s\n' "$out" | fot_warm_line compact "$(( rc == 0 ? 1 : rc ))"
    return 1
}

# fot_restore_compact <transcript>
# A compact that did not finish (its container was removed) left its copy:
# the session is put back as it was before that compact.
fot_restore_compact() {
    if [[ -f "$1.pre-compact" && ! -L "$1.pre-compact" ]]; then
        mv -f -- "$1.pre-compact" "$1"
        echo "fsm-owner-turn: a compact that did not finish was undone" >&2
    fi
}

# fot_session_flags <model> [more flags...]
# Sets FOT_FLAGS: the session flags of every call, a turn or a warm call. The
# one place they are built: a flag that only a turn had would change the
# request prefix of a keep-alive, and every keep-alive would miss the cache.
fot_session_flags() {
    FOT_FLAGS=(--dangerously-skip-permissions --model "$@")
}

if [[ "${CFGMS_FSM_OWNER_TURN_SOURCE_ONLY:-}" == "1" ]]; then
    return 0 2>/dev/null || exit 0
fi

turn="${1:-}"
warm=""
if [[ "$turn" == keepalive || "$turn" == compact ]]; then
    warm="$turn"
elif ! fot_turn_ok "$turn"; then
    echo "ERROR: fsm-owner-turn: usage: fsm-owner-turn.sh <turn number>|keepalive|compact" >&2
    exit 64
fi
if [[ "$(id -u)" -eq 0 ]]; then
    echo "ERROR: fsm-owner-turn: must run as agent, not root" >&2
    exit 64
fi
if [[ ! -e "$FOT_READY_FILE" ]]; then
    echo "ERROR: fsm-owner-turn: the owner container is not ready (firewall and login not set up)" >&2
    exit 64
fi

mapfile -t owner < <(fot_read_owner "${FOT_CONTEXT_DIR}/owner.json" || true)
if [[ ${#owner[@]} -ne 5 ]]; then
    echo "ERROR: fsm-owner-turn: ${FOT_CONTEXT_DIR}/owner.json is missing or malformed" >&2
    exit 64
fi
epic="${owner[0]}" session_id="${owner[1]}" model="${owner[2]}" effort="${owner[3]}" timeout_min="${owner[4]}"

text=""
if [[ -z "$warm" ]] && ! text=$(fot_turn_text "$FOT_CONTEXT_DIR" "$turn"); then
    echo "ERROR: fsm-owner-turn: ${FOT_CONTEXT_DIR}/turns/${turn}.md is missing, or not a plain file within the size limit" >&2
    exit 64
fi

# One turn at a time.
if [[ ! -f "$FOT_LOCK" || -L "$FOT_LOCK" ]] || ! exec 9<"$FOT_LOCK"; then
    echo "ERROR: fsm-owner-turn: the turn lock ${FOT_LOCK} is missing (the entrypoint makes it)" >&2
    exit 64
fi
if ! flock -n 9; then
    echo "ERROR: fsm-owner-turn: another turn is still running" >&2
    exit 75
fi
tx="$HOME/.claude/projects/-workspace/${session_id}.jsonl"
fot_restore_compact "$tx"

if [[ -n "$warm" ]] && ! fot_session_exists "$HOME" "$session_id"; then
    echo "ERROR: fsm-owner-turn: ${warm}: the session has no transcript" >&2
    exit "$FOT_NO_SESSION"
fi

session_args=()
if fot_session_exists "$HOME" "$session_id"; then
    session_args=(--resume "$session_id")
    prompt="$text"
    [[ -n "$prompt" ]] || prompt="Continue."
    mode=resume
else
    session_args=(--session-id "$session_id")
    prompt=$(fot_first_prompt "$FOT_PROMPT" "$epic" "$text")
    prompt+=$'\n\n'"${FOT_TURN_END_RULE}"
    mode=start
fi

agent_args=()
if [[ -f "${FOT_CONTEXT_DIR}/agents.json" && ! -L "${FOT_CONTEXT_DIR}/agents.json" ]]; then
    agent_args=(--agents "${FOT_CONTEXT_DIR}/agents.json" --agent "$FOT_OWNER_AGENT")
fi

effort_args=()
if [[ -n "$effort" ]] && [[ "$(claude --help 2>/dev/null || true)" == *"--effort"* ]]; then
    effort_args=(--effort "$effort")
fi

fot_session_flags "$model" "${effort_args[@]}" "${agent_args[@]}" "${session_args[@]}"
cd "$FOT_WORKSPACE"
if [[ -n "$warm" ]]; then
    if [[ "$warm" == keepalive ]]; then
        fot_keepalive "${FOT_FLAGS[@]}" || exit 1
    else
        fot_compact "$tx" "${FOT_FLAGS[@]}" || exit 1
    fi
    exit 0
fi
echo "Owner turn ${turn} (${mode}, epic=${epic}, model=${model}, effort=${effort:-default}, limit=${timeout_min}min)..."
rc=0
SECONDS=0
fot_run_claude "$timeout_min" "${FOT_FLAGS[@]}" -p "$prompt" || rc=$?
exit "$(fot_exit_code "$rc" "$SECONDS" "$(( timeout_min * 60 ))")"
