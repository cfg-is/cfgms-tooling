#!/usr/bin/env python3
"""Reads the `provider` and `beside` keys of a segment in model-routing.yaml.

  beside_config.py provider-check <routing-file> <segment>
      exit 0  the provider is claude (or the key is missing)
      exit 3  any other provider: prints `provider_not_claude`. Claude's
              verdict decides every merge, so a config edit cannot hand a
              merge decision to another provider.
  beside_config.py budget <routing-file> <segment> <provider/model>
      prints the limits `RR:RT:DR:DT:MR:MT` (per run, per day, per month: requests, prompt
      tokens) from the keys beside_budget_run, beside_budget, beside_budget_month
      (`provider/model=requests:prompt_tokens`, space separated); 0 is the low default;
      `unknown` when an entry for the model cannot be read.
  beside_config.py context <routing-file> <segment> <provider/model>
      prints the context size in tokens that the key `beside_context`
      (`provider/model=tokens`, space separated) sets for that model, or 0.
  beside_config.py beside <routing-file> <segment>
      prints one `<provider>/<model>` per line for each reviewer that is to
      run beside the Claude reviewer. An empty or missing `beside`, or a
      missing or unreadable file, prints nothing (nothing extra starts).
      A provider this tooling cannot run yet is skipped.

The file is the HARNESS copy only (the same rule as ac_resolve_agent_model in
devcontainer/agent-context.sh): never a path in the checkout under review.
The shape is the fixed two-level `defaults:` / `segments:` shape; a segment
is one flow map, `{ model: sonnet, provider: claude, beside: "a/b c/d" }`.
`beside` entries are separated by spaces, because the flow map is split on
commas. The resolver in agent-context.sh ignores keys it does not know, so
these two keys change nothing there.
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "security-review"))
import approved_models  # noqa: E402

SUPPORTED_BESIDE_PROVIDERS = ("ollama", "agy", "codex")
ENTRY_RE = re.compile(r"([a-z][a-z0-9_-]*)/([A-Za-z0-9][A-Za-z0-9._:-]*)")


def _unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v.strip()


def segment_fields(path, segment):
    """The key/value pairs of one segment; {} when the file or segment is not there."""
    fields = {}
    try:
        section = None
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.rstrip("\n")
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if line == "defaults:":
                    section = "defaults"
                    continue
                if line == "segments:":
                    section = "segments"
                    continue
                if not line.startswith(" "):
                    section = None
                    continue
                if section != "segments":
                    continue
                name, sep, rest = stripped.partition(":")
                if not sep or name.strip() != segment:
                    continue
                rest = rest.strip()
                if rest.startswith("{") and rest.endswith("}"):
                    for pair in rest[1:-1].split(","):
                        k, psep, v = pair.partition(":")
                        if psep:
                            fields[k.strip()] = _unquote(v)
    except (OSError, UnicodeDecodeError):
        return {}
    return fields


def provider_ok(path, segment):
    provider = segment_fields(path, segment).get("provider", "claude")
    return provider == "claude"


def refusal(provider, model):
    """The refusal line when the model is not on the one list, else None."""
    # agy is not metered by the list (BESIDE_UNGOVERNED). codex is not metered either (UNGOVERNED_HARNESSES);
    # a real codex run ends provider_not_released in beside_review.py, so the list lets it reach that answer.
    return approved_models.refusal(provider, model, approved_models.BESIDE_UNGOVERNED + ("codex",))


def beside_entries(path, segment):
    """[(provider, model)] for the supported entries of `beside`."""
    out = []
    for token in segment_fields(path, segment).get("beside", "").split():
        m = ENTRY_RE.fullmatch(token)
        if m and m.group(1) in SUPPORTED_BESIDE_PROVIDERS and (m.group(1), m.group(2)) not in out:
            out.append((m.group(1), m.group(2)))
    return out


def context_tokens(path, segment, provider, model):
    """The context size, in tokens, set for `provider/model` in the `beside_context`
    key (`provider/model=tokens`, entries separated by spaces); 0 when none is set
    or the value is not a whole number from 8000 to 10000000."""
    for token in segment_fields(path, segment).get("beside_context", "").split():
        key, sep, val = token.rpartition("=")
        if sep and key == f"{provider}/{model}" and val.isdigit() and 8000 <= int(val) <= 10_000_000:
            return int(val)
    return 0


BUDGET_KEYS = ("beside_budget_run", "beside_budget", "beside_budget_month")


def budget_spec(path, segment, provider, model):
    """The limits of `provider/model` as `RR:RT:DR:DT:MR:MT` (run, day, month; requests then prompt
    tokens; 0 means the low default of beside_usage.py), from the keys beside_budget_run,
    beside_budget and beside_budget_month (`provider/model=requests:prompt_tokens`, space
    separated). An entry for this model that cannot be read gives `unknown`, never a default."""
    fields = segment_fields(path, segment)
    out = []
    for key in BUDGET_KEYS:
        val_for_model = (0, 0)
        for token in fields.get(key, "").split():
            name, sep, val = token.rpartition("=")
            if not sep or name != f"{provider}/{model}":
                continue
            a, colon, b = val.partition(":")
            if not (colon and a.isdigit() and b.isdigit() and 1 <= int(a) <= 10**9 and 1 <= int(b) <= 10**12):
                return "unknown"
            val_for_model = (int(a), int(b))
        out += list(val_for_model)
    return ":".join(str(x) for x in out)


def main(argv):
    if len(argv) == 5 and argv[1] == "budget":
        prov, sep, model = argv[4].partition("/")
        print(budget_spec(argv[2], argv[3], prov, model) if sep else "unknown")
        return 0
    if len(argv) == 5 and argv[1] == "context":
        prov, sep, model = argv[4].partition("/")
        print(context_tokens(argv[2], argv[3], prov, model) if sep else 0)
        return 0
    if len(argv) != 4 or argv[1] not in ("provider-check", "beside"):
        print("usage: beside_config.py provider-check|beside <routing-file> <segment>", file=sys.stderr)
        return 2
    if argv[1] == "provider-check":
        if provider_ok(argv[2], argv[3]):
            return 0
        print("provider_not_claude")
        return 3
    for prov, model in beside_entries(argv[2], argv[3]):
        refused = refusal(prov, model)
        if refused is not None:
            print(refused, file=sys.stderr)
            continue
        print(f"{prov}/{model}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
