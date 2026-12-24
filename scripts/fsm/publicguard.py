"""
publicguard: the check of what a private run publishes.

A run that builds a private item (fsm/workkey.py) publishes through plain
public pull requests: no public text may name the item, its weakness or
the attack. The supervisor runs this check on every text it would write to
GitHub, and on the added lines of every snapshot, before anything leaves the
host. A hit REFUSES: nothing is rewritten, and nothing is published. The
term of a hit goes only to the owner's rejected.md; the run's state and the
host log get the kind and a place with no file path (Hit.to_dict); no
public text ever names the term.

What is checked, by kind of text:

  prose  (PR title and body, round comment, commit message, slice subject
          and claim, changed file paths split at `/ . _ -`, and the prose
          parts of added lines: comments of every form the file type has,
          string literals, test names, block comments and docstrings over
          several lines, Markdown and text files, and the whole line of a
          file type with no rule here)
         every rule below.
  code   (every added line as it is)
         the rules marked [code] only: a deny word is a normal word in code.

  Each run of consecutive added lines of a file is checked again as one
  text (its prose parts joined, and its lines joined), so a term, a phrase
  or a copy that wraps over two lines is found too.

  item_id   [code] the item's ID (`PVTI_...`), any case.
  number    [code] the run's internal number (workkey), as a digit run of
                   its own; so also `epic-<N>` and the internal run id.
  marker    [code] `<!-- private-security-draft -->`, `<!-- owner-flow -->`,
                   `<!-- owner-followup -->`, and the bare word
                   `private-security-draft`.
  item_term [code] a term of the item's own `## Do not publish` section (one
                   term per list line), as a run of words.
  body_copy [code] any run of BODY_GRAM words of the item's body (with at
                   least CONTENT_MIN words that are not common words).
  title_copy       any run of TITLE_GRAM words of the item's title (with at
                   least TITLE_CONTENT_MIN words that are not common words).
  deny_word        a word or phrase of DENY_WORDS, DENY_STEMS or DENY_PHRASES.

Words: the text is split at camelCase and snake_case borders and at every
character that is not a letter or a digit, and is compared in lower case. A
token that looks like a path or a file name (it has `/`, or a `.` between
letters) is dropped first, in the item and in the checked text alike, so a
list of the same files in the item and in a claim is no copy.

What this check cannot catch (the prompts say it too): a paraphrase; the
diff itself (the code shows the fix); a test that shows the attack by its
steps; output of the tests in CI logs; timing; text written to GitHub by
anything but the supervisor; text that is already public.

The guard data of a run is built once, at PREPARE, from the item, and kept
in the run directory (FILE_NAME, mode 0600). The title and body grams are
kept as hashes. The supervisor reads the file at every check, so a private
run whose guard file is gone or unreadable at publish publishes nothing
(GuardUnavailable). The names of the judge verdicts in the run's private
epic folder are item terms too (verdict_terms), read at every check.

A diff with a NUL byte or bytes that are not UTF-8 is refused
(decode_diff): such a file is not text the check could read.

Deny-list exceptions are exact phrases (DENY_EXCEPTIONS, and the make
target `lint-log-injection` and the rule name `log-injection`). Only the
words of the phrase are taken out; another deny word in the same text
still hits.
"""

import hashlib
import itertools
import json
import os
import re
from dataclasses import dataclass

FILE_NAME = "public-guard.json"
VERSION = 1
BODY_GRAM = 8
TITLE_GRAM = 4
CONTENT_MIN = 3
TITLE_CONTENT_MIN = 3
#: The most bytes of one diff the check reads; a larger diff is refused.
DIFF_CAP = 32 * 1024 * 1024

MARKER_RE = re.compile(
    r"<!--\s*(?:private-security-draft|owner-flow|owner-followup)\s*-->|private-security-draft",
    re.I)

#: Whole words (after the split into words).
DENY_WORDS = frozenset("""
attack attacks attacker attackers attacked attacking
cve rce xss ssrf xxe idor
forge forged forgery forging
malicious weakness weaknesses loophole loopholes
zeroday 0day backdoor backdoors
injection injections securityfix securityfixes crosstenant
""".split())
#: Word starts.
DENY_STEMS = ("vulnerab", "exploit", "spoof", "hijack", "exfiltrat", "impersonat",
              "unauthori", "unauthentic", "leak", "escalat", "tamper", "takeover", "bypass")
#: Runs of words.
DENY_PHRASES = tuple(tuple(p.split()) for p in (
    "security fix", "security fixes", "security hole", "security holes", "security bug",
    "security bugs", "security flaw", "security flaws", "security issue", "security issues",
    "security advisory", "security patch", "security problem",
    "privilege escalation", "escalate privileges", "escalation of privilege",
    "sql injection", "command injection", "code injection", "log injection",
    "header injection", "template injection", "shell injection",
    "path traversal", "directory traversal", "denial of service",
    "information disclosure", "data leak", "secret leak", "token leak", "credential leak",
    "private item", "private draft", "private fix", "private security",
    "zero day", "proof of concept", "account takeover", "session takeover",
    "auth bypass", "authentication bypass",
    "authorization bypass", "authz bypass", "authn bypass", "cross site scripting",
    "request forgery", "race to bypass", "timing attack", "replay attack",
    "cross tenant",
))
#: Exact phrases that are plainly harmless. Their words are taken out of
#: the text before the deny check, and only those words: any other deny
#: word of the same text still hits.
DENY_EXCEPTIONS = tuple(tuple(p.split()) for p in (
    "dependency injection", "dependency injections", "goroutine leak", "goroutine leaks",
    "memory leak", "memory leaks",
))
#: The make target and the rule name (`lint-log-injection`, `log-injection`)
#: as written, with their hyphens.
_RAW_EXCEPTION = re.compile(r"(?<![A-Za-z0-9_-])(?:lint-)?log-injection(?![A-Za-z0-9_-])", re.I)

#: Common words: a gram made of these is no copy.
STOPWORDS = frozenset("""
a an and are as at be been but by can could do does done each else for from had has
have he her his how i if in into is it its may me more most must my no not now of on
once one only or other our out over same she should so some such than that the their
them then there these they this those through to too two under up us use used uses
very was we were what when where which while who why will with would you your all any
also new add adds added change changes changed file files test tests code line lines
make makes made run runs get gets set sets see now just like via per after before
""".split())

_CAMEL1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_PATHLIKE = re.compile(r"\S*/\S*|\S*[A-Za-z0-9_]\.[A-Za-z][A-Za-z0-9_]*\S*")
_NONWORD = re.compile(r"[^a-z0-9]+")
#: A possessive `'s` (also with a typographic apostrophe) is not a word.
_POSSESSIVE = re.compile(r"(?<=[A-Za-z])['\u2019]s\b")
_DIGITS = re.compile(r"[0-9]+")


class GuardUnavailable(RuntimeError):
    """The guard data of a private run cannot be read: publish nothing."""


@dataclass(frozen=True)
class Hit:
    where: str
    kind: str
    term: str       # private: rejected.md and the host only

    def private_line(self):
        return f"{self.where}: {self.kind} ({self.term})"

    def to_dict(self):
        """For the run's state: the kind and the place, never the term. The
        place has no file path (a path can hold the term): `path`, `file
        line <n>`, `file lines <a>-<b>`, or the name of the text."""
        return {"where": safe_where(self.where), "kind": self.kind}


_WHERE_LINES = re.compile(r" (lines? [0-9]+(?:-[0-9]+)?)$")


def safe_where(where):
    """`where` without a file path (see Hit.to_dict)."""
    w = where or ""
    if w.startswith("path "):
        return "path"
    m = _WHERE_LINES.search(w)
    if m:
        return "file " + m.group(1)
    return w if w in TEXT_PLACES else "text"


#: The names of the texts that check_texts is given (fsm/epic.py).
TEXT_PLACES = frozenset((
    "subject", "claim", "pull request title", "pull request body", "round comment",
    "commit message", "branch"))


# --- words ------------------------------------------------------------------------
def words(text):
    """The lower-case words of `text`, path-like tokens dropped."""
    text = _PATHLIKE.sub(" ", _POSSESSIVE.sub("", text or ""))
    text = _CAMEL2.sub(r"\1 \2", _CAMEL1.sub(r"\1 \2", text))
    return [w for w in _NONWORD.split(text.lower()) if w]


def _content(w):
    return len(w) >= 3 and w not in STOPWORDS and not w.isdigit()


def _hash(gram):
    return hashlib.sha256(" ".join(gram).encode()).hexdigest()[:16]


def _grams(ws, size, content_min):
    for i in range(len(ws) - size + 1):
        g = ws[i:i + size]
        if sum(1 for w in g if _content(w)) >= content_min:
            yield g


def _has_run(ws, run):
    n = len(run)
    if not n:
        return False
    first = run[0]
    for i in range(len(ws) - n + 1):
        if ws[i] == first and ws[i:i + n] == list(run):
            return True
    return False


def do_not_publish_terms(body):
    """The terms of the body's `## Do not publish` section: one per list
    line (or per plain line), as word runs."""
    terms, inside = [], False
    for line in (body or "").split("\n"):
        s = line.strip()
        if s.startswith("#"):
            inside = bool(re.fullmatch(r"#+\s*do not publish\s*", s, re.I))
            continue
        if not inside or not s:
            continue
        s = re.sub(r"^([-*+]|\d+[.)])\s+", "", s).strip().strip("`").strip()
        ws = _words_keep_paths(s)
        if ws:
            terms.append(ws)
    return terms


#: The most verdict files read for their names.
VERDICT_NAMES_CAP = 500
_VERDICT_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-")


def verdict_terms(memory_dir, number):
    """The judge verdict file names of the run's private epic folder
    (`areas/<area>/epics/<number>/verdicts/<date>-<slug>.md`, judge.md) as
    word runs: a slug says what was decided, so a text that names it is
    refused. A slug of one word is left out (too common). A folder that
    cannot be read gives no terms."""
    out = []
    try:
        areas = os.path.join(str(memory_dir), "areas")
        for area in sorted(os.listdir(areas)):
            vdir = os.path.join(areas, area, "epics", str(int(number)), "verdicts")
            if not os.path.isdir(vdir):
                continue
            for name in sorted(os.listdir(vdir)):
                if len(out) >= VERDICT_NAMES_CAP:
                    return out
                stem = _VERDICT_DATE.sub("", os.path.splitext(name)[0])
                ws = _words_keep_paths(stem)
                if len(ws) >= 2 and ws not in out:
                    out.append(ws)
    except (OSError, TypeError, ValueError):
        return out
    return out


def _words_keep_paths(text):
    text = _POSSESSIVE.sub("", text)
    text = _CAMEL2.sub(r"\1 \2", _CAMEL1.sub(r"\1 \2", text))
    return [w for w in _NONWORD.split(text.lower()) if w]


# --- the guard ----------------------------------------------------------------------
class Guard:
    def __init__(self, data):
        if not isinstance(data, dict) or data.get("version") != VERSION:
            raise GuardUnavailable("unknown guard data")
        try:
            self.item_id = str(data["item_id"])
            self.number = int(data["number"])
            self.title_grams = set(data["title_grams"])
            self.body_grams = set(data["body_grams"])
            self.terms = [list(t) for t in data["terms"]]
        except (KeyError, TypeError, ValueError) as exc:
            raise GuardUnavailable(f"guard data: {type(exc).__name__}")
        if not self.item_id.startswith("PVTI_") or self.number <= 0:
            raise GuardUnavailable("guard data without item id or number")
        self._number_re = re.compile(rf"(?<![0-9]){self.number}(?![0-9])")

    @staticmethod
    def build(item_id, number, title, body):
        """The guard data of a run, from the item. Raises ValueError for an
        item ID or number that is not usable."""
        if not isinstance(item_id, str) or not item_id.startswith("PVTI_"):
            raise ValueError("no item id")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise ValueError("no number")
        clean = _HTML_COMMENT.sub(" ", body or "")
        bw = words(clean)
        tw = words(title or "")
        return {
            "version": VERSION, "item_id": item_id, "number": number,
            "title_grams": sorted({_hash(g) for g in _grams(tw, TITLE_GRAM, TITLE_CONTENT_MIN)}),
            "body_grams": sorted({_hash(g) for g in _grams(bw, BODY_GRAM, CONTENT_MIN)}),
            "terms": do_not_publish_terms(body),
        }

    def with_terms(self, extra):
        """A copy of this guard with more item terms (word runs)."""
        g = Guard.__new__(Guard)
        g.__dict__.update(self.__dict__)
        g.terms = self.terms + [list(t) for t in extra or [] if t]
        return g

    # -- storage
    @staticmethod
    def write(run_dir, data):
        path = os.path.join(str(run_dir), FILE_NAME)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, sort_keys=True)
        os.replace(tmp, path)
        return path

    @classmethod
    def load(cls, run_dir):
        path = os.path.join(str(run_dir), FILE_NAME)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd) as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise GuardUnavailable(f"{FILE_NAME}: {type(exc).__name__}")
        return cls(data)

    # -- checks
    def _code_hits(self, where, raw, ws, tw):
        """ws: the words with path-like tokens dropped (for the body grams);
        tw: every word, paths split too (for the item's terms)."""
        hits = []
        if self.item_id.lower() in raw.lower():
            hits.append(Hit(where, "item_id", self.item_id))
        if self._number_re.search(raw):
            hits.append(Hit(where, "number", str(self.number)))
        m = MARKER_RE.search(raw)
        if m:
            hits.append(Hit(where, "marker", m.group(0)))
        for t in self.terms:
            if _has_run(tw, t):
                hits.append(Hit(where, "item_term", " ".join(t)))
        for g in itertools.chain(_grams(ws, BODY_GRAM, CONTENT_MIN), _grams(tw, BODY_GRAM, CONTENT_MIN)):
            if _hash(g) in self.body_grams:
                hits.append(Hit(where, "body_copy", " ".join(g)))
                break
        return hits

    def check_code(self, where, text):
        raw = text or ""
        return self._code_hits(where, raw, words(raw), _words_keep_paths(raw))

    def check_prose(self, where, text):
        raw = text or ""
        ws, tw = words(raw), _words_keep_paths(raw)
        hits = self._code_hits(where, raw, ws, tw)
        for g in itertools.chain(_grams(ws, TITLE_GRAM, TITLE_CONTENT_MIN), _grams(tw, TITLE_GRAM, TITLE_CONTENT_MIN)):
            if _hash(g) in self.title_grams:
                hits.append(Hit(where, "title_copy", " ".join(g)))
                break
        hits += deny_hits(where, raw)
        return hits

    def check_texts(self, texts):
        """{where: prose text} -> [Hit]."""
        out = []
        for where, text in texts.items():
            out += self.check_prose(where, text)
        return out

    def check_diff(self, diff_text):
        """The added lines of a unified diff (git diff -U0): the path of each
        changed file (split at `/ . _ -`) and the prose parts of its added
        lines as prose, every added line as code, and each run of
        consecutive added lines again as one text."""
        out = []
        for path, lines in added_lines(diff_text):
            out += self.check_prose(f"path {path}", _PATH_SPLIT.sub(" ", path))
            parts_of = prose_parts(path, lines)
            seen_run = set()
            for run in _runs(lines):
                for ln, text in run:
                    where = f"{path} line {ln}"
                    hits = self.check_code(where, text)
                    seen = {(h.kind, h.term) for h in hits}
                    for part in parts_of[ln]:
                        for h in self.check_prose(where, part):
                            if (h.kind, h.term) not in seen:
                                seen.add((h.kind, h.term))
                                hits.append(h)
                    seen_run |= seen
                    out += hits
                if len(run) < 2:
                    continue
                where = f"{path} lines {run[0][0]}-{run[-1][0]}"
                joined = self.check_code(where, " ".join(t for _ln, t in run))
                joined += self.check_prose(where, " ".join(
                    p for ln, _t in run for p in parts_of[ln]))
                for h in joined:
                    if (h.kind, h.term) not in seen_run:
                        seen_run.add((h.kind, h.term))
                        out.append(h)
        return out


def deny_words(raw):
    """The words of `raw` for the deny check: every word, paths split too,
    with the words of DENY_EXCEPTIONS (and the hyphenated make target)
    taken out. A taken-out run leaves a break, so no deny phrase is made
    across it."""
    ws = _words_keep_paths(_RAW_EXCEPTION.sub(" ", raw or ""))
    out, i = [], 0
    while i < len(ws):
        for e in DENY_EXCEPTIONS:
            if ws[i:i + len(e)] == list(e):
                out.append("")
                i += len(e)
                break
        else:
            out.append(ws[i])
            i += 1
    return out


def deny_hits(where, raw):
    hits = []
    ws = deny_words(raw)
    for w in ws:
        if w in DENY_WORDS or any(w.startswith(s) for s in DENY_STEMS):
            hits.append(Hit(where, "deny_word", w))
            break
    for p in DENY_PHRASES:
        if _has_run(ws, p):
            hits.append(Hit(where, "deny_word", " ".join(p)))
            break
    return hits


# --- diffs ----------------------------------------------------------------------------
#: The options of the one `git diff` whose output parse_diff reads. Every
#: setting a repository config or a `.gitattributes` file could change is
#: fixed here: no colour, no external diff, no textconv, binary files as
#: text, no rename or copy detection (a rename is a deletion and an added
#: file, so its new path is checked), fixed `a/` `b/` prefixes, the whole
#: tree, no context, submodules as `Subproject commit` lines.
DIFF_CONFIG = ("-c", "core.quotePath=false", "-c", "diff.noprefix=false",
               "-c", "diff.mnemonicPrefix=false", "-c", "diff.suppressBlankEmpty=false",
               "-c", "diff.relative=false", "-c", "diff.external=", "-c", "color.diff=false")
DIFF_OPTIONS = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--text",
                "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", "--no-relative",
                "--submodule=short", "--ignore-submodules=none", "--full-index", "-U0")

_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?")
_EXT_HEADER = ("old mode ", "new mode ", "deleted file mode ", "new file mode ", "index ",
               "similarity index ", "dissimilarity index ", "rename from ", "rename to ",
               "copy from ", "copy to ")
_C_ESC = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


class DiffUnreadable(GuardUnavailable):
    """The diff text is not what parse_diff can read in full: refuse."""


def _unquote(q):
    """A C-quoted git path ("..." with \\ooo and \\n escapes) -> str."""
    if len(q) < 2 or q[0] != '"' or q[-1] != '"':
        raise DiffUnreadable("a path is not quoted as git quotes it")
    out, i, body = bytearray(), 0, q[1:-1]
    while i < len(body):
        c = body[i]
        if c != "\\":
            out += c.encode("utf-8")
            i += 1
            continue
        nxt = body[i + 1:i + 2]
        if nxt in _C_ESC:
            out.append(_C_ESC[nxt])
            i += 2
        elif len(body) >= i + 4 and all(ch in "01234567" for ch in body[i + 1:i + 4]):
            out.append(int(body[i + 1:i + 4], 8))
            i += 4
        else:
            raise DiffUnreadable("a quoted path has an unknown escape")
    return out.decode("utf-8", "replace")


def _header_path(rest):
    """`a/P b/P` (or both quoted) of a `diff --git` line -> P. Without
    renames both sides are the same path, so a path with spaces splits in
    exactly one way."""
    if rest.startswith('"'):
        m = re.fullmatch(r'("(?:[^"\\]|\\.)*") ("(?:[^"\\]|\\.)*"|b/.*)', rest)
        if not m:
            raise DiffUnreadable("a file header is not readable")
        a = _unquote(m.group(1))
        b = _unquote(m.group(2)) if m.group(2).startswith('"') else m.group(2)
    elif rest.endswith('"'):
        m = re.fullmatch(r'(a/.*?) ("(?:[^"\\]|\\.)*")', rest)
        if not m:
            raise DiffUnreadable("a file header is not readable")
        a, b = m.group(1), _unquote(m.group(2))
    else:
        if (len(rest) - 5) % 2 or len(rest) < 7:
            raise DiffUnreadable("a file header is not readable")
        half = (len(rest) - 5) // 2
        a, b = rest[:2 + half], rest[2 + half + 1:]
        if rest[2 + half] != " ":
            raise DiffUnreadable("a file header is not readable")
    if not (a.startswith("a/") and b.startswith("b/")) or a[2:] != b[2:] or not a[2:]:
        raise DiffUnreadable("a file header names two paths")
    return b[2:]


def _side_path(line, prefix):
    """The path of a `--- ` or `+++ ` line, None for /dev/null. Git adds a
    tab after a path that has a space."""
    p = line[4:]
    if p == "/dev/null":
        return None
    if p.endswith("\t") and " " in p:
        p = p[:-1]
    if p.startswith('"'):
        p = _unquote(p)
    if not p.startswith(prefix):
        raise DiffUnreadable("a file line has no path prefix")
    return p[len(prefix):]


def parse_diff(diff_text):
    """[(path, deleted, [(line number, text)])] of the output of
    `git DIFF_CONFIG DIFF_OPTIONS`, every file in it, added lines only.

    Lines are split on "\\n" only: a form feed or a line separator inside
    an added line is text of that line. Hunk lines are counted from their
    `@@ -a,b +c,d @@` header, so an added line that starts with `++ ` or
    `-- ` is content, never a file header. A line that fits nowhere, a hunk
    that ends early, a binary patch: DiffUnreadable (the caller refuses)."""
    if not isinstance(diff_text, str):
        raise DiffUnreadable("no diff text")
    lines = diff_text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    files, cur = [], None
    old_left = new_left = 0
    ln = 0
    stage = "start"          # start | header | minus | plus | hunk
    nonl_ok = False
    for line in lines:
        if old_left or new_left:
            tag = line[:1]
            if tag == "+" and new_left:
                cur[2].append((ln, line[1:]))
                ln += 1
                new_left -= 1
            elif tag == "-" and old_left:
                old_left -= 1
            elif tag == " " and old_left and new_left:
                ln += 1
                old_left -= 1
                new_left -= 1
            elif tag == "\\":
                pass
            else:
                raise DiffUnreadable("a hunk line does not fit its header")
            nonl_ok = not (old_left or new_left)
            continue
        if line.startswith("\\ ") and nonl_ok:
            nonl_ok = False
            continue
        nonl_ok = False
        if line.startswith("diff --git "):
            if stage == "minus":
                raise DiffUnreadable("a file has no +++ line")
            cur = [_header_path(line[len("diff --git "):]), False, []]
            files.append(cur)
            stage = "header"
            continue
        if stage == "header" and line.startswith(_EXT_HEADER):
            if line.startswith("deleted file mode "):
                cur[1] = True
            if line.startswith(("rename ", "copy ", "similarity ", "dissimilarity ")):
                raise DiffUnreadable("a rename or copy in a diff with no renames")
            continue
        if stage == "header" and line.startswith("--- "):
            _side_path(line, "a/")
            stage = "minus"
            continue
        if stage == "minus" and line.startswith("+++ "):
            path = _side_path(line, "b/")
            if path is None:
                if not cur[1]:
                    raise DiffUnreadable("a file goes to /dev/null with no deletion header")
            elif path != cur[0]:
                raise DiffUnreadable("a file line names another path")
            stage = "plus"
            continue
        if stage in ("plus", "hunk"):
            m = _HUNK.fullmatch(line)
            if m:
                old_left = int(m.group(1)) if m.group(1) is not None else 1
                ln = int(m.group(2))
                new_left = int(m.group(3)) if m.group(3) is not None else 1
                stage = "hunk"
                continue
        raise DiffUnreadable("a diff line fits no part of a diff")
    if old_left or new_left or stage == "minus":
        raise DiffUnreadable("the diff ends inside a file")
    return [(path, deleted, added) for path, deleted, added in files]


def decode_diff(raw):
    """The text of a diff read as bytes. A NUL or bytes that are not UTF-8
    refuse (DiffUnreadable): the check could not read that file as the
    text GitHub shows."""
    if not isinstance(raw, (bytes, bytearray)):
        raise DiffUnreadable("no diff bytes")
    if b"\x00" in raw:
        raise DiffUnreadable("an added file holds a NUL byte")
    try:
        return bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        raise DiffUnreadable("an added file is not valid UTF-8")


def added_lines(diff_text):
    """[(path, [(line number, text)])] of every file that is not deleted."""
    return [(path, added) for path, deleted, added in parse_diff(diff_text) if not deleted]


_C_LIKE = {".go", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".java", ".c", ".h", ".cc",
           ".cpp", ".hpp", ".rs", ".proto", ".swift", ".kt", ".cs", ".scss", ".css"}
_HASH_LIKE = {".py", ".sh", ".bash", ".zsh", ".yaml", ".yml", ".toml", ".rb", ".pl", ".ps1",
              ".psm1", ".mk", ".cfg", ".conf", ".ini", ".tf", ".hcl", ".env"}
_HASH_NAMES = {"makefile", "dockerfile", "containerfile", "gnumakefile"}
_SQL = {".sql"}
#: Prose as a whole: text files, and markup (comments, attribute values and
#: text between tags are all read on GitHub), and data (JSON values).
_PROSE_EXT = {".md", ".txt", ".rst", ".adoc", ".html", ".htm", ".xml", ".svg", ".vue",
              ".json", ".csv"}
_PATH_SPLIT = re.compile(r"[/._-]+")
#: A string literal: "...", '...' or `...` (no line end inside).
_STRING = re.compile(r'"((?:[^"\\\n]|\\.)*)"|\'((?:[^\'\\\n]|\\.)*)\'|`([^`\n]*)`')

_GO_TEST = re.compile(r"\bfunc\s+(?:\([^)]*\)\s*)?((?:Test|Benchmark|Fuzz|Example)\w*)")
_PY_TEST = re.compile(r"\bdef\s+(test\w*)")
_JS_TEST = re.compile(r"\b(?:it|test|describe|context)(?:\.\w+)?\(\s*(['\"`])(.*?)\1")
_SUBTEST = re.compile(r"\.Run\(\s*\"((?:[^\"\\]|\\.)*)\"")


def _runs(lines):
    """The runs of consecutive line numbers of [(line number, text)]."""
    runs, cur = [], []
    for ln, text in lines:
        if cur and ln != cur[-1][0] + 1:
            runs.append(cur)
            cur = []
        cur.append((ln, text))
    if cur:
        runs.append(cur)
    return runs


def _kind(path):
    base = os.path.basename(path).lower()
    ext = os.path.splitext(base)[1]
    if ext in _PROSE_EXT:
        return "prose"
    if ext in _C_LIKE:
        return "c"
    if ext in _SQL:
        return "sql"
    if ext in _HASH_LIKE or base in _HASH_NAMES or base.startswith("dockerfile"):
        return "py" if ext == ".py" else "hash"
    return "prose"          # a file type with no rule here: the whole line


def prose_parts(path, lines):
    """{line number: [prose parts]} of the added lines of `path`. A block
    comment (`/* */`) or a Python docstring that goes over several lines
    is read in each run of consecutive lines, so a line inside it with no
    comment sign of its own is prose too."""
    kind = _kind(path)
    out = {}
    for run in _runs(lines):
        block = None               # the closing sign of an open block
        for ln, text in run:
            if kind == "prose":
                out[ln] = [text]
                continue
            parts, rest = [], text
            if block is not None:
                k = rest.find(block)
                if k < 0:
                    out[ln] = [rest]
                    continue
                parts.append(rest[:k])
                rest, block = rest[k + len(block):], None
            parts += _line_parts(kind, rest)
            block = _opens_block(kind, rest)
            out[ln] = parts
    return out


def _opens_block(kind, text):
    """The closing sign when `text` opens a block that it does not close."""
    signs = {"c": [("/*", "*/")], "sql": [("/*", "*/")],
             "py": [('"""', '"""'), ("'''", "'''")]}.get(kind, [])
    for open_, close in signs:
        i = text.rfind(open_)
        if i < 0:
            continue
        if open_ == close:
            if text.count(open_) % 2 == 1:
                return close
        elif text.find(close, i + len(open_)) < 0:
            return close
    return None


def _strings(text):
    return [next(g for g in m.groups() if g is not None) for m in _STRING.finditer(text)]


def _line_parts(kind, text):
    if kind == "c":
        return _c_prose(text)
    if kind == "sql":
        parts = _strings(text)
        i = text.find("--")
        if i >= 0:
            parts.append(text[i + 2:])
        j = text.find("/*")
        if j >= 0:
            parts.append(text[j + 2:])
        return parts
    return _hash_prose(text)


def _c_prose(text):
    parts = [m.group(1) for m in _GO_TEST.finditer(text)]
    parts += [m.group(2) for m in _JS_TEST.finditer(text)]
    parts += [m.group(1) for m in _SUBTEST.finditer(text)]
    parts += _strings(text)
    s = text.strip()
    if s.startswith("*") or s.startswith("/*"):
        parts.append(s)
    else:
        i = _line_comment(text)
        if i >= 0:
            parts.append(text[i + 2:])
        j = text.find("/*")
        if j >= 0:
            parts.append(text[j + 2:])
    return parts


def _line_comment(text):
    """Index of a `//` that starts a comment (not the `//` of a URL)."""
    i = text.find("//")
    while i >= 0:
        if i == 0 or text[i - 1] != ":":
            return i
        i = text.find("//", i + 2)
    return -1


def _hash_prose(text):
    parts = [m.group(1) for m in _PY_TEST.finditer(text)]
    parts += _strings(text)
    if text.count('"""') or text.count("'''"):
        parts.append(text)          # a docstring line
    i = text.find("#")
    if i >= 0 and not text[i:].startswith("#!"):
        parts.append(text[i + 1:])
    return parts
