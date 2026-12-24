"""
workkey: the keys of a run that builds a private project item.

A private item (its body holds the marker `<!-- private-security-draft -->`
anywhere, any case and spacing: fsm/epic.py PRIVATE_MARKER_RE; the filing
verb puts it on line 1) has no issue number, and nothing on GitHub may name
it. Its run has two keys:

  public token T   8 characters of the base32 alphabet (`a`-`z`, `2`-`7`),
                   random. The only key that appears on GitHub: in the slice
                   branch `feature/slice-<T>-<n>` and in the public run id.
  internal number  N = PRIVATE_BASE + (value of T in base32) mod PRIVATE_SPAN,
                   in [900000000, 999999998]. It takes the place of the epic
                   number in the run index, the owner container and the
                   memory folder, so every path that keys a run by an int
                   keeps working. GitHub numbers the issues and pull requests
                   of a repository in one sequence; cfg-is/cfgms is far below
                   this range, so no real issue or pull request has such a
                   number, and a call that uses N by mistake reads nothing.

N is never written to GitHub, and neither is the item ID (fsm/publicguard.py
refuses both). The private flag of a run is `private: true` with a valid
`public_token` in run.json, and N in the range: the two must agree
(check_params), or the run stops.

The registry that maps T to the item lives on the private project board (a
later change); this module holds only the rules of the keys.
"""

import re
import secrets

PRIVATE_BASE = 900000000
PRIVATE_SPAN = 99999999
_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
TOKEN_RE = re.compile(r"[a-z2-7]{8}")
#: An internal run id: `epic-<N>-<YYYYMMDD>T<HHMMSS>Z-<6 hex>` (state.new_run_id
#: with the epic run key `epic-<N>`).
_RUN_ID_RE = re.compile(r"epic-([1-9][0-9]*)-([0-9]{8}T[0-9]{6}Z-[0-9a-f]{6})")


class WorkKeyError(ValueError):
    """A key or a run's private parameters that do not hold together."""


def is_token(text):
    return isinstance(text, str) and bool(TOKEN_RE.fullmatch(text))


def new_token():
    return "".join(secrets.choice(_ALPHABET) for _ in range(8))


def number_of(token):
    """The internal number of a public token."""
    if not is_token(token):
        raise WorkKeyError("not a public token")
    value = 0
    for ch in token:
        value = value * 32 + _ALPHABET.index(ch)
    return PRIVATE_BASE + value % PRIVATE_SPAN


def is_private_number(n):
    """True for an int in the private range. A bool is not a number here."""
    return (isinstance(n, int) and not isinstance(n, bool)
            and PRIVATE_BASE <= n < PRIVATE_BASE + PRIVATE_SPAN)


def slice_branch(token, number):
    """The branch of slice `number` of a private run."""
    if not is_token(token):
        raise WorkKeyError("not a public token")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise WorkKeyError("not a slice number")
    return f"feature/slice-{token}-{number}"


def public_run_id(run_id, token):
    """The run id as it is written on GitHub: `w-<T>-<stamp>-<hex>` for the
    internal `epic-<N>-<stamp>-<hex>`. The stamp and the random part stay, so
    one run has one public id. Raises when the run id is not an epic run id
    of the token's number."""
    m = _RUN_ID_RE.fullmatch(run_id or "")
    if not m:
        raise WorkKeyError("not an epic run id")
    if int(m.group(1)) != number_of(token):
        raise WorkKeyError("run id and token do not match")
    return f"w-{token}-{m.group(2)}"


def check_params(params):
    """(private, token) of an epic run's parameters.

    Private when `private` is true or the epic number is in the private
    range. Then `private` must be true, `public_token` a valid token, and the
    epic number its internal number. Anything else raises WorkKeyError: the
    caller stops the run (fail closed). A public run has no `public_token`."""
    flag = params.get("private")
    token = params.get("public_token")
    epic = params.get("epic")
    in_range = is_private_number(epic)
    if flag is not True and flag not in (None, False):
        raise WorkKeyError("private flag is not a bool")
    if not flag and not in_range:
        if token is not None:
            raise WorkKeyError("a public run has a public token")
        return False, None
    if not flag:
        raise WorkKeyError("epic number in the private range without the private flag")
    if not in_range:
        raise WorkKeyError("private flag with an epic number outside the private range")
    if not is_token(token):
        raise WorkKeyError("private run without a valid public token")
    if number_of(token) != epic:
        raise WorkKeyError("public token does not give the epic number")
    return True, token
