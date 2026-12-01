#!/usr/bin/env python3
"""
Tests: scripts/no_story_class.py, the class of a pull request with no story.

auto: only docs/ outside ADRs, product intent and docs/development/.
claude_dir: the .claude/tooling gitlink and .md files under .claude/ that
are under no hooks/ folder and whose frontmatter change sets no guarded key.
approval: anything else under .claude/ (settings files, any hooks/ folder,
scripts, JSON, YAML), a .md whose frontmatter change sets a guarded key or
whose patch cannot be read, ADRs, product intent, docs/development/.
product_code: anything else.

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
                  ".claude/skills/x/SKILL.md", ".claude/tooling", ".claude/a.MD", ".claude/a.md.",
                  ".claude/hooksx/h.md", ".claude/my-hooks/h.md", ".claude/skills/x/hooks.md"):
            self.assertEqual(nsc.path_class(p), nsc.CLAUDE_DIR, p)

    def test_non_md_files_under_claude_are_approval(self):
        # scripts, JSON, YAML, executables: code and config an agent runs
        for p in (".claude/pipeline.yaml", ".claude/tooling/x", ".claude/settings.jsonx",
                  ".claude/my-settings.json", ".claude/settings", ".claude/settings.yaml",
                  ".claude/skills/a/hooks/b.sh", ".claude/skills/a/run.py", ".claude/skills/a/tool",
                  ".claude/hooksx/h.sh", ".claude/agents/x.md.sh", ".claude/agents/x.mdx"):
            self.assertEqual(nsc.path_class(p), nsc.APPROVAL, p)

    def test_md_under_a_hooks_folder_at_any_depth_is_approval(self):
        for p in (".claude/hooks/a.md", ".claude/skills/a/hooks/b.md", ".claude/x/y/Hooks./z.md",
                  ".claude/x/HOOKS /z.md"):
            self.assertEqual(nsc.path_class(p), nsc.APPROVAL, repr(p))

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

    BODY_PATCH = "@@ -1,5 +1,5 @@\n ---\n name: x\n ---\n-old body\n+new body\n tools: in body text"

    def row(self, f, old=None, status="modified", patch=None, changes=None):
        r = {"filename": f, "previous_filename": old, "status": status}
        if f.endswith(".md") or (old or "").endswith(".md"):
            r["patch"] = self.BODY_PATCH if patch is None else patch
        if changes is not None:
            r["changes"] = changes
        return r

    def cls(self, patch, f=".claude/agents/x.md", **kw):
        return self.run_check(1, [self.row(f, patch=patch, **kw)])[0].split(" ")[0]

    def test_classes_and_the_tooling_flag(self):
        self.assertEqual(self.run_check(2, [self.row(".claude/tooling"), self.row("docs/a.md")]),
                         ["claude_dir .claude/tooling", "tooling=yes"])
        self.assertEqual(self.run_check(1, [self.row("docs/a.md")]), ["auto docs/a.md", "tooling=no"])
        self.assertEqual(self.run_check(1, [self.row("docs/new.md", ".claude/agents/x.md", "renamed")]),
                         ["claude_dir .claude/agents/x.md", "tooling=no"])
        # a rename away from a settings file still counts the old name
        self.assertEqual(self.run_check(1, [self.row(".claude/a.md", ".claude/settings.json", "renamed")]),
                         ["approval .claude/settings.json", "tooling=no"])

    def test_frontmatter_hooks_added_is_approval(self):
        patch = "@@ -1,3 +1,5 @@\n ---\n name: x\n+hooks:\n+  PreToolUse: []\n ---"
        self.assertEqual(self.cls(patch), nsc.APPROVAL)

    def test_frontmatter_permission_mode_change_is_approval(self):
        patch = "@@ -1,4 +1,4 @@\n ---\n name: x\n-permissionMode: default\n+permissionMode: bypassPermissions\n ---"
        self.assertEqual(self.cls(patch), nsc.APPROVAL)

    def test_frontmatter_allowed_tools_change_is_approval(self):
        patch = "@@ -1,4 +1,4 @@\n ---\n name: x\n-allowed-tools: Read\n+allowed-tools: Read, Bash\n ---"
        self.assertEqual(self.cls(patch, f=".claude/commands/c.md"), nsc.APPROVAL)
        # quoted key, other case
        patch = "@@ -1,3 +1,4 @@\n ---\n name: x\n+\"AllowedTools\": [Bash]\n ---"
        self.assertEqual(self.cls(patch), nsc.APPROVAL)

    def test_frontmatter_tools_change_is_approval(self):
        patch = "@@ -1,4 +1,4 @@\n ---\n name: x\n-tools: Read, Grep\n+tools: Read, Grep, Bash\n ---"
        self.assertEqual(self.cls(patch), nsc.APPROVAL)
        # a list item under tools: the key line itself is not changed
        patch = "@@ -2,4 +2,5 @@\n name: x\n tools:\n   - Read\n+  - Bash\n ---"
        self.assertEqual(self.cls(patch), nsc.APPROVAL)
        # every guarded key, removed
        for k in nsc.GUARDED_KEYS:
            patch = "@@ -1,4 +1,3 @@\n ---\n name: x\n-%s: x\n ---" % k
            self.assertEqual(self.cls(patch), nsc.APPROVAL, k)

    def test_a_skill_script_file_is_approval(self):
        self.assertEqual(self.run_check(1, [self.row(".claude/skills/a/run.sh", status="added")])[0],
                         "approval .claude/skills/a/run.sh")
        self.assertEqual(self.run_check(1, [self.row(".claude/skills/a/hooks/b.sh", status="added")])[0],
                         "approval .claude/skills/a/hooks/b.sh")

    def test_a_body_only_agent_change_is_claude_dir(self):
        self.assertEqual(self.cls(self.BODY_PATCH), nsc.CLAUDE_DIR)
        # a hunk far below a frontmatter whose close is in view
        patch = "@@ -1,3 +1,3 @@\n ---\n-name: x\n+name: y\n ---\n@@ -40,3 +40,3 @@\n a\n-tools: b\n+tools: c"
        self.assertEqual(self.cls(patch), nsc.CLAUDE_DIR)
        # a file with no frontmatter at all
        patch = "@@ -1,2 +1,2 @@\n # Title\n-tools: a\n+tools: b"
        self.assertEqual(self.cls(patch), nsc.CLAUDE_DIR)
        # a non-guarded frontmatter key
        patch = "@@ -1,4 +1,4 @@\n ---\n-description: a\n+description: b\n model: x\n ---"
        self.assertEqual(self.cls(patch), nsc.CLAUDE_DIR)

    def test_frontmatter_fails_closed(self):
        # a hunk whose place in the file is not known and that looks like a guarded key
        self.assertEqual(self.cls("@@ -40,3 +40,3 @@\n a\n-tools: b\n+tools: c"), nsc.APPROVAL)
        # a continuation line whose key is not in view
        self.assertEqual(self.cls("@@ -40,2 +40,3 @@\n   - Read\n+  - Bash\n x"), nsc.APPROVAL)
        # a delimiter added or removed where the frontmatter may be
        self.assertEqual(self.cls("@@ -1,3 +1,2 @@\n ---\n-name: x\n----"), nsc.APPROVAL)
        self.assertEqual(self.cls("@@ -1,2 +1,3 @@\n+---\n name: x\n body"), nsc.APPROVAL)
        # YAML forms this check does not follow
        self.assertEqual(self.cls("@@ -1,3 +1,4 @@\n ---\n name: x\n+<<: *base\n ---"), nsc.APPROVAL)
        self.assertEqual(self.cls("@@ -1,3 +1,4 @@\n ---\n name: x\n+? hooks\n ---"), nsc.APPROVAL)
        # no patch (GitHub leaves it out for a large diff), an empty one, or one that cannot be read
        r = {"filename": ".claude/agents/x.md", "previous_filename": None, "status": "modified"}
        self.assertEqual(self.run_check(1, [r])[0], "approval .claude/agents/x.md")
        for bad in ("", "not a diff", "+tools: x", 5):
            r["patch"] = bad
            self.assertEqual(self.run_check(1, [r])[0], "approval .claude/agents/x.md", repr(bad))
        # a pure rename with 0 changes has no patch and changes no content
        r = {"filename": ".claude/agents/y.md", "previous_filename": ".claude/agents/x.md",
             "status": "renamed", "changes": 0}
        self.assertEqual(self.run_check(1, [r])[0], "claude_dir .claude/agents/x.md")
        r["changes"] = 3
        self.assertEqual(self.run_check(1, [r])[0], "approval .claude/agents/x.md")
        # the frontmatter rule upgrades only: a product path stays product_code
        self.assertEqual(nsc.classify(["pkg/x.go", ".claude/a.md"], {".claude/a.md"}), (nsc.PRODUCT, "pkg/x.go"))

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
