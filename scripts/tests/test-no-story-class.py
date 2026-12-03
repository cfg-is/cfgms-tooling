#!/usr/bin/env python3
"""
Tests: scripts/no_story_class.py, the class of a pull request with no story.

auto: only docs/ outside ADRs, product intent and docs/development/.
claude_dir: the .claude/tooling gitlink and .md files under .claude/ that
are under no hooks/ folder and whose frontmatter block is the same, byte for
byte, at the base and the head.
approval: anything else under .claude/ (settings files, any hooks/ folder,
scripts, JSON, YAML), a .md whose frontmatter block differs, is unclear or
cannot be read, ADRs, product intent, docs/development/.
product_code: anything else.

Run: python3 scripts/tests/test-no-story-class.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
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


BASE = "1" * 40
HEAD = "2" * 40
MB = "3" * 40
FM = b"---\nname: x\ndescription: d\ntools: Read\nmodel: sonnet\n---\n"


class Check(unittest.TestCase):
    """`check`: the file rows and the head tree as raw JSON; each `.md` file
    under `.claude/` is read in full at the base and the head (here from a
    dict: (path, sha) -> bytes; a missing key is a failed read)."""

    TREE = '{"truncated": false, "tree": [{"path": ".claude/tooling", "mode": "160000"}]}'

    def setUp(self):
        self.files = {}
        self.reads = []

    def fetch(self, path, sha):
        self.reads.append((path, sha))
        return self.files.get((path, sha))

    def put(self, path, base=None, head=None, mb=None):
        """base sets the base tip and, unless mb is given, the merge base."""
        if base is not None:
            self.files[(path, BASE)] = base
            self.files[(path, MB)] = base if mb is None else mb
        if head is not None:
            self.files[(path, HEAD)] = head

    def run_check(self, count, rows, tree=None):
        lines = [tree or self.TREE] + [json.dumps(r) for r in rows]
        return nsc.check(str(count), lines, BASE, HEAD, fetch=self.fetch, merge_base=MB)

    def row(self, f, old=None, status="modified"):
        return {"filename": f, "previous_filename": old, "status": status}

    def cls(self, base, head, f=".claude/agents/x.md", old=None, status="modified"):
        self.put(old or f, base=base)
        self.put(f, head=head)
        return self.run_check(1, [self.row(f, old, status)])[0].split(" ")[0]

    def test_classes_and_the_tooling_flag(self):
        self.assertEqual(self.run_check(2, [self.row(".claude/tooling"), self.row("docs/a.md")]),
                         ["claude_dir .claude/tooling", "tooling=yes"])
        self.assertEqual(self.run_check(1, [self.row("docs/a.md")]), ["auto docs/a.md", "tooling=no"])
        # a rename out of .claude/ of a file with no frontmatter: the old name counts
        self.put(".claude/agents/x.md", base=b"# x\nbody\n")
        self.assertEqual(self.run_check(1, [self.row("docs/new.md", ".claude/agents/x.md", "renamed")]),
                         ["claude_dir .claude/agents/x.md", "tooling=no"])
        # a rename away from a settings file still counts the old name
        self.put(".claude/a.md", head=b"body\n")
        self.assertEqual(self.run_check(1, [self.row(".claude/a.md", ".claude/settings.json", "renamed")]),
                         ["approval .claude/settings.json", "tooling=no"])

    def test_a_body_only_agent_change_is_claude_dir(self):
        self.assertEqual(self.cls(FM + b"old body\ntools: Bash in body text\n", FM + b"new body\n"), nsc.CLAUDE_DIR)
        # read at the base tip, the merge base and the head
        self.assertIn((".claude/agents/x.md", BASE), self.reads)
        self.assertIn((".claude/agents/x.md", MB), self.reads)
        self.assertIn((".claude/agents/x.md", HEAD), self.reads)
        # CRLF frontmatter, unchanged
        crlf = FM.replace(b"\n", b"\r\n")
        self.assertEqual(self.cls(crlf + b"a\r\n", crlf + b"b\r\n"), nsc.CLAUDE_DIR)
        # no frontmatter at all
        self.assertEqual(self.cls(b"# Title\nold\n", b"# Title\nnew\n"), nsc.CLAUDE_DIR)
        # a rename inside .claude/ with the same frontmatter
        self.assertEqual(self.cls(FM + b"a\n", FM + b"a\n", f=".claude/agents/y.md", old=".claude/agents/x.md",
                                  status="renamed"), nsc.CLAUDE_DIR)

    def test_any_frontmatter_byte_change_is_approval(self):
        for head in (FM.replace(b"tools: Read", b"tools: Read, Bash"),
                     FM.replace(b"description: d", b"description: e"),     # the cost: any byte
                     FM.replace(b"model: sonnet\n", b"model: sonnet\nhooks: {}\n"),
                     FM.replace(b"name: x\n", b"name: x\npermissionMode: bypassPermissions\n"),
                     FM.replace(b"\n", b"\r\n", 2)):
            self.assertEqual(self.cls(FM + b"body\n", head + b"body\n"), nsc.APPROVAL, head)

    def test_a_quote_opener_that_swallows_tools_is_approval(self):
        # review probe: `description: "x` opens a quoted scalar that swallows
        # the unchanged `tools: Read` line, closed by `model: sonnet"`
        base = b"---\nname: a\ndescription: x\ntools: Read\nmodel: sonnet\n---\nbody\n"
        head = b"---\nname: a\ndescription: \"x\ntools: Read\nmodel: sonnet\"\n---\nbody\n"
        self.assertEqual(self.cls(base, head), nsc.APPROVAL)

    def test_a_block_scalar_opener_is_approval(self):
        # review probe: `description: |` makes the next indented lines text
        base = b"---\nname: a\ndescription: x\n  tools: Read\n---\nbody\n"
        head = b"---\nname: a\ndescription: |\n  tools: Read\n---\nbody\n"
        self.assertEqual(self.cls(base, head), nsc.APPROVAL)

    def test_an_escaped_quoted_key_is_approval(self):
        # review probe: "\x74ools" is the key `tools` once YAML reads it
        base = b"---\nname: a\n---\nbody\n"
        head = b"---\nname: a\n\"\\x74ools\": Bash\n---\nbody\n"
        self.assertEqual(self.cls(base, head), nsc.APPROVAL)

    def test_a_rename_in_from_docs_has_an_empty_base(self):
        # review probe: a 0-change rename from docs/notes/x.md into .claude/agents/
        self.put(".claude/agents/x.md", head=FM + b"body\n")
        self.put("docs/notes/x.md", base=FM + b"body\n")
        r = self.row(".claude/agents/x.md", "docs/notes/x.md", "renamed")
        self.assertEqual(self.run_check(1, [r])[0], "approval .claude/agents/x.md")
        self.assertNotIn(("docs/notes/x.md", BASE), self.reads)  # the base is empty, not read
        # moved in with no frontmatter: body only
        self.setUp()
        self.put(".claude/agents/x.md", head=b"# x\nbody\n")
        self.assertEqual(self.run_check(1, [r])[0], "claude_dir .claude/agents/x.md")

    def test_frontmatter_not_on_line_1_is_approval(self):
        # review probe: frontmatter that starts on line 2 (a blank or other line first)
        for head in (b"\n---\ntools: Bash\n---\nbody\n", b"# t\n---\ntools: Bash\n---\nbody\n",
                     b"\xef\xbb\xbf---\ntools: Bash\n---\nbody\n", b" \n# t\nbody\n"):
            self.assertEqual(self.cls(b"# t\nbody\n", head), nsc.APPROVAL, head)
        # `---` past the first 4 KiB and the first 50 lines is body text (a rule)
        late = b"# t\n" + b"x" * 80 + b"\n" + (b"y" * 99 + b"\n") * 60 + b"---\nmore\n"
        self.assertGreater(late.index(b"---"), nsc.SCAN_BYTES)
        self.assertEqual(self.cls(late, late + b"y\n"), nsc.CLAUDE_DIR)
        # `---` anywhere in the first 4 KiB with no clean block: unclear
        for head in (b"# t\nbody\n---\nmore\n", b"# t\nsee a---b\n", b"# t\n" + b"x\n" * 60 + b"---\n"):
            self.assertEqual(self.cls(b"# t\nbody\n", head), nsc.APPROVAL, head)

    def test_loose_openers_and_closers_are_approval(self):
        # review probe fm3.py: Claude Code cuts a BOM, opens on `---` with
        # trailing spaces or tabs, and closes on the first `---`, even mid-line
        evil = b"--- \nname: evil\ntools: Bash, Read\npermissionMode: bypassPermissions\n--- \nbody\n"
        self.assertIsNone(nsc.frontmatter_block(evil))
        self.assertEqual(self.cls(None, evil, f=".claude/agents/evil.md", status="added"), nsc.APPROVAL)
        tab = b"---\t\nname: evil\ntools: Bash\nz: ---\nbody\n"     # mid-line close
        self.assertIsNone(nsc.frontmatter_block(tab))
        self.setUp()
        self.assertEqual(self.cls(None, tab, f=".claude/agents/evil2.md", status="added"), nsc.APPROVAL)
        for head in (b"  ---\ntools: Bash\n---\nbody\n",       # leading spaces
                     b"\t---\ntools: Bash\n---\nbody\n",
                     b"\n\n---\ntools: Bash\n---\nbody\n",       # leading blank lines
                     b"\xef\xbb\xbf  ---\ntools: Bash\n---\n",   # BOM then spaces
                     b"---  \r\ntools: Bash\r\n---\r\n",          # trailing spaces, CRLF
                     b"----\ntools: Bash\n----\nbody\n"):          # four dashes
            self.assertIsNone(nsc.frontmatter_block(head), head)
            self.setUp()
            self.assertEqual(self.cls(b"# t\nbody\n", head), nsc.APPROVAL, head)
        # leading whitespace longer than the 4 KiB scan, on line 1: still unclear
        far = b" " * (nsc.SCAN_BYTES + 100) + b"---\ntools: Bash\n--- \nbody\n"
        self.assertIsNone(nsc.frontmatter_block(far))
        # a BOM start is unclear even with no `---` at all
        self.assertIsNone(nsc.frontmatter_block(b"\xef\xbb\xbf# t\nbody\n"))
        # a modified file whose open and close both carry a trailing space
        self.setUp()
        self.assertEqual(self.cls(b"--- \nname: a\ntools: Read\n--- \nbody\n",
                                  b"--- \nname: a\ntools: Bash\n--- \nbody\n"), nsc.APPROVAL)

    def test_the_merge_base_is_compared_too(self):
        # the head matches the base tip but not the merge base: approval
        self.put(".claude/agents/x.md", base=FM + b"a\n", mb=FM.replace(b"tools: Read", b"tools: Bash") + b"a\n",
                 head=FM + b"b\n")
        self.assertEqual(self.run_check(1, [self.row(".claude/agents/x.md")])[0], "approval .claude/agents/x.md")
        # the head matches the merge base but not the base tip: approval
        self.setUp()
        self.put(".claude/agents/x.md", base=FM.replace(b"tools: Read", b"tools: Bash") + b"a\n", mb=FM + b"a\n",
                 head=FM + b"b\n")
        self.assertEqual(self.run_check(1, [self.row(".claude/agents/x.md")])[0], "approval .claude/agents/x.md")
        # no merge base, or one that is not a sha, or one that cannot be read: approval
        self.setUp()
        self.put(".claude/agents/x.md", base=FM, head=FM)
        lines = [self.TREE, json.dumps(self.row(".claude/agents/x.md"))]
        self.assertEqual(nsc.check("1", lines, BASE, HEAD, fetch=self.fetch)[0], "approval .claude/agents/x.md")
        self.assertEqual(nsc.check("1", lines, BASE, HEAD, fetch=self.fetch, merge_base="4" * 40)[0],
                         "approval .claude/agents/x.md")
        self.assertEqual(nsc.check("1", lines, BASE, HEAD, fetch=self.fetch, merge_base=MB)[0],
                         "claude_dir .claude/agents/x.md")
        # a block that never closes
        self.assertEqual(self.cls(b"---\nname: a\n", b"---\nname: a\nbody\n"), nsc.APPROVAL)

    def test_a_new_agent_file_is_approval_when_it_has_frontmatter(self):
        self.assertEqual(self.cls(None, FM + b"body\n", f=".claude/agents/new.md", status="added"), nsc.APPROVAL)
        self.assertNotIn((".claude/agents/new.md", BASE), self.reads)
        self.setUp()
        self.assertEqual(self.cls(None, b"# notes\n", f=".claude/agents/new.md", status="added"), nsc.CLAUDE_DIR)

    def test_a_deleted_md_with_frontmatter_is_approval(self):
        self.put(".claude/agents/x.md", base=FM + b"body\n")
        self.assertEqual(self.run_check(1, [self.row(".claude/agents/x.md", status="removed")])[0],
                         "approval .claude/agents/x.md")
        self.setUp()
        self.put(".claude/agents/x.md", base=b"# x\n")
        self.assertEqual(self.run_check(1, [self.row(".claude/agents/x.md", status="removed")])[0],
                         "claude_dir .claude/agents/x.md")

    def test_a_read_that_fails_is_approval(self):
        self.assertEqual(self.cls(FM, None), nsc.APPROVAL)
        self.setUp()
        self.assertEqual(self.cls(None, FM), nsc.APPROVAL)
        # no base or head commit given
        self.put(".claude/agents/x.md", base=FM, head=FM)
        lines = [self.TREE, json.dumps(self.row(".claude/agents/x.md"))]
        self.assertEqual(nsc.check("1", lines)[0], "approval .claude/agents/x.md")
        self.assertEqual(nsc.check("1", lines, "", HEAD, fetch=self.fetch, merge_base=MB)[0],
                         "approval .claude/agents/x.md")
        # more .md files than it reads: approval, even when each would pass
        rows = [self.row(".claude/agents/f%d.md" % i) for i in range(nsc.MAX_MD_READS + 1)]
        for r in rows:
            self.put(r["filename"], base=FM + b"a\n", head=FM + b"b\n")
        self.assertEqual(self.run_check(len(rows) - 1, rows[:-1])[0].split(" ")[0], nsc.CLAUDE_DIR)
        self.assertEqual(self.run_check(len(rows), rows)[0].split(" ")[0], nsc.APPROVAL)
        # the frontmatter rule upgrades only: a product path stays product_code
        self.assertEqual(nsc.classify(["pkg/x.go", ".claude/a.md"], {".claude/a.md"}), (nsc.PRODUCT, "pkg/x.go"))

    def test_gh_fetch(self):
        # a stand-in gh on PATH: prints its arguments, so no network is used
        with tempfile.TemporaryDirectory() as d:
            gh = os.path.join(d, "gh")
            with open(gh, "w") as fh:
                fh.write('#!/usr/bin/env bash\nprintf "%s|" "$@"\n')
            os.chmod(gh, 0o700)
            old = os.environ.get("PATH", "")
            os.environ["PATH"] = d + os.pathsep + old
            try:
                out = nsc.gh_fetch(".claude/agents/a b.md", HEAD)
                self.assertEqual(out.decode(), "api|-H|Accept: application/vnd.github.raw|"
                                 "repos/cfg-is/cfgms/contents/.claude/agents/a%20b.md?ref=" + HEAD + "|")
                # a ref that is not a commit sha is never asked for
                for ref in ("main", "", None, HEAD[:39], HEAD + "0", "../x"):
                    self.assertIsNone(nsc.gh_fetch(".claude/agents/x.md", ref), ref)
                with open(gh, "w") as fh:
                    fh.write("#!/usr/bin/env bash\nexit 1\n")
                self.assertIsNone(nsc.gh_fetch(".claude/agents/x.md", HEAD))
            finally:
                os.environ["PATH"] = old

    def test_a_skill_script_file_is_approval(self):
        self.assertEqual(self.run_check(1, [self.row(".claude/skills/a/run.sh", status="added")])[0],
                         "approval .claude/skills/a/run.sh")
        self.assertEqual(self.run_check(1, [self.row(".claude/skills/a/hooks/b.sh", status="added")])[0],
                         "approval .claude/skills/a/hooks/b.sh")
        self.assertEqual(self.reads, [])  # paths alone decide these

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


class Dependency(unittest.TestCase):
    """dependency: every path is a go.mod, go.sum, package.json or
    package-lock.json outside docs/ and .claude/ (the author rule is checked
    by review-pr and enqueue, not here)."""

    def test_manifest_only_is_dependency(self):
        self.assertEqual(nsc.classify(["web/package-lock.json"]), (nsc.DEPENDENCY, "web/package-lock.json"))
        self.assertEqual(nsc.classify(["go.sum", "go.mod", "web/package.json"]), (nsc.DEPENDENCY, "go.mod"))

    def test_a_manifest_next_to_any_other_path_is_product_code(self):
        self.assertEqual(nsc.classify(["go.mod", "pkg/x.go"]), (nsc.PRODUCT, "go.mod"))
        self.assertEqual(nsc.classify(["go.sum", ".github/workflows/ci.yml"]), (nsc.PRODUCT, ".github/workflows/ci.yml"))
        self.assertEqual(nsc.classify(["go.mod", "docs/a.md"]), (nsc.PRODUCT, "go.mod"))
        self.assertEqual(nsc.classify(["go.mod", ".claude/agents/x.md"]), (nsc.PRODUCT, "go.mod"))

    def test_look_alikes_are_not_manifests(self):
        for p in ("go.mod.bak", "web/package-lock.json.orig", "Go.mod", "x/go.sum/y", "/go.mod", "../go.mod"):
            self.assertEqual(nsc.classify([p])[0], nsc.PRODUCT, p)
        # under docs/ or .claude/ the path keeps that tree's class
        self.assertEqual(nsc.classify(["docs/package.json"])[0], nsc.AUTO)
        self.assertEqual(nsc.classify([".claude/package.json"])[0], nsc.APPROVAL)

    def test_check_counts_the_old_name_of_a_rename(self):
        tree = '{"truncated": false, "tree": [{"path": ".claude/tooling", "mode": "160000"}]}'
        row = json.dumps({"filename": "go.mod", "previous_filename": "pkg/x.go", "status": "renamed"})
        self.assertEqual(nsc.check("1", [tree, row], fetch=lambda p, s: None)[0], "product_code go.mod")
        row = json.dumps({"filename": "web/package-lock.json", "previous_filename": None, "status": "modified"})
        self.assertEqual(nsc.check("1", [tree, row], fetch=lambda p, s: None),
                         ["dependency web/package-lock.json", "tooling=no"])

    def test_command_line(self):
        r = subprocess.run([sys.executable, PATH], input="go.mod\ngo.sum\n", capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "dependency go.mod")


if __name__ == "__main__":
    unittest.main()
