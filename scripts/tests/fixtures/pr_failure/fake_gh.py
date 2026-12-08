#!/usr/bin/env python3
"""A stand-in `gh` for test-pr-failure.py: it serves recorded GitHub answers.

Only `gh api <endpoint> [--allow-escape-sequences]` is served. The answer is the
file <folder>/<key>.json (or .log for a job log), where <key> is
endpoint_key(endpoint) and <folder> is the first folder of FAKE_GH_DIR (a list
split on os.pathsep) that has it. No file: "HTTP 404" on stderr and exit 1, as gh does.
Every call is appended, one JSON array per line, to FAKE_GH_LOG when it is set,
so a test can check that the command under test only read.

Recording (how the fixtures were made): with FAKE_GH_RECORD=1 and FAKE_GH_REAL set
to the real gh, a key with no file is fetched with the real gh and saved. Files
already in the folder are served as they are, so a recorded answer can be put in
place first (see README.md in this folder).
"""
import hashlib
import json
import os
import re
import subprocess
import sys


def endpoint_key(endpoint):
    key = re.sub(r"[^A-Za-z0-9]+", "_", endpoint).strip("_")
    if len(key) > 150:
        key = key[:120] + "_" + hashlib.sha1(endpoint.encode()).hexdigest()[:12]
    return key


def main(argv):
    log = os.environ.get("FAKE_GH_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(argv) + "\n")
    if len(argv) < 2 or argv[0] != "api":
        sys.stderr.write("fake gh: only `gh api <endpoint>` is served\n")
        return 2
    endpoint = argv[1]
    is_log = endpoint.endswith("/logs")
    name = endpoint_key(endpoint) + (".log" if is_log else ".json")
    folders = [d for d in os.environ.get("FAKE_GH_DIR", "").split(os.pathsep) if d]
    for folder in folders:
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            with open(path, "rb") as f:
                sys.stdout.buffer.write(f.read())
            return 0
    path = os.path.join(folders[0] if folders else ".", name)
    if os.environ.get("FAKE_GH_RECORD") == "1" and os.environ.get("FAKE_GH_REAL"):
        r = subprocess.run([os.environ["FAKE_GH_REAL"]] + argv, capture_output=True)
        if r.returncode != 0:
            sys.stderr.buffer.write(r.stderr)
            return r.returncode
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "wb") as f:
            f.write(r.stdout)
        sys.stdout.buffer.write(r.stdout)
        return 0
    sys.stderr.write("gh: Not Found (HTTP 404)\n")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
