#!/usr/bin/env python3
"""A fixture for dependabot_gate.py (CFGMS_TEST_DEPENDABOT_FIXTURE): every
GitHub read of one Dependabot PR. The default passes the gate: one verified
Dependabot commit that modifies web/package-lock.json.

  build(**opts) -> dict      (imported by test-dependabot-gate.py)
  dependabot_fixture.py '<JSON object of opts>'   prints the fixture

Options (all optional):
  files          [[path, status], ...]           default [["web/package-lock.json", "modified"]]
  login, uid, utype, head_repo, base_repo, ref   the PR author and branch
  head, base, merge_base                          SHAs
  after_head     the head read after everything (default: head)
  changed_files  the PR's changed_files (default: len(files))
  commits        the commit list (default: one good commit)
  activity       the branch's push history, newest first (default: one
                 branch_creation by dependabot[bot] that put the head there);
                 rows may give "ref": null for the PR's own ref
  n_commits      the PR's commits field (default: len(commits))
  contents       {"head:<path>" | "base:<path>": {"type", "text"}} over the defaults
  errors         reads that fail: "pr", "files", "commits", "activity", "merge_base", "contents", "pr_after"
"""
import json
import sys

HEAD = "d" * 40
BASE = "1" * 40
MERGE_BASE = "4" * 40
GOOD_COMMIT = {"author": {"id": 49699333, "login": "dependabot[bot]"},
               "committer": {"id": 19864447, "login": "web-flow"},
               "commit": {"verification": {"verified": True}}}

DEPENDABOT_ACTOR = {"login": "dependabot[bot]", "id": 49699333, "type": "Bot"}


def event(kind, after, actor=None, before="0" * 40, ts="2026-12-01T20:09:27Z"):
    """One push-history row (the ref is filled in by build)."""
    return {"activity_type": kind, "after": after, "before": before, "ref": None,
            "actor": actor or DEPENDABOT_ACTOR, "timestamp": ts}


LOCK = json.dumps({"name": "web", "lockfileVersion": 3, "packages": {
    "": {"name": "web", "dependencies": {"a": "^1.0.1"}},
    "node_modules/a": {"version": "1.0.1", "resolved": "https://registry.npmjs.org/a/-/a-1.0.1.tgz",
                       "integrity": "sha512-abc"}}})
PKG_BASE = json.dumps({"name": "web", "scripts": {"build": "vite build"},
                       "dependencies": {"a": "^1.0.0"}, "devDependencies": {"b": "~2.0.0"}})
PKG_HEAD = json.dumps({"name": "web", "scripts": {"build": "vite build"},
                       "dependencies": {"a": "^1.0.1"}, "devDependencies": {"b": "~2.0.0"}})
GOMOD_BASE = "module example.com/m\n\ngo 1.22\n\nrequire golang.org/x/text v0.3.0\n"
GOMOD_HEAD = "module example.com/m\n\ngo 1.22\n\nrequire golang.org/x/text v0.3.8\n"


def _defaults(path):
    """(base, head) contents of a manifest that pass the gate."""
    name = path.rsplit("/", 1)[-1]
    if name == "package-lock.json":
        return LOCK, LOCK
    if name == "package.json":
        return PKG_BASE, PKG_HEAD
    if name == "go.mod":
        return GOMOD_BASE, GOMOD_HEAD
    return "x\n", "y\n"


def build(**o):
    files = o.get("files", [["web/package-lock.json", "modified"]])
    head = o.get("head", HEAD)
    base = o.get("base", BASE)
    mb = o.get("merge_base", MERGE_BASE)
    commits = o.get("commits", [GOOD_COMMIT])
    ref = o.get("ref", "dependabot/npm_and_yarn/web/x-1")
    activity = o.get("activity", [event("branch_creation", head)])
    activity = [dict(e, ref=e.get("ref") or f"refs/heads/{ref}") for e in activity]

    def pr(h):
        return {"user": {"login": o.get("login", "dependabot[bot]"), "id": o.get("uid", 49699333),
                         "type": o.get("utype", "Bot")},
                "head": {"repo": {"full_name": o.get("head_repo", "cfg-is/cfgms")},
                         "ref": ref, "sha": h},
                "base": {"repo": {"full_name": o.get("base_repo", "cfg-is/cfgms")}, "sha": base},
                "changed_files": o.get("changed_files", len(files)),
                "commits": o.get("n_commits", len(commits))}

    contents = {}
    for path, _status in files:
        b, h = _defaults(path)
        contents[f"{mb}:{path}"] = {"type": "file", "text": b}
        contents[f"{head}:{path}"] = {"type": "file", "text": h}
    for key, val in (o.get("contents") or {}).items():
        side, path = key.split(":", 1)
        contents[f"{head if side == 'head' else mb}:{path}"] = val
    return {"pr": pr(head), "pr_after": pr(o.get("after_head", head)),
            "files": [{"filename": p, "status": st} for p, st in files],
            "commits": commits, "activity": activity, "merge_base": mb, "contents": contents,
            "errors": list(o.get("errors", []))}


if __name__ == "__main__":
    print(json.dumps(build(**(json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}))))
