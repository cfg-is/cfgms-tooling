#!/usr/bin/env python3
"""
Tests: the container runtime (scripts/fsm/runtime.py and its shell twin
scripts/lib/container-runtime.sh) is podman.

  * podman by default; a host that selects docker or anything else (environment
    or host setting file) is refused, by both twins;
  * `run`/`create` get the keep-id options and `--init`; `--init` reaps
    zombies (PID 1 is otherwise `runuser`);
  * DockerCLI runs podman and adds the options to a detached run;
  * the image secret scan runs podman WITHOUT the keep-id options (it must
    read the scan folder as the container's root);
  * the shell `docker` function and CFGMS_CONTAINER_RUN array call podman
    with the same options;
  * container_label_rows (one or several labels, list-running / list-exited),
    container_time_epoch (real `inspect` times), and no script uses the
    docker-only `.Label` template or `date -d` on a container time.

Run: python3 .claude/tooling/scripts/tests/test-fsm-runtime.py
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
FSM = TESTS.parent / "fsm"
LIB = TESTS.parent / "lib" / "container-runtime.sh"
sys.path.insert(0, str(FSM))

import adapters  # noqa: E402
import runtime  # noqa: E402
import secrets_scan  # noqa: E402

KEEP_ID = ["--init", "--user", "0", "--userns=keep-id:uid=1000,gid=1000"]


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-runtime-"))
        self.file = self.tmp / "container-runtime"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "argv.log"
        for name in ("docker", "podman"):
            p = self.bin / name
            p.write_text('#!/bin/sh\necho "%s $*" >> "%s"\necho cid-1\n' % (name, self.log))
            p.chmod(p.stat().st_mode | stat.S_IXUSR)
        self._env = dict(os.environ)
        os.environ.pop("CFGMS_CONTAINER_RUNTIME", None)
        os.environ["CFGMS_CONTAINER_RUNTIME_FILE"] = str(self.file)
        os.environ["PATH"] = f"{self.bin}:{os.environ['PATH']}"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def select(self, env=None, file=None):
        os.environ.pop("CFGMS_CONTAINER_RUNTIME", None)
        if env is not None:
            os.environ["CFGMS_CONTAINER_RUNTIME"] = env
        if file is None:
            self.file.unlink(missing_ok=True)
        else:
            self.file.write_text(file)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def shell(self, script):
        return subprocess.run(["bash", "-c", f'set -euo pipefail; source "{LIB}"; {script}'],
                              capture_output=True, text=True, env=dict(os.environ))


class TestSelection(Case):
    CASES = (
        (None, None),
        (None, "podman\n"),
        (None, "podman  # this host\nignored\n"),
        (None, ""),
        ("podman", None),
        ("", "podman\n"),      # an empty variable is not a selection
    )

    def test_podman_by_default_and_when_selected(self):
        for env, file in self.CASES:
            self.select(env, file)
            self.assertEqual(runtime.name(), "podman", (env, file))
            self.assertEqual(runtime.binary(), "podman")

    def test_shell_twin_selects_the_same(self):
        for env, file in self.CASES:
            self.select(env, file)
            p = self.shell('echo "$CFGMS_CONTAINER_RUNTIME"')
            self.assertEqual((p.returncode, p.stdout.strip()), (0, "podman"), (env, file, p.stderr))

    def test_docker_and_unknown_runtimes_are_refused_by_both(self):
        for env, file in (("docker", None), (None, "docker\n"), ("docker", "podman\n"),
                          ("lxc", None), (None, "nerdctl\n"), ("Podman", None), ("podman;id", None)):
            self.select(env, file)
            with self.assertRaises(runtime.UnknownRuntime):
                runtime.name()
            p = self.shell("echo reached")
            self.assertNotEqual(p.returncode, 0)
            self.assertNotIn("reached", p.stdout)
            self.assertIn("is not supported; the tooling runs on podman only", p.stderr)
            self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)

    def test_host_file_is_read_the_same_by_both(self):
        # (file content, accepted?)
        for text, ok in (("podman\r\n", True), ("podman\r", True), ("podman \r\n", True),
                         ("\tpodman\tx\r\n", True), ("podman\r\r\n", False),
                         ("podman\x0b\n", False), ("\x0cpodman\n", False),
                         ("docker\r\n", False), ("\r\n", True)):
            self.select(None, text)
            try:
                runtime.name()
                py = True
            except runtime.UnknownRuntime:
                py = False
            sh = self.shell("echo reached").returncode == 0
            self.assertEqual((py, sh), (ok, ok), repr(text))

    def test_entry_points_print_one_error_line_and_exit_2(self):
        env = dict(os.environ, CFGMS_CONTAINER_RUNTIME="docker", HOME=str(self.tmp / "home"),
                   CFGMS_FSM_RUNS_DIR=str(self.tmp / "runs"))
        (self.tmp / "home").mkdir()
        for argv in ([sys.executable, str(FSM / "supervisor.py"), "resume", "no-such-run"],
                     [sys.executable, str(FSM / "prvalidate.py"), "_run", "no-such-job"]):
            p = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(p.returncode, 2, (argv, p.stdout, p.stderr))
            self.assertEqual(p.stderr.strip().splitlines(),
                             ["ERROR: container runtime 'docker' is not supported; "
                              "the tooling runs on podman only"], argv)


class TestRunArgs(Case):
    def test_keep_id_on_run_and_create_only(self):
        self.assertEqual(runtime.agent_run_args(), KEEP_ID)
        self.assertEqual(runtime.with_agent_run_args(["run", "-d", "img"]),
                         ["run"] + KEEP_ID + ["-d", "img"])
        self.assertEqual(runtime.with_agent_run_args(["create", "img"]), ["create"] + KEEP_ID + ["img"])
        for argv in (["ps", "-a"], ["rm", "-f", "run"], ["logs", "x"], []):
            self.assertEqual(runtime.with_agent_run_args(argv), argv)

    def test_podman_run_gets_an_init_that_reaps_zombies(self):
        # PID 1 must reap orphans: without --init it is the entrypoint's
        # `runuser`, and a long owner run fills podman's pids limit with
        # zombies (epic 6900 run died on `fork: Resource temporarily unavailable`).
        self.assertIn("--init", runtime.with_agent_run_args(["run", "-d", "img"]))
        self.assertIn("--init", runtime.with_agent_run_args(["create", "img"]))
        p = self.shell('printf "%s\\n" "${CFGMS_CONTAINER_RUN[@]}"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--init", p.stdout.split())
        launcher = (TESTS.parent / "reeve-launch.sh").read_text()
        self.assertIn('RUNTIME_RUN_ARGS=("${CFGMS_CONTAINER_RUN_ARGS[@]}")', launcher)

    def test_docker_cli_runs_podman(self):
        cli = adapters.DockerCLI()
        self.assertEqual(cli.binary, "podman")
        self.assertEqual(cli.run_detached(["run", "-d", "--name", "n", "img"]), "cid-1")
        cli.rm_force("n")
        self.assertEqual(self.calls(), ["podman run " + " ".join(KEEP_ID) + " -d --name n img",
                                        "podman rm -f n"])

    def test_secret_scan_uses_the_program_without_keep_id(self):
        scan = self.tmp / "scan"
        scan.mkdir()
        secrets_scan.image_scanner_hook(image="img")(str(scan), [])
        (call,) = self.calls()
        self.assertTrue(call.startswith("podman run --rm --network none --cap-drop ALL"), call)
        self.assertNotIn("keep-id", call)
        self.assertNotIn("--user", call)

    def test_shell_function_and_run_array(self):
        rt, extra = "podman", " " + " ".join(KEEP_ID)
        p = self.shell('docker run -d img >/dev/null; docker create img >/dev/null; '
                       'docker ps -a >/dev/null; X=1 docker rm -f run >/dev/null; '
                       '"${CFGMS_CONTAINER_RUN[@]}" -it img >/dev/null; '
                       'command -v "$CFGMS_CONTAINER_RUNTIME" >/dev/null')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.calls(), [f"{rt} run{extra} -d img", f"{rt} create{extra} img",
                                        f"{rt} ps -a", f"{rt} rm -f run",
                                        f"{rt} run{extra} -it img"])

    def test_podman_build_keeps_the_dockerfile_shell(self):
        p = self.shell('docker build -t img -f Dockerfile . >/dev/null')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.calls(), ["podman build --format docker -t img -f Dockerfile ."])

    def _fake_label_runtime(self, name):
        # ps -q lists two ids; inspect answers like podman. Any other
        # template (the docker-only .Label form) fails, as podman's does.
        slash = ""
        p = self.bin / name
        script = (
            '#!/bin/sh\necho "NAME $*" >> "LOG"\n'
            'case "$1" in\n'
            '  ps) echo id-a; echo id-b ;;\n'
            '  inspect) [ "$2 $3 $4" = "--type container --format" ] || exit 126\n'
            '    case "$5" in\n'
            '    *".Config.Labels \\"run_id\\""*) printf "SLASHa\\trun-1\\nSLASHb\\t\\n" ;;\n'
            '    *) echo "template error" >&2; exit 125 ;; esac ;;\n'
            'esac\n')
        p.write_text(script.replace("NAME", name).replace("LOG", str(self.log))
                     .replace("SLASH", slash))
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    def test_container_label_rows(self):
        for rt in ("podman",):
            self._fake_label_runtime(rt)
            p = self.shell('container_label_rows run_id --filter label=cfg-agent=true')
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stdout, "a\trun-1\nb\t\n")
            self.assertEqual(self.calls()[0], f"{rt} ps -q --filter label=cfg-agent=true")
            # --type container: an id never resolves to an image or volume.
            self.assertTrue(self.calls()[1].startswith(f"{rt} inspect --type container --format"),
                            self.calls())
            self.assertTrue(self.calls()[1].endswith(" id-a id-b"), self.calls())

    def test_container_label_rows_no_containers_and_bad_label(self):
        empty = self.bin / "podman"
        empty.write_text('#!/bin/sh\necho "podman $*" >> "%s"\n' % self.log)
        p = self.shell('container_label_rows run_id --filter name=x')
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertEqual(self.calls(), ["podman ps -q --filter name=x"])  # no inspect
        p = self.shell('container_label_rows \'x"}}{{.Name\'')
        self.assertEqual(p.returncode, 2)

    def _fake_multi_label_runtime(self, name):
        # Logs the inspect template on its own line and answers with one row
        # per id.
        slash = ""
        p = self.bin / name
        script = (
            '#!/bin/sh\necho "NAME $*" >> "LOG"\n'
            'case "$1" in\n'
            '  ps) case "$*" in\n'
            '    *" -q"*) echo id-a; echo id-b ;;\n'
            '    *"{{.Names}}"*) printf "a\\tUp 5 minutes\\nb\\tUp 2 hours\\n" ;;\n'
            '    *) echo "template error" >&2; exit 125 ;; esac ;;\n'
            '  inspect) [ "$2 $3 $4" = "--type container --format" ] || exit 126\n'
            '    case "$5" in\n'
            '    *".Label "*|*"index .Labels"*) echo "template error" >&2; exit 125 ;;\n'
            '    *".Config.Labels"*) printf "SLASHa\\t7\\tissue\\tfeature/x\\t\\nSLASHb\\t\\tpr-fix\\t\\t12\\n" ;;\n'
            '    *) echo "template error" >&2; exit 125 ;; esac ;;\n'
            'esac\n')
        p.write_text(script.replace("NAME", name).replace("LOG", str(self.log))
                     .replace("SLASH", slash))
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    def test_container_label_rows_reads_several_labels_in_order(self):
        for rt in ("podman",):
            self._fake_multi_label_runtime(rt)
            p = self.shell('container_label_rows issue,mode,branch,pr -a --filter status=exited')
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stdout, "a\t7\tissue\tfeature/x\t\nb\t\tpr-fix\t\t12\n")
            self.assertEqual(self.calls()[0], f"{rt} ps -q -a --filter status=exited")
            self.assertIn('--format {{.Name}}\t{{index .Config.Labels "issue"}}\t'
                          '{{index .Config.Labels "mode"}}\t{{index .Config.Labels "branch"}}\t'
                          '{{index .Config.Labels "pr"}} id-a id-b', self.calls()[1])
        for bad in ("issue,", ",issue", "issue,,pr", 'a,x"}}{{.Name'):
            p = self.shell(f"container_label_rows '{bad}'")
            self.assertEqual(p.returncode, 2, bad)

    def test_list_running_and_list_exited(self):
        # Columns as /isoagents documents them: list-running Name, Status,
        # Issue, Mode, Branch, PR; list-exited Name, Issue, Mode, Branch, PR.
        dispatch = TESTS.parent / "agent-dispatch.sh"
        home = self.tmp / "home"
        home.mkdir()
        for rt in ("podman",):
            self._fake_multi_label_runtime(rt)
            env = dict(os.environ, HOME=str(home), CFGMS_NO_TSS_REEXEC="1",
                       CFGMS_TEST_REPO_ROOT=str(self.tmp), CFGMS_TEST_WORKTREE_BASE=str(self.tmp / "wt"))
            run = subprocess.run(["bash", str(dispatch), "list-running"],
                                 capture_output=True, text=True, env=env)
            self.assertEqual(run.stdout, "a\tUp 5 minutes\t7\tissue\tfeature/x\t\n"
                                         "b\tUp 2 hours\t\tpr-fix\t\t12\n", (rt, run.stderr))
            run = subprocess.run(["bash", str(dispatch), "list-exited"],
                                 capture_output=True, text=True, env=env)
            self.assertEqual(run.stdout, "a\t7\tissue\tfeature/x\t\nb\t\tpr-fix\t\t12\n", (rt, run.stderr))

    # Real `inspect` output, recorded 2026-12-02 from one container started
    # under each runtime on the same host (Europe/Paris clock).
    TIME_SAMPLES = (
        ("docker StartedAt", "2026-12-02T20:59:40.189750459Z", 1796245180),
        ("podman StartedAt", "2026-12-02 21:59:40.031239582 +0100 CET", 1796245180),
        ("docker FinishedAt", "2026-12-02T20:59:50.623402269Z", 1796245190),
        ("podman FinishedAt", "2026-12-02 21:59:50.108787233 +0100 CET", 1796245190),
        ("docker image Created", "2026-12-02T04:40:38.735424806+01:00", 1796182838),
        ("podman image Created", "2026-12-02 14:35:24.833665532 +0000 UTC", 1796222124),
        ("no fraction, negative offset", "2024-02-29 23:00:00 -0530 -0530", 1709267400),
        ("Go numeric zone name", "2026-06-01 12:00:00 +0300 +03", 1780304400),
    )
    UNREADABLE_TIMES = (
        "0001-01-01T00:00:00Z",              # docker: never started / finished
        "0001-01-01 00:00:00 +0000 UTC",     # podman: never started / finished
        "", "garbage", "2026-12-02", "2026-13-02T00:00:00Z",
        "2026-12-02T20:59:40",               # no zone: ambiguous
        "2026-12-02T20:59:40Z; id",
        # Impossible dates, times and offsets, and times before 1970 in UTC.
        "2026-04-31T00:00:00Z", "2026-02-29T00:00:00Z", "1900-02-29 00:00:00 +0000 UTC",
        "2026-02-30 00:00:00 +0000 UTC", "2026-12-00T00:00:00Z", "2026-12-32T00:00:00Z",
        "2026-12-02T24:00:00Z", "2026-12-02T23:60:00Z", "2026-12-02T23:59:61Z",
        "2026-12-02T20:59:40+01:60", "2026-12-02 20:59:40 +0099 X", "2026-12-02T20:59:40+24:00",
        "1970-01-01T00:30:00+01:00", "1970-01-01 00:00:00 +0001 +0001",
        # Not the whole value: leading space, Go's monotonic clock suffix.
        " 2026-12-02T20:59:40Z", "2026-12-02 21:59:40.031239582 +0100 CET m=+0.012345",
    )
    # Valid edge cases both twins accept: leap days, a leap second, the epoch.
    EDGE_TIMES = (
        ("leap day 2024", "2024-02-29T12:00:00Z", 1709208000),
        ("leap day 2000 (century divisible by 400)", "2000-02-29T00:00:00Z", 951782400),
        ("leap second", "2016-12-31T23:59:60Z", 1483228800),
        ("the epoch through an offset", "1970-01-01T01:00:00+01:00", 0),
        ("trailing white space", "2026-12-02 21:59:40 +0100 CET \n", 1796245180),
    )

    def test_container_time_epoch_reads_both_runtimes(self):
        for desc, s, want in self.TIME_SAMPLES + self.EDGE_TIMES:
            p = self.shell(f"container_time_epoch '{s}'")
            self.assertEqual((p.returncode, p.stdout), (0, f"{want}\n"), desc)
        for s in self.UNREADABLE_TIMES:
            p = self.shell(f"container_time_epoch '{s}' || echo rc=$?")
            self.assertEqual(p.stdout, "rc=1\n", s)

    def _capacity_parse_started(self):
        # The capacity probe's Python parse_started lives inside a heredoc in
        # agent-dispatch.sh; run that exact source.
        src = (TESTS.parent / "agent-dispatch.sh").read_text()
        start, end = src.index("\n_TS = re.compile"), src.index("\ndef probe_warming")
        ns = {}
        exec("import re\n" + src[start:end], ns)  # noqa: S102 -- our own source
        return ns["parse_started"]

    def test_capacity_parse_started_accepts_what_the_shell_twin_accepts(self):
        parse_started = self._capacity_parse_started()
        for desc, s, want in self.TIME_SAMPLES + self.EDGE_TIMES:
            got = parse_started(s)
            self.assertIsNotNone(got, desc)
            self.assertEqual(int(got), want, desc)
        for s in self.UNREADABLE_TIMES:
            self.assertIsNone(parse_started(s), repr(s))

    def test_no_script_uses_the_docker_only_label_template(self):
        # `ps --format '{{.Label "x"}}'` fails under podman; callers hid the
        # error and saw no containers (pipeline-watch missed review exits).
        # The escaped form inside a double-quoted template counts too.
        root = TESTS.parent.parent
        pattern = re.compile(r'\.Label\s*\\?"')
        hits = []
        for path in list((root / "scripts").rglob("*.sh")) + list((root / "scripts").rglob("*.py")) \
                + list((root / "devcontainer").rglob("*.sh")):
            if "tests" in path.parts:
                continue
            for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{path.relative_to(root)}:{n}")
        self.assertEqual(hits, [])

    def test_no_script_parses_a_container_time_with_date(self):
        # GNU `date -d` rejects podman's time form; container_time_epoch reads
        # both. A `date -d` on a .State.*At / .Created value is the old bug.
        root = TESTS.parent.parent
        hits = []
        for path in list((root / "scripts").rglob("*.sh")) + list((root / "devcontainer").rglob("*.sh")):
            if "tests" in path.parts:
                continue
            for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if re.search(r'\bdate\b[^|;]*\s(-d|--date)\b', line):
                    hits.append(f"{path.relative_to(root)}:{n}")
        self.assertEqual(hits, [])

    def test_shell_and_python_agree_on_the_agent_uid(self):
        p = self.shell('echo "$CFGMS_AGENT_UID $CFGMS_AGENT_GID"')
        self.assertEqual(p.stdout.split(), [str(runtime.AGENT_UID), str(runtime.AGENT_GID)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
