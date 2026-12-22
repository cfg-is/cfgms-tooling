#!/bin/bash
# FSM validator: the SHELL of the top-level make (fsm-validate-timing.mk).
#
# make runs every recipe line of its own targets as
#
#   <this> --fsv-shell=<the Makefile's SHELL> --fsv-state=<dir> \
#          --fsv-target=<target> <the Makefile's .SHELLFLAGS> <line>
#
# When the target is not the one of the line before, it prints one line to
# stderr:
#
#   fsm-validate: <UTC time> target <previous> ended after <N>s; target <new> starts
#
# and then execs the Makefile's own shell with the Makefile's own flags and
# the line, so the recipe runs as it would without this file. Sub-makes
# ($(MAKE) in a recipe) do not read the timing makefile and are not timed.
# The marker goes to stderr, never to stdout: a $(shell ...) call in a recipe
# runs through here too, and its stdout is the call's value.
# Nothing here may stop the recipe: every error of the marker is ignored.
fsv_shell=/bin/sh fsv_state="" fsv_target=""
case "${1:-}" in --fsv-shell=*) fsv_shell="${1#--fsv-shell=}"; shift ;; esac
case "${1:-}" in --fsv-state=*) fsv_state="${1#--fsv-state=}"; shift ;; esac
case "${1:-}" in --fsv-target=*) fsv_target="${1#--fsv-target=}"; shift ;; esac

fsv_mark() {
    local now="$EPOCHSECONDS" start="" cur="" ts
    if [[ -f "${fsv_state}/current" ]]; then
        read -r start cur < "${fsv_state}/current" || true
    fi
    [[ "$cur" == "$fsv_target" ]] && return 0
    TZ=UTC printf -v ts '%(%Y-%m-%dT%H:%M:%SZ)T' "$now"
    if [[ -n "$cur" && "$start" =~ ^[0-9]+$ ]]; then
        printf 'fsm-validate: %s target %s ended after %ss; target %s starts\n' \
            "$ts" "$cur" "$((now - start))" "$fsv_target" >&3
    else
        printf 'fsm-validate: %s target %s starts\n' "$ts" "$fsv_target" >&3
    fi
    printf '%s %s\n' "$now" "$fsv_target" > "${fsv_state}/current.tmp" \
        && mv -f "${fsv_state}/current.tmp" "${fsv_state}/current"
}

if [[ -n "$fsv_target" && -n "$fsv_state" && -d "$fsv_state" ]]; then
    fsv_mark 3>&2 2>/dev/null || true
fi
exec "$fsv_shell" "$@"
