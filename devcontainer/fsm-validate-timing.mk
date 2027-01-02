# FSM validator: read after the candidate's Makefile by the top-level make
# (fsm-validate-entrypoint.sh: make -f <Makefile> -f <this> <target>).
#
# It changes no recipe. Every recipe line of the top-level make runs through
# fsm-validate-make-shell.sh, which prints a timestamped line when the target
# changes and then execs the Makefile's own SHELL with the Makefile's own
# .SHELLFLAGS. Nothing is exported and MAKEFLAGS is not changed, so sub-makes
# and the processes of the recipes see what they see without this file.
# FSV_TIMING_STATE is also FSV_TIMING_STATE in the entrypoint.
FSV_TIMING_STATE := /tmp/fsm-validate-timing
FSV_TIMING_SHELL := $(SHELL)
FSV_TIMING_SHELLFLAGS := $(.SHELLFLAGS)
SHELL := /usr/local/bin/fsm-validate-make-shell.sh
.SHELLFLAGS = --fsv-shell=$(FSV_TIMING_SHELL) --fsv-state=$(FSV_TIMING_STATE) --fsv-target=$@ $(FSV_TIMING_SHELLFLAGS)
