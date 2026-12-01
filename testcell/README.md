# testcell

Tooling for a cfgms **test cell**: a separate controller cluster and steward
fleet that takes every green `develop` revision. It covers the
cfgms-tooling half of cfgms epics #5980 (continuous deployment to the test cell)
and #5979 (test-cell observability). The product side, meaning the routes,
signals, markers and rollout credential, is documented in cfgms:

- `docs/operations/test-cell-deploy-agent.md`: the deploy-agent contract
- `docs/operations/service-level-signals.md`: the signals and markers

Nothing here names a real host, address or key. Each cell's settings live in its
config file on the agent host (see `config.example.json`).

## Status

| Part | State |
|---|---|
| Alert sink: append-only JSONL, `alerts list/show/ack/raise` | done |
| Named, versioned query catalog with a lock file, plus gate evaluation | done |
| Measure-only mode: verdicts never block, alerts capped below page | done |
| Revision selection: newest green, never older, coalescing, no-retry | done |
| One deploy at a time, kill switch, atomic deploy state | done |
| `deploy plan` (dry run) | done |
| `deploy running set`: the running revision stamped only once every controller node runs it | done |
| `deploy stewards`: names each real steward of the composition that is not back (cfgms-tooling#53) | done, not yet run against a live cell |
| Load baselines per revision, compared and alerted inside the one load compare (`load/driver.py compare`); `baseline list` reads the store | done, not yet run against a live cell |
| Load-tenant isolation check per query (`queries isolation`) | done; no product signal has a tenant label |
| Build and test-cell signing | next |
| Controller rolling replacement with restore | next |
| Steward rollout driver (ring 0 virtual, ring 0.5 hosts) | next |
| Scrape relay (`scrape_relay.py`) and Prometheus scrape config (`prometheus.example.yml`) | done |
| Unattended load runner: systemd units (`deploy/systemd/`), deploy marker (`deploy begin/end`), retention | done, not yet run on a live harness host |
| Prometheus retention outside the cell | next |

## Commands

```
testcell [--config FILE] alerts list [--all] [--json]
testcell alerts show <id> [--json]
testcell alerts ack <id> --by <who> [--note <text>]
testcell alerts raise --key K --severity info|warning|page --source SRC --title T \
                      [--revision R]... [--evidence JSON]
testcell queries list | check | lock
testcell queries eval <name>... [--revision R] [--param k=v]... [--alert] [--json]
testcell queries isolation [--json]
testcell baseline list [--revision R] [--json]
testcell baseline repair
testcell baseline prune --keep-days N
testcell baseline accept --query <name@version> --revision <full revision>
testcell kill on --by <who> --reason <why> | off | status
testcell deploy plan [--json]
testcell deploy running set --component controller --revision <40-hex commit>
testcell deploy running show [--json]
testcell deploy begin --revision <40-hex commit> --by <who>
testcell deploy end
testcell deploy stewards --composition FILE [--revision R] [--alert] [--json] \
                         [--max-heartbeat-age S]
```

The config path is `--config`, then `$TESTCELL_CONFIG`, then
`/etc/cfgms-testcell/cell.json`. Exit codes: 0 ok; 1 a check failed, a gate
blocked, or GitHub or Prometheus could not be read; 2 usage or configuration
error; 3 the kill switch is engaged (checked before GitHub is read, so an
engaged switch exits 3 even when GitHub is down). The switch is engaged when any
entry exists at its path (read with lstat, so a symlink whose target is missing
counts) or when the path cannot be checked; only a confirmed absence is released.
The deploy agent, `testcell kill status` and the load driver all read it this way.

## Alert sink

`<state_dir>/alerts.jsonl` holds one JSON event per line. Lines are only ever
appended:

- `alert` events carry `id`, `key` (identity for de-duplication), `ts`, `cell`,
  `severity`, `source`, `title`, `revisions` and `evidence`. The evidence of a
  query alert is the full verdict, including the query as it was run.
- `ack` events carry `id`, `ts`, `by` and `note`.

An alert is open until an `ack` names it. Raising an alert whose key matches an
open alert returns the open one instead of adding a duplicate. Writers hold a
lock on `alerts.jsonl.lock` and fsync each line. A line torn by a crash is
skipped and reported by `alerts list`, never rewritten.

The ops owner works the sink with `testcell alerts list`, reads evidence with
`alerts show`, files a fix issue if needed, and acknowledges with
`alerts ack <id> --by <who> --note <issue>`. No human paging is involved.

## Query catalog

`queries/<name>.json` holds one query per file, with name, version, kind
(`gate`, `load` or `chaos`), description, PromQL, comparison and the no-data
verdict. Placeholders such as `${job}`, `${window}`, `${revision}`,
`${min_stewards}` and `${expected_controllers}` are filled from the cell
config's `query_params` and the run. Every query must aggregate to at most one
value.

Parameter values are checked before substitution:
- `revision` must be lowercase hex, 7 to 64 characters;
- `window` must be a PromQL duration;
- `job` must use label-safe characters;
- counts must be integers;
- anything else may use only `[A-Za-z0-9_.:-]`.

A `load` query also carries `worse` (`higher` or `lower`), `tolerance`
(`{"ratio": r, "absolute": a}`) and, optionally, `each`
(`{"<param>": [values...]}`) and `buckets` (the histogram's finite bucket
upper bounds, ascending, as the product registers them; every
`histogram_quantile` load query declares them). The catalog check refuses a
load query without `worse` and `tolerance`, and refuses these fields on other
kinds. A query with
`each` reads one series per value, so `queries eval` needs that value as
`--param`, for example `--param command_type=sync_config`; the load compare
(`load/driver.py compare`) runs every value.

`${revision}` must be the commit id exactly as the controller build embeds it
in `cfgms_build_info`. The build step embeds the full 40-character id, so a
short or `-dirty` value never converges.

`queries/catalog.lock.json` records the content hash of every `name@version`.
To change a query, bump its `version` and run `testcell queries lock`. Old
versions keep their hash in the lock file, so a verdict naming `name@version`
can be matched to one exact query. The old query text itself comes from git
history. Changing a query without bumping its version fails `queries check`
and the test suite.

## Choosing a revision

`deploy plan` picks the newest develop commit whose required checks are green.
It never picks a commit older than the one running, and it never picks one
recorded as no-retry. Check runs are read with `filter=latest`, so a
superseded re-run attempt is never seen. Several runs can still report under
one required check name (a real job and its stub), so a required name counts as
green only if at least one of its runs succeeded and none failed. A name that
was only ever skipped is not green, and one still running, or never reported,
is pending.

When the running revision is outside the window, for example because it is not
on develop, a candidate is accepted only if GitHub's compare reports it as
`ahead` of the running revision.

`required_contexts` should hold the ruleset's required checks plus
`Post-merge build check`, the post-merge develop-sanity run that epic #5980
requires. The config loader warns if that check is missing.

## Running revision

`deploy running set --component controller --revision <full commit>` writes the
running revision and its start time (`running.since`) to the deploy state. It
writes nothing until `gate.revision_converged`, evaluated through Prometheus with
the cell's `query_params` plus `revision=<commit>`, reports that every controller
node runs that commit and that at least `expected_controllers` nodes report it.
Deploy paths call it after a rollout. That convergence guard is what makes the
load maturity timing correct (`load/driver.py`, see [Rules](#rules)): `since` is
when the whole cluster ran the revision, not when the rollout started.

- Nodes off the revision or too few nodes: exit 1, the state is unchanged, and
  the message says the nodes have not converged, with the query value.
- Prometheus cannot be read: exit 1, the state is unchanged, and the message
  says Prometheus could not be read. An answer with no data is refused the same
  way, with a message that says so.
- The guard holds in both modes; `measure` does not relax it.
- `query_params.expected_controllers` must be at least 1 (exit 2 otherwise): with
  0, a cell where no node reports at all (a wrong `job` label, a stopped scrape)
  would read as converged.
- The revision must be a full 40-character lowercase hex commit id (exit 2
  otherwise). The kill switch is read before Prometheus and again right before
  the write; engaged either time, it exits 3 and nothing is stamped.

`deploy running show [--json]` prints the running revisions and start times.

## Deploy marker

`deploy begin --revision <full commit> --by <who>` raises the deploy generation in
the deploy state (under the state lock; nothing resets it) and then writes
`<state_dir>/DEPLOYING` with the revision, who started the deploy, when, and the
generation; `deploy end` removes the marker (and says so when there was none) and
leaves the generation. The marker is read without following a symlink and without
blocking, from a regular file of at most 4096 bytes; anything else at the path counts
as a marker with no readable start time. A deploy path calls `begin` before it changes a controller or
steward and `end` when it is done, also after a failure. While the marker is present,
the unattended load cycle (`load/driver.py cycle`) records nothing; a marker older than
the composition's `load.deploy_max_seconds` makes the cycle fail loudly instead
([`load/README.md`](load/README.md#deploys)). `begin` needs a full 40-character
lowercase hex commit id (exit 2 otherwise). Neither command reads the kill switch.

## Real stewards after a deploy

`deploy stewards --composition FILE` answers "are the real stewards back". It
reads the `real_stewards` the cell composition declares (`load/cell.py`) and asks
the controller for their state in one call,
`<controller_cli> steward status id:<a>,<b>,... --json`. The selector is built
from the declared IDs only. It prints one line per declared real steward that is
not connected or whose state cannot be read: its ID, why, and where the controller
reports them, the age of its last heartbeat (`last_seen`), its `status` and its
`connection_state`. It never gives a percentage or a count as the verdict. The
deploy gate uses this check for the real stewards.

- **Connected** means `connection_state` is `connected`, or `status` is `active`
  and the last heartbeat is at most `--max-heartbeat-age` seconds old (default 90:
  the controller's 60 s steward offline timeout plus its 30 s durable write
  interval; at most 3600, and it must be finite, or exit 2). The second form is
  needed because the session registry is per controller node: a steward attached
  to another node reads `disconnected`. A `last_seen` more than 30 s ahead of the
  host's clock is unreadable and down, whatever `connection_state` says.
- **Fail closed.** A controller call that fails or times out, output that is
  empty, malformed or partial, and a nonzero exit are failures that say what
  failed. A declared steward missing from the answer is unknown to the controller
  and is down; a clean "matched no stewards" means every declared steward is
  unknown. A steward listed twice with different states is ambiguous and is down.
  A row for an ID that is not declared is ignored and never named.
- **Controller text.** The check's errors and reasons are fixed text (for example
  "controller status call failed (exit 1)"). Controller stderr and per-steward
  error strings, which can carry tenant paths and host names, appear only in the
  human report as `controller said: ...`. They never go into an alert's title or
  evidence. The text is cleaned in this order (`realstewards.clean_detail`):
  1. It is cut to its first 64 KiB.
  2. Colour sequences (`ESC [` digits and `;` then `m`) are removed, repeatedly,
     until none is left, for up to 8 passes.
  3. If an ESC (U+001B), any C1 control character (U+0080 to U+009F, which
     includes the 8-bit CSI U+009B, OSC U+009D and ST U+009C) or U+FFFD is still
     there, the whole text is replaced by a fixed "withheld" note. The CLI's
     output is decoded as UTF-8 with each undecodable byte (a raw 0x9B, say)
     replaced by U+FFFD, so raw 8-bit controls are withheld too and never crash
     the check.
  4. Every character that is not printable ASCII or a space is deleted. That
     includes newlines, tabs and all non-ASCII text.
  5. In each space-separated word, the first steward ID that is not declared, and
     the rest of that word, become `steward-<undeclared>`.
  6. Runs of spaces become one space, and leading and trailing spaces go.
  7. The text is cut to 200 characters.
- **Modes.** `measure` never blocks (exit 0) and its alert is capped at
  `warning`; `enforce` blocks (exit 1) and may page. `--alert` raises one alert in
  the sink naming the down stewards and the revision (`--revision`, default the
  running controller revision).
- An engaged kill switch exits 3 before the composition is read or the controller
  is called. An empty `real_stewards` passes and says that no real stewards are
  declared. The controller CLI child gets the same allowlisted environment as
  `load/cell.py` (no `CFGMS_AUTHENTICATOR`), no stdin and a timeout.

`gate.stewards_heartbeat_fresh` stays as a load figure: it counts virtual and real
stewards together, so it cannot say whether the real ones are back.

## Scraping the controllers

The controllers serve their service-level signals only on the private metrics
listener, to a credential holding `monitoring:read-metrics`. That observer credential
must never be in cleartext on disk, so it cannot go into a Prometheus configuration or
credentials file. `scrape_relay.py` holds it in memory instead, and Prometheus scrapes
the relay over loopback:

```
Prometheus --http--> 127.0.0.1:<port>/scrape/<node> --https + observer key--> <node>:9090
```

- **Binding.** The relay binds a loopback address only; any other listen address is
  refused.
- **Credential.** It reads the credential once, from the Windows Credential Manager
  (`{"windows_target": NAME}`) or from `$CREDENTIALS_DIRECTORY` under a systemd
  `LoadCredentialEncrypted=` unit (`{"systemd_credential": NAME}`). The loader is
  `credstore.py`, shared with the load driver's grant credential (`load/README.md`
  has the storing commands for both platforms).
- **Requests.** It answers only `GET /scrape/<node>` for the configured nodes. It
  forwards to the fixed signals path with the controller CA pinned, refuses redirects,
  and passes an upstream refusal through as a status without its body.
- **Check.** `scrape_relay.py --config FILE --check` scrapes every node once and
  prints the status and size per node.

The relay has no client authentication. Any process or account on the harness host
can read the signals through it, though never the key. That is an accepted limit for a
single-purpose harness host: the signals carry no tenant, steward or credential
identifier as a label value. Do not run it on a shared host; if that is unavoidable,
restrict the port to the Prometheus account.

`prometheus.example.yml` is the matching scrape configuration: one target per node,
with the node label choosing the relay path.

## Modes

`mode` in the cell config is `measure` or `enforce`.

- In `measure` mode, verdicts are recorded and failing queries can raise alerts,
  but nothing blocks a deploy, and gate alerts are capped at `warning`.
- In `enforce` mode, a failing gate blocks and may page.

Cells start in `measure` until baselines justify thresholds.

## Load baselines and regression alerts

The load queries are compared inside the one load compare,
`load/driver.py compare` (see [`load/README.md`](load/README.md#regression-baselines-criterion-6)).
It evaluates every `load` query for the running controller revision from the
deploy state, records each value in the baseline store, compares it with the
previous revision's value, and, when the composition sets
`load.prometheus_compare` to `enforce`, folds the result into the driver's
verdict and exit code. `baseline.py` is the library it calls; `testcell baseline list` reads
the store. The revision must be the full 40- or 64-digit commit id, so one
commit is never stored under two names.

### Store

`<state_dir>/baselines.jsonl` holds one record per line: `ts`, `cell`,
`revision`, `query` (`name@version`), `series` (the `each` value, or `{}`),
`key`, `value` (a number or `null`), `promql` as run, `at`, `kill_switch` and
`error`. Lines are only ever appended. Writers hold a lock on
`baselines.jsonl.lock` and fsync each line. A torn or malformed line is
skipped and reported by `baseline list` and by the compare. New store, sink
and lock files are created 0600 (before this change: 0640), and appends refuse
a symlink at the path. A file this account may write but not read is still
appended to, without the torn-line check. Three commands rewrite the store, all
atomically (temp file in the same directory, then `os.replace`, then a sync of
the directory) under the store's lock. A temp file of that pattern older than
an hour, left by a crash, is removed by the next rewrite. All three refuse
while the cell config's kill switch (`<state_dir>/KILL`) is engaged. The
testcell CLI reads only the cell config, so it does not see a different
`load.kill_switch` path from a load composition: keep both on the same file.

- `testcell baseline repair` moves every damaged line, with its line number,
  to `baselines.damaged.jsonl` (appended) and prints what it moved.
- `testcell baseline prune --keep-days N` drops records older than N days.
  For each series and revision it keeps the newest record of any kind, the
  newest usable record and the newest flagged record, so a compare gives the
  same verdict before and after. It refuses a store with damaged lines.
- `testcell baseline accept --query <name@version> --revision <full revision>`
  clears the regression flag (see Reference below).

`key` is the series identity: `name@version` plus every parameter the query
ran with except the revision (job, window, the `each` value). Only records with
the same key are compared. A version bump, a new window or a new job therefore
starts a fresh baseline. `query_params` may not set an `each` parameter or
`revision`: the compare refuses to start, because the value would read another
series under this one's key.

The unattended runner compares after every load cycle. Each compare reads the
store in one streamed pass, keeping one record per series and revision in
memory, and appends one line per series (17 today). The measured cost is in
[`load/README.md`](load/README.md#regression-baselines-criterion-6).

### Rules

- **Maturity.** A query is evaluated, recorded and judged only once its whole
  `window` lies after the running revision's start time (`since` in the deploy
  state). Before that its series are `not_mature`: nothing is recorded, and the
  verdict is insufficient with the time left. A missing start time ("no usable
  start time") or a future one ("start time is in the future", a clock that
  went backwards) is never mature. The not-mature reason is the only reason
  line for those series.
- **Reference.** For each series, the reference revision is the revision other
  than the current one with the newest usable record. The reference value is
  the median of that revision's last 12 usable values (one per load cycle), not
  its newest value alone. A record is usable when it has a
  finite value, no error, was not recorded with the kill switch engaged, was
  not itself a regression (`regression: true`, until `testcell baseline accept`
  clears it), and its revision is not in the deploy state's no-retry record. So
  one more deploy never clears a regression. A `+Inf` value
  (`histogram_quantile` above the top bucket) is never a reference: its
  allowance would be infinite and hide every later regression.
- **Regression.** A change in the query's `worse` direction of more than the
  allowance:

  `max(tolerance.absolute, tolerance.ratio * |reference|, noise)`

  - `noise` is the larger of two parts:
    - **spread:** the larger of 2 x the median absolute deviation and the
      interquartile range (Q3 - Q1) of the reference revision's last 12 usable
      values. Each quartile is found by linear interpolation at position
      p x (n - 1) of the sorted values (Python's `statistics.quantiles` with
      `method="inclusive"`). One outlier among the values widens neither, as it
      would widen largest minus smallest. The IQR gives a two-level series (seven
      1s and five 5s, MAD 0) a spread of 4, but the cap below still limits the
      allowance to 0.9. So a current 5 against that series' median of 1 is
      flagged, although the reference itself read 5 in 5 of its 12 cycles. This
      is a known false flag. cfgms-tooling #109, which requires a regression to
      persist across windows, addresses it, and `enforce` is refused until then.
    - **bucket:** for a query with `buckets`, the width of the histogram bucket
      that holds the reference value, capped at 0.5 x |reference|. Adjacent bucket
      bounds differ 2 to 3 times, so an uncapped width would always reach the cap
      below and let nothing short of about 1.9x through.
  - `noise` is capped at 0.9 x |reference| when `worse` is `higher`, and at
    0.45 x |reference| when it is `lower`. So a doubling, or a halving, is always
    more than the noise part. Only a configured tolerance of that size could hide
    it.
  - A change of exactly the allowance is not a regression. The comparison allows a
    relative slack of 1e-9, so float rounding does not turn the edge into one.
  - The absolute floor keeps a zero or small reference from turning noise into
    regressions.
  - A `+Inf` current value in the worse direction is a regression.
  - Each `LOAD SERIES` line prints the allowance and both noise parts
    (`noise spread=..., bucket=...`). When the reference value is a median of
    more than one value, the line says `median of N values` and gives the newest
    record's time. The PromQL, `at` and `ts` kept with a comparison are that
    newest record's.

  What this does with what the lab saw:
  - **sync_dna completion p95,** which ranged 2.8 to 6.5 s over 12 hours on one
    unchanged build. The median is 4.28 s and the spread 1.08 s (2 x MAD; the
    IQR is 0.885 s). The bucket
    (2.5, 5] gives 2.14 s once capped. So the allowance is 2.14 s:
    - the next build's 6.35 s is not flagged;
    - the old build's own high of 6.52 s would be.
  - **A stewards-route API p95** went from 0.093 s to 0.145 s. The 0.1 s bound
    lies between the two values. The reference's bucket (0.05, 0.1] gives 0.0465 s
    and the absolute floor 0.05 s, so the 0.052 s step is flagged.
  - **Any step of 1.9x is flagged,** for example 0.09 to 0.17 s or 61 to 115 s.
- **No previous baseline.** Status `no_baseline`. The value is recorded and
  becomes the reference for the next revision. No alert.
- **No data, never had data.** Status `no_data`. Recorded with `value: null`,
  never used as a reference, no alert. This is the state of a series the
  product does not record yet: `load.command_completion_p95` for `sync_dna` and
  `execute_script` stays empty until cfg-is/cfgms#6518, and the `route_class`
  series `config` stays empty because no scenario calls a `config` route
  ([`load/README.md`](load/README.md#regression-baselines-criterion-6) lists
  what each scenario feeds).
- **No data after usable data.** Status `data_lost`: the series has a usable
  record within the last N revisions recorded for it (N is the composition's
  `load.data_lost_revisions`, default 3; the current revision and no-retry
  revisions count) that is also not older than `load.data_lost_days` (default
  7, range 1 to 90; the record's evaluation time counts), and now returns
  nothing. The time bound matters without new deploys: a series that stopped
  on the only running revision is `no_data` after 7 days. So a rerun at the same revision,
  or a rollback to the only revision that had data, is `data_lost` too. It
  raises a `warning` with `--alert` (in `enforce`) and makes the verdict
  insufficient: a lost signal is not proof that the revision is worse, but the
  series could not be judged. A series with no usable value in its last N
  recorded revisions has stopped: it is `no_data` again.
- **Query error.** Status `error`. Recorded with the error, never used as a
  reference.
- **The same revision twice.** Every run is recorded. The current revision is
  never its own reference, so a second run compares with the same previous
  revision again. The alert key is the same, so the open alert is returned and
  no duplicate is added. After the alert is acknowledged, a further regression
  run raises a new one.
- **Rolled-back previous revision.** A revision in the no-retry record (its
  deploy failed or was rolled back) is never a reference. The compare goes to
  the newest usable revision before it.
- **Kill switch engaged.** Values are recorded with `kill_switch: true` and
  status `kill_switch`; nothing is compared and no alert is raised. Those
  records are never a reference: the load may have been paused or partial
  while the switch was on.

### Verdict

- **regression** when any series regressed and the kill switch is released.
- Otherwise **insufficient**, never ok, when any of these holds:
  - the kill switch is engaged;
  - the store has a damaged line (it may have been the only reference of a
    series, which would otherwise turn a regression into a silent
    `no_baseline`);
  - a query failed (this includes Prometheus being unreachable);
  - a series lost its data;
  - no series could be compared, because every series had no data or no
    baseline (for example a typo in `query_params.job`).
- Otherwise **ok**.

`load.prometheus_compare` `enforce` is refused at load until series
regressions must persist across windows (cfgms-tooling #109). The driver exits 2
and names #109. What follows describes `enforce` once #109 lands. With the
composition's `load.prometheus_compare` set to `enforce`, the driver exits 3 for
regression, 4 for insufficient and 0 for ok, after folding in its
step verdict: any regression wins, then any insufficient. With `measure`, this
verdict is printed and the values are recorded, but the exit code is the step
verdict's alone and no load-query alert is raised. With `off` (the default), the load queries are not run.
A failure of the Prometheus part while it runs (an unreadable deploy state or
store, a refused config or parameter, any other error) is insufficient in
`enforce` and a note in `measure`; it never hides a step regression or its
alert. The exit-2 cases (errors found when the composition is loaded) are listed
in [`load/README.md`](load/README.md#regression-baselines-criterion-6).

### Alerts

Load-query alerts are raised only with `load.prometheus_compare` `enforce`. With
`--alert`, a regression raises a `warning` keyed
`load-regression:<candidate>:<baseline>`, the same key scheme as the driver's
step regressions, so one bad revision pair is one alert whose evidence lists
every finding (steps and series). A `data_lost` series raises
`load-data-lost:<candidate>:<previous>`, never the regression key. The
evidence holds, for each series, the query, series, series key, tolerance,
allowance, delta, and for each revision its value, the PromQL as run and the
evaluation time. The sink's open-alert rule de-duplicates repeats. A finding
that first appears while the pair's alert is open is printed by the compare
but not added to the open alert.

Load alerts are warnings in both modes; the cell's `mode` does not change
them. The shipped tolerances are first guesses. The noise part of the allowance
(see Regression above) already follows the reference revision's own spread and
the histogram's bucket widths.

### Drift

The reference is the last usable revision, not a fixed level. A slow creep
that stays under the tolerance at every deploy therefore never alerts, however
far it adds up over many revisions. A regressed value does not become the
reference (it is flagged), so later revisions keep being judged against the
level before the regression until an operator runs `testcell baseline accept`.
Read the history with `testcell baseline list` to see a trend; the compare
step does not.

### Prometheus client

`prom.py` asks only the configured Prometheus: redirects are refused, an answer
larger than 4 MiB is an error, and plain `http://` is accepted only for a
loopback host (`https://` otherwise), checked when the config loads. Text from
a Prometheus error answer is data: it is clipped to 200 characters and control
characters are removed before it reaches the store, stdout or an alert. No
error message repeats the URL.

## Isolation from the load tenant

Queries that speak for the real fleet should leave out the synthetic load
tenant, and load queries should keep only it. That is possible only where the
signal carries a tenant label. Today **no** product signal does: cfgms
`docs/operations/service-level-signals.md` states "No signal carries a tenant,
steward, command or path identifier", and the registering code agrees
(`features/controller/api/signals_middleware.go`,
`features/controller/commands/publisher.go`,
`features/controller/server/signal_sources_stewards.go`,
`features/controller/server/convergence_signal.go`).

`queries.SIGNAL_TENANT_LABEL` records the tenant label of every metric the
catalog reads (all `None` today). The catalog check fails when a query reads a
metric missing from that table, and, for a metric that has a label, when the
selector lacks `<label>!="${load_tenant}"` (gate, chaos) or
`<label>="${load_tenant}"` (load) on any use. The selector is parsed into
whole matchers (a label name must match exactly, so `xtenant` is not
`tenant`; any whitespace around the parts is allowed), and a selector that
does not parse is refused. Every metric name in the PromQL
counts, whatever its prefix (a histogram's `_bucket`, `_sum` and `_count`
series map to the histogram). A `__name__` matcher, or a selector with no
metric name in front of it, is refused: either could read any metric, so no
table entry could vouch for it. `testcell queries isolation` prints the state
of each query:

| Query | Metrics | State |
|---|---|---|
| `gate.controllers_up` | `up` | controller only |
| `gate.leadership_changes` | `cfgms_leadership_changes_total` | controller only |
| `gate.revision_converged` | `cfgms_build_info` | controller only |
| `gate.storage_connected` | `cfgms_storage_connected` | controller only |
| `gate.storage_probe_failures` | `cfgms_storage_probe_failures_total` | controller only |
| `gate.unplanned_restarts` | `cfgms_process_start_time_seconds` | controller only |
| `chaos.storage_connected_majority` | `cfgms_storage_connected` | controller only |
| `gate.stewards_heartbeat_fresh` | `cfgms_stewards_heartbeat_fresh` | **mixed**: virtual stewards count toward `min_stewards` |
| `chaos.stewards_heartbeat_fresh` | `cfgms_stewards_heartbeat_fresh` | **mixed**: same |
| `gate.command_failure_ratio` | `cfgms_command_completion_seconds` | **mixed**: synthetic `sync_config` commands of `config_push` batch jobs count in both terms |
| `gate.transport_delivery_failures` | `cfgms_transport_delivery_failures_total` | **mixed** |
| `load.stewards_heartbeat_fresh` | `cfgms_stewards_heartbeat_fresh` | **mixed**: real stewards included |
| `load.command_completion_p95` | `cfgms_command_completion_seconds` | **mixed**: `sync_config` fed by `config_push` batch jobs; `sync_dna` and `execute_script` empty until cfg-is/cfgms#6518 |
| `load.config_convergence_p95` | `cfgms_config_convergence_seconds` | **mixed** |
| `load.api_request_p95` | `cfgms_api_request_duration_seconds` | **mixed**: every caller |
| `load.api_5xx_ratio` | `cfgms_api_requests_total` | **mixed**: every caller |

"Controller only" signals describe the controller node itself, so the load
tenant has no share in them. "Mixed" signals count real and synthetic activity
together and cannot be split by any query. The most important consequence:
while virtual stewards are connected, `gate.stewards_heartbeat_fresh` can pass
with every real steward offline. So that query answers only "how many stewards
heartbeat", a load figure counting virtual and real stewards together; whether the
real stewards are back is answered by `deploy stewards`
([Real stewards after a deploy](#real-stewards-after-a-deploy)), which names each
one from the composition. Until the product exports a tenant-scoped signal (a
product gap), set `min_stewards` to at least the number of virtual stewards plus the
real stewards that must stay up, and read load regressions as regressions of the whole cell
under load, not of the load tenant alone.

## Tests

From a cfgms checkout (tooling at `.claude/tooling`):

```
for t in .claude/tooling/testcell/tests/*_test.py; do python3 "$t"; done
```

`scripts/tests/run-tooling-tests.sh` runs them as `test_testcell` (group
`devinfra`).
