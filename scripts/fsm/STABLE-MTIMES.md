# Stable file times in the validator clone

## What it does

Go's test cache keys a package result on the size, mode and modification
time of every file the test opens. It never hashes content. A validator
clone is built fresh for each run, so every file has a new time and the
cache never hits for tests that open repository files.

After `validator.build_clone` fills the clone, `stablemtime.apply` sets
the time of each tracked path from its git object id:

- file or symlink: blob id; directory: tree id; gitlink: pinned commit id.
- seconds = 2000-01-01 + (first 8 hex digits mod 10 years);
  nanoseconds = next 8 hex digits mod 1e9 (about 58 bits of the id).
- All times fall in 2000..2009: never in the future, never recent (Go
  refuses to cache a file changed under 2 s ago).
- Untracked and generated files (for example `.claude/tooling`) keep their
  real times.

A content change gives a new id, so a new time, even when the size is the
same. The same tree gives the same times in every clone.

## Switches

- `CFGMS_FSM_STABLE_MTIMES=0` (or `off`, `false`, `no`) turns it off.
- Fail closed: `stablemtime.audit` lists every `*_test.go` file of the tree
  that starts a process (`exec.Command`, `exec.CommandContext`,
  `os.StartProcess`, `syscall.Exec`). A file not in
  `stablemtime-exec-sites.txt`, or with more calls than listed, turns the
  stable times off for that clone. `build_clone` returns the result in
  `stable_mtimes` (`on`, `off`, or `off: unlisted subprocess tests ...`).
  If the audit itself fails, the times stay off.

## What Go cannot see

Go records the files and environment variables the test process opens,
reads or stats inside the module. It does not record what a subprocess
reads, the network, the clock or files outside the module. A cached pass
is wrong when such an input changed and nothing Go saw changed.

Review of the 91 test files on cfgms develop (2026-12-21) that start a
process:

- Safe: the subprocess reads only files the test wrote to a temp directory,
  the test binary again (`TestHelperProcess` pattern), or a tool of the
  image (`git init` in a temp repo, `sleep`, `cat`, `sh`, `curl` to a local
  socket, `systemctl`, `userdel`, `icacls`). Windows and macOS only files do
  not run here.
- Safe by tracking: tests that `go build` a helper use
  `pkg/testutil/buildinputs`, which reads the build inputs from inside the
  test, so Go sees them. `test_go_build_in_tests_tracks_inputs` in cfgms
  `scripts/test-scripts.sh` fails if a new `go build` test has neither
  tracking nor a reasoned `//buildinputs:not-needed`.
- Safe by a measured accident: `test/unit/build` runs `bash`, `make` and
  `git` on repository scripts. It stats the repository root, whose time
  comes from the root tree id and changes with any change to the tree. In a
  podman run, a one-byte equal-size change to a script it runs made it run
  again. Do not rely on this for a new package.
- `features/controller/api/no_isadmin_test.go` runs `grep -rn` over the
  repository root; the root stat covers it the same way.
- Not safe if it appears: a test that runs a repository script, Makefile
  or `git log` on history and never opens or stats the files or the root.
  None is known; the list is the control for it.

## Wrong "(cached)" window

The merge queue does not run the race groups. A wrong cached pass can
therefore stand until the validator Go cache changes: it is per UTC day and
per image id, so it is gone at the next day change or image change. The 80
packages that cache today carry the same risk. This change widens it to the
packages that read repository files.

## Reviewing the list

`python3 scripts/fsm/stablemtime.py sites <git dir> <tree id>` prints the
current lines. Add or raise a line only after reading what the new
subprocess reads.
