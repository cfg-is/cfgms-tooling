#!/usr/bin/env python3
"""
Tests: scripts/no_story_class.py, the class of a pull request with no story.

auto: only docs/ outside ADRs, product intent and docs/development/.
claude_dir: .claude/ (agents, commands, skills, pipeline config, the
.claude/tooling gitlink) but not the settings files or .claude/hooks/.
approval: the settings files under .claude/ (settings.json,
settings.local.json), .claude/hooks/, ADRs, product intent,
docs/development/. product_code: anything else.

Run: python3 scripts/tests/test-no-story-class.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(SCRIPT_DIR, "..", "no_story_class.py")
spec = importlib.util.spec_from_file_location("no_story_class", PATH)
nsc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nsc)


class Classes(unittest.TestCase):
    def test_auto_paths(self):
        for p in ("docs/a.md", "docs/deployment/x/y.md", "docs/architecture/overview.md"):
            self.assertEqual(nsc.path_class(p), nsc.AUTO, p)

    def test_claude_dir_paths(self):
        for p in (".claude/agents/acceptance-reviewer.md", ".claude/commands/orc.md",
                  ".claude/skills/x/SKILL.md", ".claude/pipeline.yaml", ".claude/tooling/x",
                  ".claude/tooling", ".claude/settings.jsonx", ".claude/my-settings.json",
                  ".claude/settings", ".claude/settings.yaml",
                  # only the top hooks folder is excluded
                  ".claude/skills/x/hooks/h.sh", ".claude/hooksx/h.sh", ".claude/my-hooks/h.sh"):
            self.assertEqual(nsc.path_class(p), nsc.CLAUDE_DIR, p)

    def test_settings_files_stay_approval(self):
        # the permission settings bound what agents may run: a person releases them
        for p in (".claude/settings.json", ".claude/settings.local.json",
                  # look-alikes and any depth under .claude/
                  ".claude/Settings.json", ".claude/SETTINGS.LOCAL.JSON", ".claude/settings.json.",
                  ".claude/settings.json ", ".claude/x/settings.json", ".claude/skills/a/settings.local.json"):
            self.assertEqual(nsc.path_class(p), nsc.APPROVAL, repr(p))

    def test_hooks_folder_stays_approval(self):
        # the hooks run on every tool call under the settings: a person releases them
        for p in (".claude/hooks/block-autonomous-issue-create.sh", ".claude/hooks/x/y.py",
                  ".claude/hooks", ".claude/Hooks/a.sh", ".claude/HOOKS./a.sh", ".claude/hooks /a.sh"):
            self.assertEqual(nsc.path_class(p), nsc.APPROVAL, repr(p))

    def test_approval_paths(self):
        for p in (".claude/settings.json",
                  "docs/architecture/decisions/030-x.md", "docs/product/vision.md",
                  "docs/development/product-planning.md", "docs/development/x/y.md",
                  # look-alikes: no case, trailing dots and spaces cut per segment
                  "docs/Architecture/decisions/x.md", "docs/architecture/DECISIONS./x.md",
                  "docs/product./x", "docs/Product /x.md", "docs/DEVELOPMENT/x.md", "docs/development../x.md"):
            self.assertEqual(nsc.path_class(p), nsc.APPROVAL, p)
        for p in ("docs/product", "docs/productx/a.md", "docs/architecture/decisionsx/a.md"):
            self.assertEqual(nsc.path_class(p), nsc.AUTO, p)

    def test_product_paths(self):
        for p in ("pkg/x.go", "Makefile", "go.mod", ".github/workflows/a.yml", "scripts/x.sh",
                  "CLAUDE.md", "README.md", ".gitmodules", ".claudeX/a", "docs/../Makefile", "./docs/a.md",
                  "Docs/a.md", "/docs/a.md", "docs", ".claude", "docs//a.md", ""):
            self.assertEqual(nsc.path_class(p), nsc.PRODUCT, repr(p))

    def test_the_strictest_class_and_its_first_path(self):
        self.assertEqual(nsc.classify(["docs/b.md", "docs/a.md"]), (nsc.AUTO, "docs/a.md"))
        self.assertEqual(nsc.classify([".claude/tooling", "docs/a.md"]), (nsc.CLAUDE_DIR, ".claude/tooling"))
        self.assertEqual(nsc.classify(["docs/a.md", ".claude/commands/c.md", ".claude/agents/z.md"]),
                         (nsc.CLAUDE_DIR, ".claude/agents/z.md"))
        # one hooks file makes the whole PR approval
        self.assertEqual(nsc.classify([".claude/agents/z.md", ".claude/hooks/h.sh", ".claude/tooling"]),
                         (nsc.APPROVAL, ".claude/hooks/h.sh"))
        # one settings file makes the whole PR approval
        self.assertEqual(nsc.classify(["docs/a.md", ".claude/settings.json", ".claude/agents/z.md"]),
                         (nsc.APPROVAL, ".claude/settings.json"))
        self.assertEqual(nsc.classify([".claude/agents/z.md", "docs/product/v.md"]),
                         (nsc.APPROVAL, "docs/product/v.md"))
        self.assertEqual(nsc.classify([".claude/settings.json", "pkg/x.go"]), (nsc.PRODUCT, "pkg/x.go"))
        self.assertEqual(nsc.classify([]), (None, None))

    def test_command_line(self):
        r = subprocess.run([sys.executable, PATH], input="docs/a.md\ndocs/product/v.md\n",
                           capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "approval docs/product/v.md")
        r = subprocess.run([sys.executable, PATH], input="", capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "unknown")


class Check(unittest.TestCase):
    """`check`: the file rows and the head tree as raw JSON."""

    TREE = '{"truncated": false, "tree": [{"path": ".claude/tooling", "mode": "160000"}]}'

    def run_check(self, count, rows, tree=None):
        lines = [tree or self.TREE] + [json.dumps(r) for r in rows]
        return nsc.check(str(count), lines)

    def row(self, f, old=None, status="modified"):
        return {"filename": f, "previous_filename": old, "status": status}

    def test_classes_and_the_tooling_flag(self):
        self.assertEqual(self.run_check(2, [self.row(".claude/tooling"), self.row("docs/a.md")]),
                         ["claude_dir .claude/tooling", "tooling=yes"])
        self.assertEqual(self.run_check(1, [self.row("docs/a.md")]), ["auto docs/a.md", "tooling=no"])
        self.assertEqual(self.run_check(1, [self.row("docs/new.md", ".claude/agents/x.md", "renamed")]),
                         ["claude_dir .claude/agents/x.md", "tooling=no"])
        # a rename away from a settings file still counts the old name
        self.assertEqual(self.run_check(1, [self.row(".claude/a.json", ".claude/settings.json", "renamed")]),
                         ["approval .claude/settings.json", "tooling=no"])

    def test_fail_closed(self):
        self.assertEqual(self.run_check(2, [self.row("docs/a.md")]), ["unknown"])
        self.assertEqual(self.run_check(0, []), ["unknown"])
        rows = [self.row("docs/f%d.md" % i) for i in range(3000)]
        self.assertEqual(self.run_check(3000, rows), ["unknown"])
        self.assertEqual(self.run_check(1, [self.row("docs/a.md")], '{"truncated": true, "tree": []}'), ["unknown"])
        self.assertEqual(nsc.check("x", ["{}"]), ["unknown"])

    def test_modes_on_raw_names(self):
        name = "docs/a\\b.md"  # a backslash in the name
        tree = json.dumps({"truncated": False, "tree": [{"path": name, "mode": "120000"}]})
        self.assertEqual(self.run_check(1, [self.row(name, status="added")], tree)[0], "bad_mode " + name)
        tab = "docs/a\tb.md"
        tree = json.dumps({"truncated": False, "tree": [{"path": tab, "mode": "160000"}]})
        self.assertEqual(self.run_check(1, [self.row(tab, status="added")], tree)[0], "bad_mode " + tab)
        self.assertEqual(self.run_check(1, [self.row(".claude/tooling")], '{"truncated": false, "tree": []}')[0],
                         "bad_mode .claude/tooling")
        tree = json.dumps({"truncated": False, "tree": [{"path": "docs/a.md", "mode": "120000"}]})
        self.assertEqual(self.run_check(1, [self.row("docs/a.md", status="removed")], tree)[0], "auto docs/a.md")


if __name__ == "__main__":
    unittest.main()
