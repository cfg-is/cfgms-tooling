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
epic folder are item terms too (verdict_terms), read at every check, in
prose only (not in code lines).

Every file of a diff is read (file_lines): a file with a UTF-16 byte order
mark as UTF-16; a file git takes as binary (a NUL and no mark) by its path
and its printable runs of 12 or more characters that hold a space; text that
is not UTF-8 as Latin-1. A diff that parse_diff cannot read raises
DiffUnreadable with the file's path. In lock files (is_lock_file) the hash
values are taken out first: an owner cannot reword a hash. All other text
of a lock file is checked.

A string over several lines is prose in every line: Go raw strings and
template literals (backticks), shell heredocs, block comments, Python
docstrings. With the base of the diff (BaseFiles), the block state comes
from the whole new file, read from the tree the diff goes to, so a changed
line inside a block that opened before the hunk is prose; a new file that
cannot be read, or is not plain UTF-8, makes every added line of it prose.
Without it, a run of added lines can start inside a block: until the run
shows its first block sign, a sign that may close a block makes the lines
before it prose (fail closed).

Dependency files (the lock files, go.mod, package.json): every line is
prose, and its deny check reads it without its package names, URLs and
versions (dependency_text): an owner cannot reword a package name. The
rest of the line (comments, descriptions, scripts) is checked; every other
rule reads the full line.

Deny-list exceptions are exact forms (DENY_EXCEPTIONS; RAW_EXCEPTIONS: the
make target `lint-log-injection`, the rule name `log-injection`, a string
literal that is exactly "unauthorized", and `401 Unauthorized`). Only the
exact form is taken out; another deny word in the same text still hits. An
exception that the item's own title or body uses (exceptions_in) is off in
its run, its singular and plural together: such a phrase can name the
item's weakness. The guard data keeps
only the ids (`off_exceptions`), not the text.

Names that are public already (check_diff with a BaseFiles of the diff's
exact base): a deny word does not count in the path of a file that exists
in the base, nor in a prose part that stands verbatim (at word borders) in
the base text of the same file (the old path of a renamed file). The owner
cannot reword such a name. This is for the deny words only: item ids,
markers, item terms, verdict names and copies always count. In a run of
lines, a deny term counts unless it is inside a public part, so a phrase
made across an old and a new part still hits. A base read that fails
counts the hit.
"""

import hashlib
import itertools
import json
import os
import re
from dataclasses import dataclass

FILE_NAME = "public-guard.json"
VERSION = 2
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
#: Exceptions written as they stand: (id, the form, what in the item text
#: switches it off). The make target and the rule name (`lint-log-injection`,
#: `log-injection`); and fixed API texts a changed line may have to keep: a
#: string literal that is exactly "unauthorized" (any case, any quote), and
#: the HTTP status text `401 Unauthorized`. Code names such as
#: http.StatusUnauthorized are code, not prose, and do not hit at all.
RAW_EXCEPTIONS = (
    ("log-injection",
     re.compile(r"(?<![A-Za-z0-9_-])(?:lint-)?log-injection(?![A-Za-z0-9_-])", re.I),
     re.compile(r"log[\s_-]*injection", re.I)),
    ("unauthorized-literal",
     re.compile(r"""(?<![A-Za-z0-9_])(["'`])unauthorized\1""", re.I),
     re.compile(r"unauthori", re.I)),
    ("401-unauthorized",
     re.compile(r"(?<![0-9])401\s+unauthorized\b", re.I),
     re.compile(r"unauthori", re.I)),
)
#: The id of every exception (DENY_EXCEPTIONS by their words).
EXCEPTION_IDS = frozenset([" ".join(e) for e in DENY_EXCEPTIONS] + [r[0] for r in RAW_EXCEPTIONS])


def exceptions_in(text):
    """The ids of the exceptions that the item's own text uses: such a
    phrase can name the item's weakness, so its run does not apply it."""
    ws = _words_keep_paths(text or "")
    groups = {_exception_group(e) for e in DENY_EXCEPTIONS if _has_run(ws, e)}
    # the singular and the plural of one phrase are one exception
    out = {" ".join(e) for e in DENY_EXCEPTIONS if _exception_group(e) in groups}
    out |= {name for name, _rx, trigger in RAW_EXCEPTIONS if trigger.search(text or "")}
    return sorted(out)


def _exception_group(e):
    """The phrase with its last word in the singular ("memory leaks" ->
    "memory leak")."""
    words = list(e)
    if words and words[-1].endswith("s"):
        words[-1] = words[-1][:-1]
    return " ".join(words)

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
        if self.kind == OLD_BEHAVIOUR:
            return (f"{self.where}: the text tells what the code did before ({self.term}); "
                    "say only what the code does now")
        return f"{self.where}: {self.kind} ({self.term})"

    def to_dict(self):
        """For the run's state: the kind and the place, never the term. The
        place has no file path (a path can hold the term): `path`, `file
        line <n>`, `file lines <a>-<b>`, or the name of the text."""
        return {"where": safe_where(self.where), "kind": self.kind}


#: The kind of a hit of OLD_BEHAVIOUR_PHRASES.
OLD_BEHAVIOUR = "old_behaviour"

#: A second net for the added comment, doc and string lines of a private run.
#: The first net compares words with the item; it cannot judge meaning, and a
#: line that says what the code did before, or what is still open, tells a
#: reader about the weakness without one word of the item. A short list: the
#: phrases that mean "the old code was different". "used to" is a hit unless
#: it follows a form of "be" ("is used to sign").
OLD_BEHAVIOUR_PHRASES = (
    ("until now", re.compile(r"\buntil now\b", re.I)),
    ("previously", re.compile(r"\bpreviously\b", re.I)),
    ("before this change", re.compile(r"\bbefore this change\b", re.I)),
    ("used to", re.compile(r"(?<!\bis )(?<!\bare )(?<!\bbe )(?<!\bwas )(?<!\bwere )"
                           r"(?<!\bbeen )(?<!\bbeing )\bused to\b", re.I)),
    ("not in this slice", re.compile(r"\bnot in this slice\b", re.I)),
)


def old_behaviour_hits(where, text):
    """[Hit] for each phrase of OLD_BEHAVIOUR_PHRASES in `text`."""
    return [Hit(where, OLD_BEHAVIOUR, name) for name, rx in OLD_BEHAVIOUR_PHRASES if rx.search(text)]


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
            self.off = frozenset(data["off_exceptions"])
        except (KeyError, TypeError, ValueError) as exc:
            raise GuardUnavailable(f"guard data: {type(exc).__name__}")
        if not self.item_id.startswith("PVTI_") or self.number <= 0:
            raise GuardUnavailable("guard data without item id or number")
        if not self.off <= EXCEPTION_IDS:
            raise GuardUnavailable("guard data with an unknown exception id")
        #: item terms checked in prose only (verdict_terms)
        self.prose_terms = []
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
            "off_exceptions": exceptions_in(f"{title or ''}\n{body or ''}"),
        }

    def with_terms(self, extra):
        """A copy of this guard with more item terms (word runs) that are
        checked in prose only (titles, bodies, claims, comments, strings,
        names), not in code lines."""
        g = Guard.__new__(Guard)
        g.__dict__.update(self.__dict__)
        g.prose_terms = self.prose_terms + [list(t) for t in extra or [] if t]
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

    def check_prose(self, where, text, deny=True, deny_skip=frozenset(), deny_text=None):
        """All rules. deny=False: no deny-word check (text that is already
        public); deny_skip: deny words and phrases that do not count;
        deny_text: the text the deny check reads instead of `text` (a
        dependency line with its package names, URLs and versions taken
        out). Every other rule reads `text`."""
        raw = text or ""
        ws, tw = words(raw), _words_keep_paths(raw)
        hits = self._code_hits(where, raw, ws, tw)
        for t in self.prose_terms:
            if _has_run(tw, t):
                hits.append(Hit(where, "item_term", " ".join(t)))
        for g in itertools.chain(_grams(ws, TITLE_GRAM, TITLE_CONTENT_MIN), _grams(tw, TITLE_GRAM, TITLE_CONTENT_MIN)):
            if _hash(g) in self.title_grams:
                hits.append(Hit(where, "title_copy", " ".join(g)))
                break
        if deny:
            hits += deny_hits(where, raw if deny_text is None else deny_text, self.off, deny_skip)
        return hits

    def check_texts(self, texts):
        """{where: prose text} -> [Hit]."""
        out = []
        for where, text in texts.items():
            out += self.check_prose(where, text)
        return out

    def check_diff(self, diff_text, base=None):
        """The added lines of a unified diff (git diff -U0): the path of each
        changed file (split at `/ . _ -`) and the prose parts of its added
        lines as prose, every added line as code, and each run of
        consecutive added lines again as one text.

        base (BaseFiles): the base of the diff. A deny word does not count
        in the path of a file that exists in the base, nor in a prose part
        that stands verbatim in the base version of the same file (the old
        path of a renamed file): those names are public already, and the
        owner cannot reword them. Only the deny words: the item's own
        terms, ids, markers and copies always count. A base that cannot be
        read counts every hit."""
        out = []
        for path, lines in added_lines(diff_text):
            path = _shown(path)
            out += self.check_prose(f"path {path}", _PATH_SPLIT.sub(" ", path),
                                    deny=not (base is not None and base.has(path)))
            public = base.public_test(path) if base is not None else (lambda _part: False)
            decoded, binary = file_lines(lines)
            plain = decoded is lines            # UTF-8 text, as git shows it
            lines = decoded
            dep = is_dependency_file(path)
            if is_lock_file(path):
                lines = [(ln, _LOCK_HASH.sub(" ", t)) for ln, t in lines]
            if binary or dep:
                scans = prose_scans(path, lines, kind="prose")
            elif base is not None:
                scans = self._whole_file_scans(base, path, lines, plain)
            else:
                scans = prose_scans(path, lines)
            parts_of = union_parts(scans)
            if not (binary or dep or is_lock_file(path)):
                # prose that is new (not verbatim in the base) must say what
                # the code does now (OLD_BEHAVIOUR_PHRASES)
                for ln, _t in lines:
                    for part in parts_of.get(ln, []):
                        if not public(part):
                            out += old_behaviour_hits(f"{path} line {ln}", part)
            # the deny check of a dependency line reads it without its
            # package names, URLs and versions (the owner cannot reword them)
            deny_of = ({ln: [dependency_text(path, t)] for ln, t in lines} if dep else None)
            seen_run = set()
            for run in _runs(lines):
                old_terms = set()       # deny terms inside public parts of the run
                for ln, text in run:
                    where = f"{path} line {ln}"
                    hits = self.check_code(where, text)
                    seen = {(h.kind, h.term) for h in hits}
                    for k, part in enumerate(parts_of[ln]):
                        old = public(part)
                        dtext = deny_of[ln][k] if deny_of else None
                        if old:
                            old_terms |= deny_terms(part if dtext is None else dtext, self.off)
                        for h in self.check_prose(where, part, deny=not old, deny_text=dtext):
                            if (h.kind, h.term) not in seen:
                                seen.add((h.kind, h.term))
                                hits.append(h)
                    seen_run |= seen
                    out += hits
                if len(run) < 2:
                    continue
                where = f"{path} lines {run[0][0]}-{run[-1][0]}"
                joined = self.check_code(where, " ".join(t for _ln, t in run))
                # a deny term found only inside public parts does not count;
                # one made across a public and a new part does. Each scan is
                # joined on its own too: in the union, a part that only the
                # other scan finds can stand between the end of one line and
                # the start of the next, and break a phrase that spans them
                deny_text = (" ".join(p for ln, _t in run for p in deny_of[ln])
                             if deny_of else None)
                for text in dict.fromkeys(" ".join(p for ln, _t in run for p in m[ln])
                                          for m in (parts_of, *scans)):
                    joined += self.check_prose(where, text, deny_skip=frozenset(old_terms),
                                               deny_text=deny_text)
                for h in joined:
                    if (h.kind, h.term) not in seen_run:
                        seen_run.add((h.kind, h.term))
                        out.append(h)
        return out

    @staticmethod
    def _whole_file_scans(base, path, lines, plain):
        """The prose_scans maps of the added lines, with the block state of the
        whole new file: a changed line inside a string or comment that
        opened before the hunk is read as prose. The new file is read from
        the tree the diff is checked against. A file that cannot be read,
        is not plain UTF-8, or does not hold the added lines as the diff
        shows them: every added line is prose (closed)."""
        all_prose = [{ln: [t] for ln, t in lines}]
        if not plain:
            return all_prose
        text = base.new_text(path)
        if text is None:
            return all_prose
        flines = text.split("\n")
        if flines and flines[-1] == "":
            flines.pop()
        if is_lock_file(path):
            flines = [_LOCK_HASH.sub(" ", t) for t in flines]
        if any(ln < 1 or ln > len(flines) or flines[ln - 1] != t for ln, t in lines):
            return all_prose
        full = prose_scans(path, list(enumerate(flines, 1)), known_start=True)
        return [{ln: m[ln] for ln, _t in lines} for m in full]


def deny_words(raw, off=frozenset()):
    """The words of `raw` for the deny check: every word, paths split too,
    with the words of DENY_EXCEPTIONS and RAW_EXCEPTIONS taken out, except
    the ids in `off`. A taken-out run leaves a break, so no deny phrase is
    made across it."""
    text = raw or ""
    for name, rx, _trigger in RAW_EXCEPTIONS:
        if name not in off:
            text = rx.sub(" ", text)
    ws = _words_keep_paths(text)
    out, i = [], 0
    while i < len(ws):
        for e in DENY_EXCEPTIONS:
            if " ".join(e) not in off and ws[i:i + len(e)] == list(e):
                out.append("")
                i += len(e)
                break
        else:
            out.append(ws[i])
            i += 1
    return out


def _deny_word(w):
    return w in DENY_WORDS or any(w.startswith(s) for s in DENY_STEMS)


def deny_terms(raw, off=frozenset()):
    """Every deny word and deny phrase in `raw`."""
    ws = deny_words(raw, off)
    out = {w for w in ws if _deny_word(w)}
    out |= {" ".join(p) for p in DENY_PHRASES if _has_run(ws, p)}
    return out


def deny_hits(where, raw, off=frozenset(), skip=frozenset()):
    hits = []
    ws = deny_words(raw, off)
    for w in ws:
        if _deny_word(w) and w not in skip:
            hits.append(Hit(where, "deny_word", w))
            break
    for p in DENY_PHRASES:
        if " ".join(p) not in skip and _has_run(ws, p):
            hits.append(Hit(where, "deny_word", " ".join(p)))
            break
    return hits


class BaseFiles:
    """The base tree of a diff, read through git: which paths exist in it,
    and the base text of a file (the old path for a renamed file). Every
    read that fails, or a file larger than DIFF_CAP, reads as "not there",
    so the hit counts (closed)."""

    def __init__(self, run_git, base_tree, tree):
        """run_git(*args) -> CompletedProcess with bytes stdout (no raise
        for an exit code; it may raise for a host error)."""
        self._git = run_git
        self._base = base_tree
        self._tree = tree
        self._texts = {}
        self._has = {}
        self.renames = {}
        try:
            proc = run_git(*DIFF_CONFIG, "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                           "-M", "--name-status", "-z", base_tree, tree, "--")
            if proc.returncode == 0:
                self.renames = parse_renames(proc.stdout)
        except Exception:                                   # noqa: BLE001 - closed
            self.renames = {}

    def _call(self, *args):
        try:
            return self._git(*args)
        except Exception:                                   # noqa: BLE001 - closed
            return None

    def has(self, path):
        """True when `path` is a file of the base tree."""
        if "\ufffd" in path:
            return False
        if path not in self._has:
            proc = self._call("cat-file", "-t", f"{self._base}:{path}")
            self._has[path] = (proc is not None and proc.returncode == 0
                               and proc.stdout.strip() == b"blob")
        return self._has[path]

    def new_text(self, path):
        """The text of `path` in the tree the diff goes to, or None."""
        if "\ufffd" in path:
            return None
        proc = self._call("cat-file", "blob", f"{self._tree}:{path}")
        if proc is None or proc.returncode != 0 or len(proc.stdout) > DIFF_CAP:
            return None
        try:
            return proc.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def text(self, path):
        """The base text of `path` (or of the path it was renamed from), or None."""
        src = self.renames.get(path, path)
        if src not in self._texts:
            t = None
            if "\ufffd" not in src and self.has(src):
                proc = self._call("cat-file", "blob", f"{self._base}:{src}")
                if proc is not None and proc.returncode == 0 and len(proc.stdout) <= DIFF_CAP:
                    t = proc.stdout.decode("utf-8", "surrogateescape")
            self._texts[src] = t
        return self._texts[src]

    def public_test(self, path):
        """A test: is this prose part verbatim in the base text of `path`
        (as a whole, not inside a longer word)?"""
        def public(part):
            part = (part or "").strip()
            if not part:
                return False
            text = self.text(path)
            if text is None:
                return False
            rx = (r"(?<![A-Za-z0-9_])" if re.match(r"\w", part) else "") + re.escape(part) + \
                (r"(?![A-Za-z0-9_])" if re.search(r"\w$", part) else "")
            return re.search(rx, text) is not None
        return public


def parse_renames(raw):
    """{new path: old path} of `git diff -M --name-status -z` output."""
    fields = bytes(raw).split(b"\0")
    out, i = {}, 0
    while i < len(fields) and fields[i]:
        status = fields[i].decode("ascii", "replace")
        if status[:1] in ("R", "C") and i + 2 < len(fields):
            if status[:1] == "R":
                old = fields[i + 1].decode("utf-8", "surrogateescape")
                new = fields[i + 2].decode("utf-8", "surrogateescape")
                out[_shown(new)] = _shown(old)
            i += 3
        else:
            i += 2
    return out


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
    """The diff text is not what parse_diff can read in full: refuse. `path`
    is the file it was in, when known (for rejected.md only)."""

    def __init__(self, msg, path=""):
        super().__init__(msg)
        self.path = path


def _unquote(q):
    """A C-quoted git path ("..." with \\ooo and \\n escapes) -> str."""
    if len(q) < 2 or q[0] != '"' or q[-1] != '"':
        raise DiffUnreadable("a path is not quoted as git quotes it")
    out, i, body = bytearray(), 0, q[1:-1]
    while i < len(body):
        c = body[i]
        if c != "\\":
            out += c.encode("utf-8", "surrogateescape")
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
    state = {"path": ""}
    try:
        return _parse_diff(diff_text, state)
    except DiffUnreadable as exc:
        if not exc.path:
            exc.path = _shown(state["path"])
        raise


def _parse_diff(diff_text, state):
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
            state["path"] = cur[0]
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
    """The text of a diff read as bytes, as UTF-8 with every byte kept
    (surrogateescape): the lines of a file that is not UTF-8 are decoded
    again by file_lines, file by file."""
    if not isinstance(raw, (bytes, bytearray)):
        raise DiffUnreadable("no diff bytes")
    return bytes(raw).decode("utf-8", "surrogateescape")


def _shown(text):
    """`text` with bytes that are not UTF-8 shown as U+FFFD."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


_BOMS = (b"\xff\xfe", b"\xfe\xff")
_ASCII_RUN = re.compile(rb"[\x20-\x7e]{12,}")
_U16LE_RUN = re.compile(rb"(?:[\x20-\x7e]\x00){12,}")
_U16BE_RUN = re.compile(rb"(?:\x00[\x20-\x7e]){12,}")


def file_lines(lines):
    """(lines, binary) for the added lines of one file, decoded:
    - a NUL and a UTF-16 byte order mark: the file decoded as UTF-16;
    - a NUL and no mark (git takes it as binary): its printable runs of 12
      or more characters (ASCII, or UTF-16 of either order) that hold a
      space, as prose (binary=True);
    - bytes that are not UTF-8: each line as Latin-1;
    - else the lines as they are."""
    if not lines:
        return lines, False
    raw = "\n".join(t for _ln, t in lines).encode("utf-8", "surrogateescape")
    first = lines[0][0]
    if b"\x00" in raw:
        if raw[:2] in _BOMS:
            try:
                text = raw.decode("utf-16")
                return [(first + i, t) for i, t in enumerate(text.split("\n"))], False
            except UnicodeDecodeError:
                pass
        runs = [m.group(0).decode("ascii") for m in _ASCII_RUN.finditer(raw)]
        runs += [m.group(0).decode("utf-16-le") for m in _U16LE_RUN.finditer(raw)]
        runs += [m.group(0).decode("utf-16-be") for m in _U16BE_RUN.finditer(raw)]
        return [(first + i, r) for i, r in enumerate(x for x in runs if " " in x)], True
    try:
        raw.decode("utf-8")
        return lines, False
    except UnicodeDecodeError:
        return [(ln, t.encode("utf-8", "surrogateescape").decode("latin-1"))
                for ln, t in lines], False


#: Lock files: their hash values are taken out before the check (an owner
#: cannot reword a hash); every other text in them is checked.
_LOCK_NAMES = {"go.sum", "go.work.sum", "package-lock.json", "npm-shrinkwrap.json",
               "yarn.lock", "pnpm-lock.yaml"}
_LOCK_HASH = re.compile(r"\bh1:[A-Za-z0-9+/]+=*"
                        r"|\b(?:sha1|sha256|sha384|sha512)[-:][A-Za-z0-9+/]+=*"
                        r"|(?<![A-Za-z0-9])[0-9a-fA-F]{32,}(?![A-Za-z0-9])")


def is_lock_file(path):
    base = os.path.basename(path).lower()
    return base in _LOCK_NAMES or base.endswith(".lock")


#: Files whose lines name dependencies: the lock files, go.mod, package.json.
_DEP_NAMES = {"go.mod", "go.work", "package.json"}
_GO_DEP = {"go.mod", "go.work", "go.sum", "go.work.sum"}
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+|\bgit@[^\s\"']+", re.I)
_VERSION = (r"(?:[\^~<>=]*\s*v?\d[\w.+-]*(?:\s*(?:\|\||,|-|\s)\s*[\^~<>=]*\s*v?\d[\w.+-]*)*"
            r"|\*|latest|next|(?:npm|workspace|file|link|patch|portal|github):[^\s\"',]*)")
#: `name@spec` (yarn, pnpm), `"name": "spec"`, `name: spec`, `name "spec"`,
#: `name = "spec"`: a package name and its version.
_NAME_AT = re.compile(r"(?<![\w@.-])(?:@[\w.-]+/)?[\w.-]+@(?:npm:)?" + r"[^\s,:\"']+")
_NAME_VER = re.compile(r"([\"']?)(@?[\w.\-/]+)\1(\s*[:=]?\s*)([\"']?)(?:" + _VERSION + r")\4(?=\s*[,}\]]|\s*$|\s+//)")
_NAME_KEY = re.compile(r"([\"']?)name\1\s*[:=]\s*([\"'])[^\"']*\2")
_OBJ_KEY = re.compile(r"\"[^\"]+\"(?=\s*:\s*\{)")
_GO_PATH = re.compile(r"(?<!\S)[\w.~-]+(?:/[\w.~-]+)+(?!\S)|(?<!\S)[\w-]+(?:\.[\w-]+)+(?=\s+v\d)")
_STANDALONE_VER = re.compile(r"(?<![\w.])v?\d+(?:\.\d+)+[\w.+-]*")


def is_dependency_file(path):
    base = os.path.basename(path).lower()
    return is_lock_file(path) or base in _DEP_NAMES


def dependency_text(path, text):
    """A line of a dependency file without its package names, URLs and
    versions: the text the deny check reads (an owner cannot reword a
    package name). The rest stays: comments, descriptions, scripts. The
    other checks (item ID, number, markers, item terms, copies) read the
    full line."""
    base = os.path.basename(path).lower()
    t = _URL.sub(" ", text)
    if base in _GO_DEP:
        i = t.find("//")
        code, comment = (t, "") if i < 0 else (t[:i], t[i:])
        code = _GO_PATH.sub(" ", code)
        code = _STANDALONE_VER.sub(" ", code)
        return code + comment
    t = _NAME_KEY.sub(" ", t)
    t = _NAME_AT.sub(" ", t)
    t = _NAME_VER.sub(" ", t)
    if base in ("package-lock.json", "npm-shrinkwrap.json"):
        t = _OBJ_KEY.sub(" ", t)
        t = re.sub(r'"node_modules/[^"]*"', " ", t)
    if base != "package.json":
        t = _STANDALONE_VER.sub(" ", t)
    return t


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


def prose_parts(path, lines, kind=None, known_start=False):
    """{line number: [prose parts]} of the added lines of `path`. A block
    that goes over several lines is read in each run of consecutive lines,
    so a line inside it with no sign of its own is prose too: a block
    comment (`/* */`), a Python docstring, a Go raw string or a template
    literal (backticks), a shell heredoc (`<<WORD`, `<<-WORD`, quoted WORD).

    A run can start inside such a block (a diff hunk shows only the changed
    lines). Until the run shows the first sign that opens or closes a block,
    that is not known: when the first sign may be a closing one, every line
    of the run up to it is prose. known_start: the lines are the whole
    file from line 1, so no block is open at the start.

    Two block scans run, each on its own, and a part is prose when either
    scan finds it (the union): the simple one (_simple_open_sign, signs
    counted on the line) and the one that reads strings and comment tails
    (_open_sign). Each scan misses shapes the other one catches, and a
    fuller lexer only moves the misses. This is on purpose: a false hit
    costs the owner a rewording, a miss is public."""
    return union_parts(prose_scans(path, lines, kind, known_start))


def prose_scans(path, lines, kind=None, known_start=False):
    """The {line number: [prose parts]} map of each block scan (see
    prose_parts). A text joined over several lines is made from each map
    on its own: the parts of one map stand in the order of the file."""
    kind = kind or _kind(path)
    return [_scan_parts(lines, kind, known_start, s) for s in (_simple_open_sign, _open_sign)]


def union_parts(scans):
    """One map with the parts of every map in `scans`, each part once a line."""
    return {ln: list(dict.fromkeys(p for m in scans for p in m[ln])) for ln in scans[0]}


def _scan_parts(lines, kind, known_start, open_sign):
    """prose_parts with one block scan (`open_sign`)."""
    out = {}
    for run in _runs(lines):
        block = None               # the closing sign of an open block
        known = known_start        # the run has shown its first block sign
        for i, (ln, text) in enumerate(run):
            if kind == "prose":
                out[ln] = [text]
                continue
            if isinstance(block, tuple):            # a heredoc body
                if text.strip() == block[1]:
                    block, out[ln] = None, []
                else:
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
            elif not known and _may_close(kind, rest):
                for pln, ptext in run[:i]:
                    out[pln] = [ptext]
                parts.append(text)
            parts += _line_parts(kind, rest)
            block, at = open_sign(kind, rest)
            if block == "`":
                parts.append(rest[at:])
            if block is not None or _may_close(kind, rest):
                known = True
            out[ln] = parts
    return out


#: "..." and '...' literals of one line (for the block signs outside them).
_QUOTED = re.compile(r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'')
_HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_BARE_WORD = re.compile(r"\s*[A-Z][A-Z0-9_]*\s*")


def _may_close(kind, text):
    """True when `text` holds a sign that can close a block opened before
    it: an odd number of backticks, a `*/` with no `/*` before it, an odd
    number of triple quotes, a bare upper-case word (a heredoc's end).

    It is asked only when the line may start inside a block, and inside a
    block a comment sign is text of the block. So the signs in a comment
    tail count here: a True too many makes more lines prose, never
    fewer."""
    t = _QUOTED.sub('""', text)
    if kind == "c":
        j = t.find("*/")
        return t.count("`") % 2 == 1 or (j >= 0 and "/*" not in t[:j])
    if kind == "sql":
        j = t.find("*/")
        return j >= 0 and "/*" not in t[:j]
    if kind == "py":
        return t.count('"""') % 2 == 1 or t.count("'''") % 2 == 1
    if kind == "hash":
        return bool(_BARE_WORD.fullmatch(text))
    return False


def _simple_open_sign(kind, text):
    """The block scan of 39e5e56: signs counted on the line with "..." and
    '...' literals taken out (for Python not even those). (closing sign,
    index after the last opening backtick) or (None, -1)."""
    t = text if kind == "py" else _QUOTED.sub('""', text)
    if kind == "hash":
        m = _HEREDOC.search(text)          # a quoted WORD is part of the sign
        return (("heredoc", m.group(3)), m.end()) if m else (None, -1)
    signs = {"c": [("/*", "*/"), ("`", "`")], "sql": [("/*", "*/")],
             "py": [('"""', '"""'), ("'''", "'''")]}.get(kind, [])
    for open_, close in signs:
        i = t.rfind(open_)
        if i < 0:
            continue
        if open_ == close:
            if t.count(open_) % 2 == 1:
                return close, (text.rfind("`") + 1 if close == "`" else -1)
        elif t.find(close, i + len(open_)) < 0:
            return close, -1
    return None, -1


def _opens_block(kind, text):
    """The closing sign when `text` (a line that starts outside any block)
    opens a block that it does not close: a string or a comment, or
    ("heredoc", WORD)."""
    return _open_sign(kind, text)[0]


#: Per kind: the comment signs that end the code of a line, the one-line
#: quotes, and the block signs (open, close). Python triple quotes come
#: before its one-line quotes.
_SCAN = {
    "c": (("//",), ('"', "'"), (("/*", "*/"), ("`", "`"))),
    "sql": (("--",), ("'", '"'), (("/*", "*/"),)),
    "py": (("#",), ('"', "'"), (('"""', '"""'), ("'''", "'''"))),
}


def _open_sign(kind, text):
    """(closing sign, index after the opening sign) of a block that `text`
    opens and does not close, or (None, -1). The line is read from its
    start, left to right, outside any block: a one-line string ("..." or
    '...') and a block closed on the same line are skipped, and a comment
    sign (`//`, `--`, `#`) outside them ends the code. So a sign in a
    comment tail (`// press ` + "`" + ` to open`) or in a string (a quoted
    triple quote, a URL in "http://...") opens nothing. A quote that is
    not closed on the line is no string: the signs after it count."""
    if kind == "hash":
        m = _HEREDOC.search(text)          # a quoted WORD is part of the sign
        return (("heredoc", m.group(3)), m.end()) if m else (None, -1)
    if kind not in _SCAN:
        return None, -1
    comments, quotes, blocks = _SCAN[kind]
    i, n = 0, len(text)
    while i < n:
        if any(text.startswith(c, i) for c in comments):
            return None, -1
        for open_, close in blocks:
            if text.startswith(open_, i):
                j = text.find(close, i + len(open_))
                if j < 0:
                    return close, i + len(open_)
                i = j + len(close)
                break
        else:
            ch = text[i]
            if ch in quotes:
                j = i + 1
                while j < n and text[j] != ch:
                    j += 2 if text[j] == "\\" else 1
                # not closed on the line (a Rust lifetime 'a, a JS string
                # that goes on with a backslash): no string, the signs after
                # it count (a block opened too many is more prose)
                i = j + 1 if j < n else i + 1
            else:
                i += 1
    return None, -1


def _strings(text):
    """The string literals of a line, with their quotes."""
    return [m.group(0) for m in _STRING.finditer(text)]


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
