# testcell/load: virtual stewards and synthetic load

The cfgms-tooling half of cfg-is/cfgms#5981: continuous synthetic load against a
test cell, using the real release steward in small containers. Nothing here names a
real host, address or key.

## Status

| Criterion | Part | State |
|---|---|---|
| 1 | Virtual steward image (`image/`): release steward + launcher, no build of its own | done |
| 4 | Footprint sampler (`footprint.py`) and a first measurement | done (first figure below) |
| 3 | Cell composition (`cell.py`): N virtual stewards with pinned MACs and persistent state, plus the cell's real stewards | done |
| 7 | Dedicated tenant, its own registration token, steward tags (`cell.py tag`) | done |
| 2 | Workload scenarios (`driver.py`, `scenarios.py`): CLI reads, config push, drift, grant reads, web sessions, grant workflow runs | partial: no live queries (an open founder decision, below) and no library script runs (no fenced grant path on cfgms main; see the `workflow_run` contract) |
| 5 | Runner (`driver.py run`, `driver.py cycle`): restart-safe across deploys, results keyed by revision; systemd units, kill switch, retention, deploy pause | done; the units not yet run on a live harness host |
| 6 | One compare and alerts (`driver.py compare --alert`): driver step results and the Prometheus `load` queries, one verdict | done; the Prometheus part not yet run against a live cell |

Live queries are deliberately not part of the load mix: there is no unattended
path for them, and whether there should be is an open founder decision.

## Virtual steward image

`image/Containerfile` wraps the artifacts the deploy pipeline already produced:
`cfgms-steward`, `cfgms-steward.sig` and `cfgms-steward-launcher`. The build context is
the artifact directory plus `image/entrypoint.sh` and `image/verify_steward_sig.py`:

```
podman build --build-arg STEWARD_VERSION=<ver> \
  --build-arg PUBLISHER_PUBKEY=<base64 Ed25519 key baked into that steward build> \
  -t cfgms-vsteward:<ver> -f testcell/load/image/Containerfile <context-dir>
```

A first build stage verifies the steward's publisher signature over the canonical
steward-binary message (`<sha256>|<version>|linux|amd64`) and the build fails if it
does not verify; only the verified binary is copied into the image. The signature file
may be raw 64 bytes (the product signer's form) or base64url text. A key that cannot
anchor trust (the all-zero placeholder of builds without a publisher key, or any other
small-order point) is refused, as the steward itself refuses it. The base image is
pinned by digest and the packages by version. The image carries no system CA bundle.

The entrypoint refuses to start without the controller CA mount, a registration token,
or an `https://` controller URL without whitespace. It seeds the launcher's install
root once, installs the controller CA, copies the token into a root-only file, and
execs the launcher, which stays the container's PID 1 and supervises the steward.

### What each container needs

| Input | How | Why |
|---|---|---|
| Registration token | secret mounted at `/run/secrets/regtoken` | the steward reads it from a root-only regular file; the entrypoint copies it. Never in argv or logs |
| Controller CA | read-only mount at `/run/vsteward/controller-ca.crt` (required) | install-pinned trust; the image has no system CA bundle to fall back to |
| `VSTEWARD_CONTROLLER_URL` | env | release builds bake no controller URL |
| `/var/lib/cfgms` | named volume per steward | identity and certificates; an empty dir enrolls a new device |
| `/opt/cfgms` | named volume per steward | versions the controller pushes survive a restart |
| MAC address | `--mac-address`, fixed per steward | a kept identity with a new MAC fails the provenance check and re-enrolls as a clone |
| Run as root | default | a non-root steward always reports degraded. Under rootless podman (the unattended setup) this is root inside the container's user namespace, mapped to the account that owns the containers |

### Traps found running it

- **MTU.** On a container host whose uplink MTU is below 1500 (seen on a WSL2-backed
  podman machine: 1280), the controller's 1280-byte QUIC datagrams (1308 bytes on the
  wire, don't-fragment set) are dropped when forwarded into the container. The steward
  then waits in the QUIC dial. Run the containers on a network created with
  `--opt mtu=1500` on an uplink that carries 1500, or raise the host uplink MTU.
- **Approval.** Registration admission is IP-trust by default, so a new virtual steward
  waits for approval. Approve it by pending ID, or trust the harness host's source range
  for the load tenant only.
- **Token lifetime.** A token created without an explicit lifetime expires after 15
  minutes. Create the load tenant's token with an explicit lifetime.

## Cell composition

`cell.py` keeps the virtual stewards of one cell matching a composition file that
lives on the harness host (the format is in the module docstring; it names the
controller, the CA path, the token secret, the load tenant, the tags, the real
stewards that share the cell and the controller CLI used for tagging).

```
python3 testcell/load/cell.py --composition /etc/cfgms-testcell/cell.json plan
python3 testcell/load/cell.py --composition /etc/cfgms-testcell/cell.json up
python3 testcell/load/cell.py --composition /etc/cfgms-testcell/cell.json status
python3 testcell/load/cell.py --composition /etc/cfgms-testcell/cell.json tag
python3 testcell/load/cell.py --composition /etc/cfgms-testcell/cell.json down
```

- Steward `i` is always the container `<prefix><i:03d>` with the same MAC and the same
  two named volumes, so `up` after an image change recreates the container and the
  steward reconnects with its existing identity; no re-enrollment, no approval.
- Only containers labelled `cfgms.testcell=vsteward` (which `up` sets) are started,
  stopped, recreated or counted. A container with a member's name but without the
  label is reported as a conflict and never touched; `up` then exits 1.
- `up` creates the network with the composition's MTU if it is missing, starts stopped
  stewards, recreates stewards whose image ID differs from the composition image's, and
  runs containers with `--restart always`. Stewards beyond `count` are reported as
  surplus and never removed; `down` stops and keeps everything. If an action fails, `up`
  reports the actions already done and the error.
- `status` reads each steward's enrolled identity (steward ID, tenant) and, while it
  waits for approval, its pending registration ID from the steward's pending-state file
  (only that field is read out; the file also holds the CSR key).
- **Approval stays manual.** `cell.py` approves nothing: an operator approves each
  pending ID (`cfg registration approve <pending-id>`), or the load tenant trusts the
  harness host's source range.
- `tag` adds the composition's tags to an enrolled virtual steward only when both the
  steward's own identity and the controller (`cfg steward status --json`) place it in
  the composition's `load_tenant`; anything else is skipped and reported. Together with
  the dedicated tenant and its own registration token, the tags make virtual stewards
  identifiable as synthetic with existing product mechanisms.
- `real_stewards` are what `testcell deploy stewards` checks after a deploy: it asks
  the controller about exactly those IDs (`steward status id:<a>,<b>,... --json`) and
  names each one that is not connected or cannot be read. That check answers "are the
  real stewards back"; the count-based `gate.stewards_heartbeat_fresh` and
  `load.stewards_heartbeat_fresh` count virtual and real stewards together and stay a
  load figure ([`../README.md`](../README.md#real-stewards-after-a-deploy)).

## Load driver

`driver.py` runs workload scenarios against the controller through the controller CLI
named in the composition's `controller_cli`, and appends one JSON line per step to
`<results_dir>/load-YYYYMMDD.jsonl`:

```
{"revision": "<deployed controller revision>", "scenario": "config_push", "step": "upload",
 "ok": true, "ms": 664, "detail": "", "ts": "2026-11-29T23:27:43Z"}
```

Settings live in the composition under `load` (format in the module docstring). The
deploy pipeline writes the deployed revision to `revision_file`; the driver only reads
it, and records `unknown` if it cannot.

```
python3 testcell/load/driver.py --composition /etc/cfgms-testcell/cell.json run [--once]
python3 testcell/load/driver.py --composition /etc/cfgms-testcell/cell.json report
python3 testcell/load/driver.py --composition /etc/cfgms-testcell/cell.json compare [--alert]
python3 testcell/load/driver.py --composition /etc/cfgms-testcell/cell.json cycle
python3 testcell/load/driver.py --composition /etc/cfgms-testcell/cell.json prune-results --keep-days N
```

| Scenario | Default | Steps |
|---|---|---|
| `api_reads` | yes | `steward status id:<target ids>`, `steward list`, `steward dna` for one target steward (rotating) |
| `config_push` | yes | `config upload` of one file resource to every target steward, then `job submit --selector id:<target ids>`, polled until the job ends; the `job` step is ok only when the job completed, and fails without polling when the job's target count differs from the fence. Once the job ends (completed or not), the `converge` step reads `steward dna <id selector> --json` every 5 seconds, naming only the stewards still pending, until each one's DNA shows the pushed file: the file module's observed `content` equal to this cycle's marker, `mode` `0644` and `state` `present`. One row per steward: ok with the time from the job submit to the first read that showed it (an upper bound: polling starts only once the job has ended), or failed after `config_push.converge_seconds` (default 120, 10 to 3600) with the steward ID and what still differs. The CLI output is parsed whatever its exit code, since `steward dna` exits non-zero when one steward's read fails but still prints the others, and each entry's `success` field decides. A job that never ended is not checked. Known product gap: after a `sync_config` apply the steward's module DNA holds the state read before the change, so the pushed content appears only after a later full convergence pass. With `config_push.converge_known_gap` set to the issue that tracks it (for example `cfg-is/cfgms#1234`; default null), a steward whose only difference is the content gets a `not_measured` row instead of a failure. That row is never ok, never a sample, error or latency in `report` or `compare` (counted as `not_measured`), and `cycle` prints one `LOAD NOTE ... not measured, known gap ...` line for it instead of a `LOAD FINDING`. A wrong mode, a missing file or no DNA read stays a failure, and so does a steward whose latest DNA read failed (its reason gets "; the latest DNA read failed"): only a steward that still answers with an earlier content is the known gap. The marker content is unique per push: revision, cycle number, UTC time and a random nonce |
| `drift` | no | Hand-made drift, then the time until the steward corrects it. Runs after `config_push` in the same cycle (the composition must list `config_push` first). One target steward per cycle, by rotation; its container comes from the cell's own status rows and must carry the cell label. A steward whose `config_push/converge` row in this cycle was not ok is skipped: one `inject` row in the `not_measured` state (a `LOAD NOTE` line, not a finding), nothing changed. `inject`: reads the marker file's mode inside the container (`podman exec <name> stat -c %a -- <path>`), and when it is the pushed `644`, sets it to `600` (see Safety for the exact call); the content is not touched. A file that is missing or not at `644` beforehand is a failed `inject` row and nothing is changed. `corrected`: reads the mode from the container every 5 seconds until it is `644` again: ok with the time from the change, or failed after `drift.correct_seconds`, after which the driver sets `644` itself so the cell is not left drifted (also on an error or SIGTERM; see Safety). Both failures are `LOAD FINDING` lines in `cycle`. The evidence is the file inside the container, not a steward-reported value, and only an octal mode is ever quoted. The file module has no monitor (only Hyper-V modules implement one on develop), so the correction comes from the steward's scheduled convergence pass, which runs every `converge_interval` (default 30 minutes). `drift` therefore needs `config_push.converge_interval` (30s to 10m, for example `"60s"`), which `config_push` writes into each steward's pushed config as `steward.converge_interval`; a steward applies a changed interval at once. `drift.correct_seconds` (default 150, 45 to 1800; `drift` takes no other key) must be at least that interval plus 15 s and less than `interval_seconds`, and `config_push.timeout_seconds + converge_seconds + correct_seconds + 300`, plus the timeouts of any other enabled scenario with a long wait (see Cycle budget under Safety), must stay below the load unit's `TimeoutStartSec` (1200 s). The 300 s is a rough margin, not a measured bound: the other scenarios' API reads, the uploads and the cell status read are not counted, so a cell running many of them should leave more room. With the defaults (`timeout_seconds` 300, `converge_seconds` 120), a `10m` interval needs a `correct_seconds` of at least 615, and 300 + 120 + 615 + 300 = 1335 is refused: lower the push timeouts or use a shorter interval. Keep `converge_seconds` at or above `converge_interval` too: a steward whose DNA has not shown the pushed file within `converge_seconds` is `not_measured` for `drift` in that cycle, and with a shorter `converge_seconds` that will often be the case. The time measured is mostly where the steward was in its interval when the change was made, so expect it to spread from 0 to the interval. Detection on the controller side is not measured: the controller's compliance and drift views (`GET /api/v1/stewards/{id}/compliance`, `/api/v1/entities/drifted`) have no controller CLI command |
| `api_read` | no | as the automation grant: `run_begin` on the load tenant, `stewards`, `steward` and `steward_dna` for one target steward (rotating), `run_end` |
| `web_session` | no | `session`: one `steward status id:<target ids>` call through `controller_cli` with its `--authenticator` replaced by `load.web_session.authenticator`, so the step is a full web-session ceremony (csrf, passkey login, the read, logout) for a second identity |
| `workflow_run` | no | as the grant: `run_begin` on the load tenant, `start` one pinned, approved workflow version (`POST .../runs/{run}/workflows/{name}` with `load.workflow_run.version` and a fresh per-cycle nonce as the `load_nonce` input), `completed` (the execution is read every 5 seconds until it ends; ok only when it ended `completed` and its variables carry this cycle's nonce, so an earlier execution never passes; failed after `load.workflow_run.timeout_seconds`, default 120, 30 to 600, and counted in the cycle budget; each read's HTTP timeout is cut to what is left of it), `run_end`. `load.workflow_run.version` is the exact version as the controller writes it, with no leading zeros (`1.0.0`, not `01.0.0`). A failed `start` or `completed` is a `LOAD FINDING` line in `cycle`. Only a known status word, a controller error code or a fixed reason is ever quoted, never a value the workflow produced. The workflow has to exist and be approved first; see the `workflow_run` contract below |

- **Restart-safe.** `run` keeps no state: every cycle reads the revision and the cell
  afresh, and results are append-only. A failing step (for example during a
  controller deploy) is recorded and the loop continues.
- **Authentication.** With a software authenticator in `controller_cli`, every step
  is one passkey login, which is how agent automation uses the CLI today.
- **Compare.** `compare` is the one load compare of the cell: the driver's step
  results and, as `load.prometheus_compare` sets, the Prometheus `load` queries
  ([Regression baselines](#regression-baselines-criterion-6)), in one verdict. For the
  steps, the candidate is the revision with the most recent result, which is the one
  running now, also after a rollback. The baseline is the other revision with at
  least `min_samples` whose results are most recent. A step regresses when:
  - its error rate rises by more than `max_error_rate_increase`;
  - its p95 latency grows by more than `max_p95_ratio` and by more than
    `min_p95_delta_ms` milliseconds (default 25), so a fast step's few ms of jitter
    (21 ms to 32 ms on a DNA read) is not a regression. This means a step whose
    baseline p95 is 25 ms or less can grow by up to 25 ms unflagged, whatever the
    ratio (10 ms to 35 ms is 3.5x and still OK); its compare line ends with
    `under the 25 ms floor`. `min_p95_delta_ms: 0` restores the ratio-only test.
    The median must also have grown past the same two limits, or the share of slow
    samples must be higher than chance explains (see **Chance** below); or
  - it ran on the baseline and never on the candidate.

  **Small samples.** Below 20 latency samples, a nearest-rank p95 is the slowest
  sample, so one slow call would be a regression. Once-per-cycle steps have about
  12 to 20 samples per build. So when a side has fewer than 20 samples, its p95 is
  taken with the single largest sample dropped: it takes two slow samples to move
  it. Below 3 samples nothing is dropped (dropping one of two would report the
  faster one). From 20 samples up, it is the plain nearest-rank p95. Both sides
  follow the same rule; each p95 line shows `n` and the rule used (`nearest-rank`
  or `largest dropped`) for both sides, or `no latency samples` for a side whose
  rows all failed. `min_samples` is unchanged.

  **Chance.** Some steps have a slow tail on every build: about 5% of the
  `api_read/stewards` reads take over 250 ms, with an unchanged median. Two of them
  in a build with 14 samples move its p95. So a p95 that grew past the limits above is
  a regression only in one of two cases:
  - the median grew past the same two limits (ratio and `min_p95_delta_ms`): most calls
    are slower. The line then ends with both medians; or
  - more samples are over the p95 limit than chance explains: compare counts them on
    both sides and takes Fisher's exact test, one-sided, with a limit of 1%. The line
    shows the counts, for example `over 296 ms: 0 of 10 -> 2 of 14`.

  Any other p95 growth is a note that ends with `which chance can explain`.

  What these rules cannot see:
  - a slowdown in half of the calls or fewer, until there are enough samples. Against
    0 of 10, 6 of 14 slow calls are a note, however slow they are, and 7 of 14 are a
    regression. With 4 successful samples on each side only the median can show one;
  - a slowdown of every call near the ratio limit: the sampled median can stay under it;
  - a slowdown carried by exactly one successful sample of a step with fewer than 20
    samples, for example a single 30-second hang of a once-per-cycle step that still
    completed.

  A call that fails is a different
  case: a CLI call that exits non-zero, cannot start or passes its timeout
  (120 seconds per CLI call, `Context.cli`; the job deadline for `config_push/job`)
  is recorded as a failed row, and failed rows count through the error-rate rule.
  Below 20 samples one failed row is more than 5% of the step, so with the default
  `max_error_rate_increase` of 0.05 a single failure is a regression.

  Outcomes:
  - Each regression that counts prints a `LOAD REGRESSION` line, and the exit
    code is 3.
  - When a part that counts cannot be judged, it prints `LOAD INSUFFICIENT` with
    the reasons and exits 4, never `LOAD OK`. For the steps: no step has enough
    samples on both revisions, for example right after a deploy. For Prometheus
    in `enforce`: see the rules below.
  - Otherwise `LOAD OK` and exit 0.
  - Torn or unreadable result lines are skipped and reported as `LOAD NOTE`.
- **Alerts.** With `--alert`, regressions raise a `warning` in the cell's alert sink
  (`load.alert_sink`, the same `alerts.jsonl` the deploy agent uses). The key is
  `load-regression:<candidate>:<baseline>` for steps and series alike, so one bad
  revision pair is one alert whose evidence lists every finding; a series that lost
  its data raises `load-data-lost:<candidate>:<baseline>`. While an alert is open, a
  repeated compare returns it instead of raising another. Series findings raise
  alerts only with `load.prometheus_compare` `enforce`; `measure` raises none. Load
  alerts are warnings and never page.
- **Live queries** are not part of the mix.

`api_read` and `workflow_run` need `load.grant`. It has `api_url`, `credential`, and an
optional `ca_file`, which defaults to the composition's `controller_ca`. Every new
section is validated strictly: unknown keys, missing fields and out-of-range values
are errors.

### Grant credential

The automation grant credential is never a file in cleartext. `load.grant.credential`
names where the OS keeps it. The driver reads it from there on every cycle, holds it
in memory only, and sends it only as the `Authorization` header. The loader
(`testcell/credstore.py`) is the same one the scrape relay uses.

- **Windows:** `{"windows_target": "cfgms-load-grant"}`, a generic credential in the
  Windows Credential Manager of the account that runs the driver. Store it as that
  account with `cmdkey /generic:cfgms-load-grant /user:load-grant /pass`. With `/pass`
  and no value, cmdkey prompts, so the secret is not in the command line or history.
- **Linux:** `{"systemd_credential": "load-grant"}`, an encrypted systemd credential.
  1. Encrypt it once:
     `systemd-ask-password "grant credential:" | systemd-creds encrypt --name=load-grant - /etc/credstore.encrypted/load-grant`
  2. Give the driver's unit `LoadCredentialEncrypted=load-grant:/etc/credstore.encrypted/load-grant`.

  systemd then decrypts it into `$CREDENTIALS_DIRECTORY` for the unit's lifetime
  only. Outside such a unit (for example `run --once` by hand), wrap the command in
  `systemd-run --uid=<driver account> --pipe --wait -p LoadCredentialEncrypted=...`.
  Without `--uid`, it runs as root, and the CLI then looks for root's software
  authenticator.

  The reader accepts only what systemd delivers:
  - The directory must be a directory that nobody can write to, its owner included.
    systemd leaves it read-only (0500), also when it falls back to a plain directory.
    So `CREDENTIALS_DIRECTORY` cannot be exported by hand over a file you wrote
    yourself: run by hand only through `systemd-run ... -p LoadCredentialEncrypted=`
    as above.
  - The file must be a regular file, not a symlink or FIFO, and at most 4096 bytes.
  - It must be owned by the driver's account or by root.
  - It must have no "other" permission bits. Group bits are allowed only through an
    ACL that names the driver's account and grants no group anything. That is how
    systemd shares a root-owned 0400 file with a unit's `User=`.

  A cleartext file someone made readable (for example 0644) is refused.

A composition that still has the old `load.grant.credential_file` is refused when it
loads, and the message names the two options. `ca_file` is the controller's CA
certificate: it is public and not a secret, so a plain file is right for it.

### Safety

- **Container changes.** The only change the driver makes inside a container is the
  `drift` scenario's `chmod` of the `config_push` marker file (`base_path/file_name`,
  both validated), and setting it back. It runs only on a fenced steward's own
  container: exactly one status row that is declared, in the load tenant and named
  with the cell's prefix may report the steward ID. It runs only after the cell label
  is checked on that container (`cell.Podman.chmod`) and after the kill switch is
  checked. The modes are octal strings checked before the call, and every podman call
  is an argument list with a timeout. The chmod is one `podman exec` of `find <path>
  -maxdepth 0 -type f [-perm <from>] -exec chmod <mode> {} ; -print`, so a symlink
  at the path is never followed by the type test and the drift itself changes the
  file only while it is at the pushed mode. Limits: the label check and the exec are
  two podman calls, and inside the exec `find`'s type test and `chmod`'s own lookup
  are two steps. Each gap is reachable only by something already in control of the
  podman host or of that container.
- **Restore.** Whatever ends the `drift` wait other than a correction (the deadline,
  an error, or SIGTERM from the unit's stop or timeout), the driver sets the pushed
  mode back after a kill switch check and records why, and whether the restore
  worked, in a failed `drift/corrected` row. On SIGTERM, `cycle` still writes the
  rows taken so far (after the usual deploy check), prints the finding and exits 1
  without a compare. SIGTERM from the start of the drift chmod on is covered. A
  SIGTERM during the restore does not abort it: it is noted, and once the mode is
  back it ends the cycle the same way (unless one is already ending it). The
  restore's podman calls (label check and exec) are bounded at 20 s each, inside the
  unit's `TimeoutStopSec=90s`. `run` exits 1 on SIGTERM during `drift`. An error
  during the wait is one failed `drift/corrected` row naming it. A failed or
  interrupted drift chmod (a timeout may already have changed the mode) also sets
  the pushed mode back, but only while the file is at `600` (the drift took
  effect); a file someone else changed meanwhile is left as it is. It is one failed
  `drift/inject` row saying why and whether the restore worked; when the drift never
  took effect it says "the drift did not take effect; nothing to restore". A SIGTERM
  that lands in the instant between the wait ending and the restore's deferral being
  installed does not skip the restore: it runs, then the cycle ends. If the restore's
  row cannot be written after a SIGTERM was noted, the cycle still ends on the
  SIGTERM (the write error is chained to it). With no fenced
  targets, `drift` does nothing and records nothing. The steward's own convergence pass would also correct the
  mode within one `converge_interval`.
- **SIGTERM in any scenario.** Every scenario runs with SIGTERM raising `Terminated`
  (`term.py`), so a stop mid-scenario still runs its cleanup: the drift restore
  above, and for `api_read` and `workflow_run` the grant run's `end`
  call and its `run_end` row (one HTTP call, at most 30 s, inside `TimeoutStopSec`).
  A SIGTERM during that `end` call is noted and ends the cycle after it, including
  one handled while the previous SIGTERM handler is put back. The run is ended
  whenever the run `begin` call returned its ID, also when the stop or an error
  comes while `run_begin` is recorded. A stop inside `begin` itself, after the
  controller opened the run but before its ID came back, leaves that run open until
  the controller ends it (after an hour). `cycle`
  then writes the rows taken so far and exits 1 without a compare.
- **Cycle budget.** `load_settings` adds every enabled scenario's longest wait
  (`config_push.timeout_seconds + converge_seconds`, `drift.correct_seconds`,
  `workflow_run.timeout_seconds`) plus a 300 s margin, and refuses a composition
  whose sum is not below the unit's `TimeoutStartSec` (1200 s). The margin is a
  rough allowance for the reads, uploads and the cell status read, not a measured
  bound.
- **Target fence.** Every scenario takes its targets from `fence.py` only. A steward
  is a target only when the composition declares its container, the steward's own
  identity names `load_tenant`, the controller places it in `load_tenant` (one
  `steward status id:<candidates> --json` call per cycle), and it is not one of the
  composition's `real_stewards`. A steward whose controller rows disagree on the
  tenant confirms nothing. A failed confirmation gives no targets and is recorded as
  `cell/targets`.
- **Selectors.** Every selector a scenario sends is `id:<a>,<b>,...` for exactly the
  fenced stewards (`fence.target_selector`; the controller's selector grammar takes a
  comma list in its `id` term, cfgms `features/controller/fleet/selector/selector.go`).
  No scenario targets by tag, so a tagged steward outside the fence is never reached.
  `load.job_selector` is still validated so existing compositions load, but nothing
  uses it. An empty fence means no action at all in any scenario, recorded once as
  `cell/no_targets`. Each ID must match the steward ID pattern before it goes into
  a selector.
- **One confirmation per cycle.** Targets are confirmed once at the start of each
  cycle. A steward moved out of the load tenant between that confirmation and a
  submit is still targeted by its ID in that cycle. `config_push` follows its job
  only when `job submit` prints exactly one `Target count: <n>` line and `n` equals
  the fence size. A missing, malformed or different count fails the `job` step and
  stops polling, but it does not cancel the job already submitted.
- **Kill switch.** `load.kill_switch` (required) is the cell's kill switch file
  (`testcell kill on`). It is checked before every controller call and before each
  change the `drift` scenario makes inside a container (its chmod and its restore);
  the `drift` scenario's `stat` reads of the file mode run without it. Only a confirmed
  absence means go: a present file or any failure to look stops the cycle, recorded
  once as `cell/kill_switch`. The one call made after a stop is the grant's run end.
  The driver reads the switch through `cellstate.KillSwitch.probe()`, the same reader
  the deploy agent and `testcell kill status` use, with lstat semantics: any entry at
  the path, a symlink whose target is missing included, means engaged.

  The switch stops the driver's next action. It does not cancel work the controller
  already accepted:
  - A `config_push` batch job runs on. The product has no command or route to cancel
    a batch job: cfg has only `job submit` and `job status`, and the controller's
    `/api/v1/jobs` routes are list, create and get (cfgms
    `features/controller/api/routes_jobs.go`). The job only writes the marker file on
    the fenced stewards.
- **Children.** Every controller CLI and podman child runs without stdin and with a
  timeout. Both get an allowlisted environment (`cell.CHILD_ENV_NAMES` plus `XDG_*`
  and `LC_*`): profile, OS secret storage, proxy and podman connection variables, and
  only `CFGMS_API_URL` from the cfg CLI's own. So `CFGMS_TLS_INSECURE*`, tokens and
  API keys never reach a child. A `controller_cli` with `--tls-insecure` is refused
  when the composition loads.
- **Explicit identity.** `controller_cli` must name the identity it acts as, exactly
  once, with `--authenticator <name>` or `--bundle <path>` (either flag also as
  `--flag=value`). The composition is refused when it loads if it does not, if
  either flag appears more than once (cfg uses the last value), if a value is empty,
  or if it passes `--no-bundle`. The values of value-taking flags such as `--output`
  are skipped, so they are never read as an identity flag (`cell.VALUE_FLAGS`).
  Neither `CFGMS_AUTHENTICATOR` nor `CFGMS_ADMIN_BUNDLE` reaches a child.
  - What this guarantees: `--authenticator` is the only credential cfg uses for the
    call (cfgms `cmd/cfg/cmd/client_helpers.go`, `resolveSessionOrBundleClient`).
  - What it does not guarantee: with `--bundle`, cfg treats the path only as its
    first candidate. If the file is missing when the call runs, cfg goes on to the
    default bundle paths (`findBundlePath`). The driver checks that the path is an
    existing regular file at load time and again before every cycle. If the check
    fails, the cycle stops with a `cell/identity` row and makes no CLI call. A file
    removed during a cycle can still let cfg fall through. Prefer `--authenticator`.
  - The `web_session` copy of `controller_cli` must name exactly its own
    `--authenticator`; a `--bundle` `controller_cli` is refused for `web_session`.
- **Grant credential.** Read from the OS credential store into memory only (see
  "Grant credential" above). It is sent only as the `Authorization` header, and never
  appears in argv, a result row, an error message (or any exception chained to one),
  a repr or a log. Result details are redacted: grant credentials, bearer tokens,
  cookie values and csrf tokens.
- **HTTP.** `https://` only, verified against the CA; redirects are refused (urllib
  would otherwise resend the `Authorization` header); timeouts on every call; a
  controller that drops the connection mid-response is a failed step.

`cell/status`, `cell/targets`, `cell/kill_switch`, `cell/no_targets` and `cell/identity` are recorded
only on failure, so `compare` does not count their absence on the candidate as a
regression.

### `workflow_run` contract

`workflow_run` is not in the default scenarios. It runs through the automation grant's
workflow route, which starts only a pinned version that is approved for automation
(cfgms `features/controller/api/handlers_automation_workflow_run.go`), so an operator
sets it up once:

1. **The workflow.** It declares one string input, `load_nonce`, and only steps that
   restricted automation allows and that have no side effect outside the run, for
   example a single `delay` step (cfgms `features/workflow/engine_restricted.go`).
   It must set `preapproved_for_automation: true`: a grant start of a version without
   it answers `409 APPROVAL_PENDING`, whatever the library mode (cfgms
   `features/controller/api/content_approval_evaluator.go`, `EvaluateWorkflow`).
   Give `load_nonce` a default of `""`: `cfg workflow run` stores the definition and
   then starts it with no inputs, and a required input would fail that start. The
   file may be flat or nested under `workflow:` (cfgms `cmd/cfg/cmd/workflow.go`,
   `parseWorkflowFile`). For example:

   ```yaml
   workflow:
     name: cfgms-load-workflow-check
     version: 1.0.0
     preapproved_for_automation: true
     inputs:
       - name: load_nonce
         type: string
         default: ""
     steps:
       - name: pause
         type: delay
         delay:
           duration: 1s
   ```

2. **Store it** in the load tenant's library or an ancestor's, no higher than the
   tenant of the grant: the route resolves the name from the run tenant up to the
   grant's tenant. Storing a workflow needs a presence check, which the load CLI
   identity cannot pass (`webauthn:assert-presence`), so an operator does it, for
   example with `cfg workflow run <file>` (which also runs it once).
3. **Approve that version for automation** (`cfg automation pending --kind workflow`,
   then `cfg automation approve workflow <name> --version <v> --approval-hash <hash>`;
   approving needs a presence check). Under the `signed` library mode the version
   also needs a publication (`cfg workflow publish`).
4. **Point the driver at it**: `load.workflow_run` with `workflow` and the exact
   `version`; the driver never asks for the latest. Changing the workflow means a
   new version, a new approval and a new `version` here.

Until then the `start` step fails with the controller's code (for example
`WORKFLOW_NOT_FOUND`, `CONTENT_NOT_APPROVED` or `APPROVAL_PENDING`) and nothing runs.

**No library script load.** The load driver does not run library scripts. A grant
cannot start the reserved `script-run-<id>` workflow: `EvaluateWorkflow` needs
`preapproved_for_automation`, and the reserved content never carries it (a copy that
adds it has another content hash and is refused with `SCRIPT_RUN_WORKFLOW_RESERVED`).
A grant can run a library script as a restricted script step of an opted-in
workflow, but that step takes its devices only from literal `devices` or
`device_filter` in the workflow content: a restricted step refuses `target_input`
(cfgms `features/workflow/nodes/script_node.go`, `restrictedStepKeys`). So the driver
cannot hand it the fenced targets of a cycle. Do not point `workflow_run` at a
workflow with a script step: its devices would come from the workflow, outside the
target fence. Fenced script load needs a product change first: a grant path that
takes the targets as a run input.

### Unattended runs

The unattended runner is `driver.py cycle`, started by a systemd timer on a Linux
harness host. See [Running unattended](#running-unattended) for the units and how
to operate them. On Windows, a scheduled task that starts the same command every
`interval_seconds` does the same job, without the systemd hardening and credential
handling.

### First live run

One cycle against the lab controller cluster, 10 virtual stewards, develop f6b024c1:

| Step | Result |
|---|---|
| `api_reads/*` (3 calls) | ok, 581 to 697 ms each, including one passkey login per call |
| `config_push/upload` (10 calls) | ok, 628 to 692 ms each; every steward applied the file in about 1 ms |
| `config_push/job` | failed: the job paused with all 5 stewards of the first wave counted as failed, although each applied the configuration (cfgms #6535) |

## Running unattended

The units are in [`../deploy/systemd/`](../deploy/systemd/). They run the one runner,
`driver.py`, and add no scheduler of their own.

| Unit | Kind | Does |
|---|---|---|
| `cfgms-testcell-load.timer` | timer | starts the load service 2 minutes after boot, then every 300 s (`OnUnitActiveSec`, plus up to 15 s random delay) |
| `cfgms-testcell-load.service` | oneshot | `driver.py --composition /etc/cfgms-testcell/cell.json cycle` as `cfgms-testcell` |
| `cfgms-testcell-retention.timer` | timer | daily (`Persistent=true`: a day missed while the host was down runs at boot) |
| `cfgms-testcell-retention.service` | oneshot | `driver.py prune-results --keep-days 30`, then `testcell baseline prune --keep-days 30` |
| `cfgms-testcell-relay.service` | long-lived | the scrape relay, `Restart=on-failure` every 10 s, at most 5 starts in 10 minutes; exit 2 (configuration error) is not restarted |
| `prometheus.service.d/cfgms-testcell.conf` | drop-in | the same restart policy for the distribution's `prometheus.service` (the local Prometheus at `prometheus_url`) |

### What one cycle does

`cycle` is `run --once` plus `compare --alert`, with the deploy and kill-switch checks
around them:

1. Read both kill switches: `load.kill_switch` and the testcell `<state_dir>/KILL`
   (normally the same file). Engaged, or unreadable: print one line, exit 0. No
   controller or podman call, no row, no compare, no alert.
2. Check that no deploy holds the cell ([below](#deploys)). Held: print one line, exit
   0 (or 1 when the hold is stale). Nothing is called or recorded.
3. Run one cycle, as `run --once` does, with the cycle number taken from the clock.
   Its result rows are held in memory.
4. Check the deploy state again. If a deploy started (also one that already ended),
   or the running revision changed while the cycle ran, drop the rows: they are
   recorded against no revision. Print how many were dropped and why, then exit 0
   without a compare (exit 1 when the hold found now is stale).
5. Otherwise append the rows to `<results_dir>/load-YYYYMMDD.jsonl`, each with the
   time it was taken. If a kill switch was engaged meanwhile, stop here (exit 0).
6. Check the deploy state a third time. If it changed since the rows were taken,
   skip the compare (the rows stay: they were taken on a stable revision).
7. `compare --alert --candidate <the revision the rows were recorded on>`: the verdict
   lines and exit code are those of `compare`.

`cycle` needs `load.testcell_config` (the deploy state, the deploy marker and the
testcell kill switch) and `load.alert_sink`. Without either it exits 2.

### Exit codes and failures

| Exit | Meaning | Unit |
|---|---|---|
| 0 | `LOAD OK`; or skipped (kill switch, deploy in progress); or rows dropped because a deploy changed the cell during the cycle | success |
| 3 | `LOAD REGRESSION`: also raised in the alert sink | success (`SuccessExitStatus=3 4`) |
| 4 | `LOAD INSUFFICIENT`, for example right after a deploy | success |
| 1 | run-time failure: the cycle raised, results could not be written, the deploy state cannot be read, no running controller revision, `revision_file` holds no revision, or a deploy hold older than `load.deploy_max_seconds` | **failed** |
| 2 | composition or testcell config error | **failed** |

Verdicts are not unit failures, so a regression does not mark the unit failed and
cannot trip a start limit. A failed cycle does not stop the timer. The next tick is
the retry: the service has no `Restart=`, and nothing inside a cycle is retried
except the job status polls `config_push` already makes. A failed controller call
inside a cycle is a failed result row, not a unit failure. `TimeoutStartSec=20min`
bounds a cycle; a cycle still running at the next tick delays that tick, it does not
overlap it.

To read what happened:

```
systemctl list-timers 'cfgms-testcell-*'
systemctl status cfgms-testcell-load.service      # last result and exit code
journalctl -u cfgms-testcell-load.service -n 50   # "load: cycle ..." and LOAD lines
journalctl -u cfgms-testcell-load.service -g 'LOAD REGRESSION|skipped|discarded|failed'
systemctl --failed                                # exit 1 or 2, a timeout, a kill
python3 -I testcell/testcell.py --config /etc/cfgms-testcell/testcell.json alerts list
```

Every cycle prints one `load: cycle <n> ...` line: `skipped: <reason>`,
`discarded <k> result row(s) ...: <reason>`, `recorded <k> result row(s) on revision
<rev>`, or `failed: <reason>`.

### Deploys

A cycle must not record rows against a revision the controllers are not running, or
turn a deploy's failed calls into a regression. The checks read what the deploy
paths already write, plus one marker:

- **The deploy marker**, `<state_dir>/DEPLOYING`. A deploy path runs
  `testcell deploy begin --revision <commit> --by <who>` before it changes a
  controller or steward, and `testcell deploy end` when it is done, also after a
  failure or a rollback. While the marker is present, every cycle is skipped. A
  marker older than `load.deploy_max_seconds` (default 7200, 300 to 86400), or one
  with no readable start time, still skips the cycle but exits 1, so a deploy that
  died without `deploy end` shows as a failed unit instead of pausing the load
  silently.
- **The running revision.** The deploy state's `running.controller` (stamped by
  `testcell deploy running set` once every controller node runs the revision) must
  name the same revision as `load.revision_file` (an abbreviation of at least 7
  characters matches). While they differ, the deploy has not finished: the cycle is
  skipped, and after `load.deploy_max_seconds` since `running.since` it exits 1.
- **No change during the cycle.** The revision file, the running revision, its start
  time and the deploy generation are read before and after the cycle. Any difference,
  or a marker that appeared, drops the cycle's rows. The generation is a counter in the
  deploy state that every `deploy begin` raises under the state lock and nothing
  resets (`deploy end` leaves it). So a deploy that begins, fails, rolls back and ends
  while one cycle runs, leaving the marker gone and the revision unchanged, still drops
  that cycle's rows.

So the order a deploy path follows is:

```
testcell deploy begin --revision <commit> --by <who>
<roll out the controllers>
testcell deploy running set --component controller --revision <commit>
<roll out the stewards>
<write load.revision_file>
testcell deploy end
```

A path that writes no marker (and so raises no generation) is still caught when a
cycle spans the running-revision stamp or the revision file write. What it is not
caught for: a cycle that runs completely inside a controller rollout, before either
is written. Its failed calls
are then recorded against the old revision. That is why the marker exists. The
marker is a file rather than the deploy lock (`cellstate.DeployLock`), because a
deploy runs as several separate commands, often from another host, and a lock is
held by one process only.

The deploy path writes these files as the account that runs the units (for example
`sudo -u cfgms-testcell`, or over ssh as that account), so the files stay readable
under `UMask=0077`.

### Kill switch

```
sudo -u cfgms-testcell python3 -I /opt/cfgms-tooling/testcell/testcell.py \
  --config /etc/cfgms-testcell/testcell.json kill on --by <who> --reason <why>
sudo -u cfgms-testcell python3 -I /opt/cfgms-tooling/testcell/testcell.py \
  --config /etc/cfgms-testcell/testcell.json kill off
```

Engaged, every cycle is a no-op that exits 0 and logs `skipped: kill switch engaged`.
A cycle already running stops before its next controller call (see
[Safety](#safety)), keeps the rows it took and skips the compare. Retention skips too:
`prune-results` exits 0 and `baseline prune` exits 3, which the retention unit treats
as success. Releasing the switch needs nothing else: the next tick runs a cycle.
Keep `load.kill_switch` on the testcell `<state_dir>/KILL` file; `cycle` reads both
paths if they differ.

### Retention

- **Results files.** `driver.py prune-results --keep-days N` removes
  `load-YYYYMMDD.jsonl` files dated more than N days ago (N from 1 to 3650). It never
  removes a file that holds a row of the revision `compare` takes as its baseline or
  as its candidate; it asks `compare`'s own selection which those are. So a prune
  never changes what `compare` compares, also when the baseline's last day inside the
  window holds only a few of its rows. The cost: the files of the running revision
  and of the one before it stay until a later deploy moves them out of those two
  roles. It touches only regular files with that name pattern; a symlink or an
  unreadable file is reported and kept. Exit 1 when a file could not be removed.
- **Baseline store.** `testcell baseline prune --keep-days N`
  ([Repair and size](#regression-baselines-criterion-6)).
- **Journal.** The units write to the journal only; there are no log files. A cycle
  prints a few dozen lines at most. Bound the journal host-wide with a journald
  drop-in, for example `/etc/systemd/journald.conf.d/size.conf`:

  ```
  [Journal]
  SystemMaxUse=500M
  MaxRetentionSec=30day
  ```

Change `--keep-days` with a drop-in that clears and resets `ExecStart=` for the
retention service.

### Install

On the harness host, as root. The paths are the units' defaults; any other path
needs a drop-in (`systemctl edit <unit>`).

1. **Account.** A system account whose home is under the state directory, so the
   unit's `ProtectHome=` does not touch the cfg CLI's authenticator store or the
   account's container storage. It gets subordinate ID ranges for rootless podman
   (`useradd --system` allocates none) and lingering, so its user manager, and with it
   the podman socket and the containers, run without a login:

   ```
   useradd --system --user-group --home-dir /var/lib/cfgms-testcell/home \
           --shell /usr/sbin/nologin cfgms-testcell
   install -d -o cfgms-testcell -g cfgms-testcell -m 0700 \
           /var/lib/cfgms-testcell /var/lib/cfgms-testcell/home
   usermod --add-subuids 100000-165535 --add-subgids 100000-165535 cfgms-testcell
   loginctl enable-linger cfgms-testcell
   ```

   Pick ranges that no other account's `/etc/subuid` and `/etc/subgid` entries use.

   If the authenticator key is in the TPM, add the account to the group that owns
   `/dev/tpmrm0` (often `tss`); the unit allows that device and no other.
2. **Checkout.** This repository at `/opt/cfgms-tooling`, owned by root and not
   writable by the account.
3. **Configuration** in `/etc/cfgms-testcell/`, readable by the account:
   `cell.json` (the composition, with `load.testcell_config` set to
   `/etc/cfgms-testcell/testcell.json` and `load.results_dir`, `load.revision_file`,
   `load.alert_sink` and `load.kill_switch` under `/var/lib/cfgms-testcell`),
   `testcell.json` (`state_dir` `/var/lib/cfgms-testcell`), `relay.json`,
   and the controller CA certificate. The testcell CLI's default config path is also
   `cell.json` in that directory, so the units always pass `--config` explicitly.
4. **Credentials**, encrypted, never in cleartext:

   ```
   systemd-ask-password "grant credential:" | systemd-creds encrypt --name=load-grant - /etc/credstore.encrypted/load-grant
   systemd-ask-password "observer credential:" | systemd-creds encrypt --name=observer-key - /etc/credstore.encrypted/observer-key
   ```

   The load service loads `load-grant` with `LoadCredentialEncrypted=`. If no grant
   scenario (`api_read`, `workflow_run`) is enabled, clear it with a drop-in holding an
   empty `LoadCredentialEncrypted=` line; otherwise the unit does not start without the
   file. The relay runs with `DynamicUser=yes` and loads `observer-key`.
5. **Controller CLI identity.** Create and register the cfg CLI's software
   authenticator as the account (`sudo -u cfgms-testcell cfg authenticator create ...`),
   the one `controller_cli` names.
6. **Rootless podman.** The virtual stewards are the account's own rootless
   containers; nothing in the cell needs root. `cell.py` runs them unprivileged on a
   bridge network with fixed MACs, named volumes, a read-only CA mount and a podman
   secret, all of which rootless podman supports, and the steward runs as root inside
   the container's user namespace. Enable the account's user units (the podman
   package ships both) and create the cell as the account:

   ```
   uid=$(id -u cfgms-testcell)
   sudo -u cfgms-testcell XDG_RUNTIME_DIR=/run/user/$uid systemctl --user enable --now podman.socket podman-restart.service
   sudo -u cfgms-testcell XDG_RUNTIME_DIR=/run/user/$uid podman secret create <token_secret> <file>
   sudo -u cfgms-testcell XDG_RUNTIME_DIR=/run/user/$uid python3 -I /opt/cfgms-tooling/testcell/load/cell.py \
        --composition /etc/cfgms-testcell/cell.json up
   ```

   - `podman.socket` serves `/run/user/<uid>/podman/podman.sock`. It is the stock user
     unit, without `NoNewPrivileges=`, because the engine behind it needs the setuid
     `newuidmap` and `newgidmap`.
   - `podman-restart.service` starts the `--restart always` containers again after a
     reboot; rootless podman has no system service that does it.
   - The load service is a remote client of that socket only (`CONTAINER_HOST`). It
     starts no engine and runs no setuid helper, so it keeps `NoNewPrivileges=yes`.
     It can reach the account's containers and nothing else; there is no root-owned
     socket on the path.
   - `podman secret create` with the default file driver keeps the registration token
     unencrypted in the account's container storage, as rootful podman does in its
     own. The token admits a steward to the load tenant only.
   - A cell first created with rootful podman keeps its identities in root's volumes.
     Either move each `<name>-state` and `<name>-opt` volume (`podman volume export` as
     root, `podman volume import` as the account) or let the stewards enroll again.
   - Not yet measured rootless: the MTU behaviour of the container network (its
     traffic leaves through the user-mode network helper, pasta or slirp4netns, not a
     host bridge; see [Traps found running it](#traps-found-running-it)) and
     `footprint.py`, whose cgroup reads then go to the account's user slice.
7. **Units.** The load service needs the account's UID in its podman socket path,
   which the drop-in written here supplies; without it, every cycle records a
   `cell/status` failure that names the placeholder path. The unit runs with
   `ProtectHome=tmpfs`, which empties `/home`, `/root` and `/run/user` for it; the
   drop-in's `BindReadOnlyPaths=` brings back only the account's own
   `/run/user/<uid>/podman`, so the cycle cannot see other accounts' homes or runtime
   directories. If that directory does not exist when the unit starts (the user
   manager or its `podman.socket` is not up), systemd refuses to start the unit and
   the journal names the missing path.

   ```
   install -m 0644 /opt/cfgms-tooling/testcell/deploy/systemd/cfgms-testcell-*.service \
                   /opt/cfgms-tooling/testcell/deploy/systemd/cfgms-testcell-*.timer /etc/systemd/system/
   install -d /etc/systemd/system/prometheus.service.d /etc/systemd/system/cfgms-testcell-load.service.d
   install -m 0644 /opt/cfgms-tooling/testcell/deploy/systemd/prometheus.service.d/cfgms-testcell.conf \
                   /etc/systemd/system/prometheus.service.d/
   uid=$(id -u cfgms-testcell)
   printf '[Unit]\nWants=user@%s.service\nAfter=user@%s.service\n\n[Service]\nEnvironment=CONTAINER_HOST=unix:///run/user/%s/podman/podman.sock\nBindReadOnlyPaths=/run/user/%s/podman\n' \
          "$uid" "$uid" "$uid" "$uid" > /etc/systemd/system/cfgms-testcell-load.service.d/podman.conf
   systemctl daemon-reload
   systemctl enable --now cfgms-testcell-relay.service \
                          cfgms-testcell-load.timer cfgms-testcell-retention.timer
   ```

8. **Check one cycle by hand:** `systemctl start cfgms-testcell-load.service`, then
   `journalctl -u cfgms-testcell-load.service -n 20`.

`OnUnitActiveSec=300s` must equal the composition's `load.interval_seconds`; change
both together. `MemoryMax=` and `CPUQuota=` are placeholders until a cycle's footprint
on the harness host is measured. With `load.prometheus_compare` `measure` or
`enforce`, each cycle also appends the Prometheus series to the baseline store (see
the store's growth figures in [Regression baselines](#regression-baselines-criterion-6));
the daily retention keeps it bounded.

## Footprint sampler

`footprint.py` runs on the container host (cgroup v2), as the account that owns the
containers (the measurement below used rootful podman). It reads each
`vsteward-*` container's own cgroup at the start and end of a window and prints JSON:
CPU percent of one core, `memory.current` (all memory the kernel charges, including
slab, stacks, page tables and socket buffers), anonymous memory, page cache,
`memory.peak`, task count, totals, and a density estimate for a memory budget. A
container that exits or restarts during the window is listed under `skipped` with the
reason instead of failing the run.

```
sudo python3 testcell/load/footprint.py --window 600 --budget-mib 4096   # rootful
sudo -u cfgms-testcell XDG_RUNTIME_DIR=/run/user/<uid> python3 testcell/load/footprint.py --window 600   # rootless
```

Each virtual steward runs the steward binary from its own `/opt/cfgms` volume, because
the launcher needs a writable install root for pushed versions, so the binary's page
cache is charged to every container. The density estimate divides the budget by the
mean `memory.peak` (or `memory.current` where peak is unavailable), which includes
kernel memory.

### First measurement

Five virtual stewards, idle (heartbeat and DNA only, no workload driver yet), sampled
over 600 seconds after all five had connected.

| Item | Value |
|---|---|
| Steward | lab build of develop f9494beb, unmodified, launcher-supervised |
| Host | rootful podman machine (WSL2), cgroup v2, 6 vCPU |
| CPU per steward | 0.026 to 0.028 % of one core (average over the window) |
| Anonymous memory per steward | 10.9 to 11.4 MiB |
| Page cache per steward | 39.5 MiB (the steward binary, per container) |
| `memory.peak` per steward | 57.5 to 59.1 MiB |
| Tasks per container | 20 to 23 |
| Density by memory | 70 stewards per 4 GiB (mean `memory.peak` 58.1 MiB) |

These are idle figures. Steady-state CPU of a virtual steward is lower than a real
host's: software and security DNA are collected once per process today (cfgms #6498),
and hardware facts come from the shared kernel. Budgets are set after the workload
drivers run.

## Regression baselines (criterion 6)

The Prometheus half of the one compare. It runs inside `driver.py compare`, as the
composition's `load.prometheus_compare` sets:

```
"load": {..., "prometheus_compare": "measure",
         "testcell_config": "/etc/cfgms-testcell/<testcell cell config>.json"}
```

| `prometheus_compare` | Prometheus part |
|---|---|
| `off` (the default when absent) | not queried; existing compositions do not change |
| `measure` | queried, printed (`LOAD SERIES` lines, regressions as `LOAD NOTE prometheus: (measure) regression`) and recorded to the baseline store, nothing else. It raises no alert, also with `--alert`, and never changes the verdict or the exit code, also when Prometheus is unreachable, every series is empty, or the Prometheus part fails in any other way (one `LOAD NOTE` names the failure). Step alerts are unchanged |
| `enforce` | **refused at load for now**: the driver exits 2 with "enforce is not available until series regressions must persist across windows, cfgms-tooling #109". One 15-minute window can flag noise; for example, a two-level reference series is a known false flag (see the testcell README, Regression). After #109 it is part of the verdict, as in the table below; with `--alert`, its regressions and lost series raise warnings |

`measure` and `enforce` need `load.testcell_config`. Use `measure` while the lab
Prometheus has no data (no observer key yet, every target down): the client-side
compare then keeps its verdict.

From that config, `compare` takes `prometheus_url`, `query_params` (`job`, `window`)
and `state_dir`. The state dir holds the deploy state (running controller revision,
no-retry revisions), the kill switch and the baseline store `baselines.jsonl`.
`compare` evaluates every `load` query for the running controller revision, records
the values, and compares each series with the previous revision's value. There is no
second compare command; `testcell baseline list` only reads the store.

What the Prometheus part adds to the verdict in `enforce`:

| Prometheus result | Verdict |
|---|---|
| A series worse than its reference by more than the allowance (tolerance or noise, testcell README) | regression (exit 3) |
| Every series compared, none regressed | ok, if the steps are ok too |
| Prometheus unreachable, or any query failed | insufficient (exit 4) |
| Every series empty, or none has a reference yet | insufficient |
| A series that had a value within its last `load.data_lost_revisions` recorded revisions (default 3) and within `load.data_lost_days` (default 7) returns none (`data_lost`) | insufficient, and a `load-data-lost` warning |
| A damaged line in `baselines.jsonl` | insufficient: the line may have been the only reference |
| The kill switch engaged (testcell `state_dir/KILL` or `load.kill_switch`; compare reads both) | insufficient; values recorded and flagged |
| The step candidate is not the running revision (for example `--candidate` names an older one, or a prefix shorter than 7 characters) | insufficient: Prometheus measures only the running revision |
| Not mature: less than the query's `window` has passed since the running revision started (deploy state `running.controller.since`), or the start time is missing or in the future | insufficient, with the time left; nothing is recorded for those series |
| The Prometheus part fails while running: the testcell config is missing or refused, a query parameter is refused, the deploy state or the store cannot be read, or any other error | insufficient. testcell's own config and catalog errors are shown (they never echo the URL); any other failure is named by its exception type only |

**A step regression always wins.** In every row above, a step regression in the same
run still gives exit 3 and still raises its alert: the step verdict is computed and
alerted on its own, whatever the Prometheus part does. Exit 2 is only for errors found
when the composition is loaded, before anything is compared: the composition cannot
be read or is invalid; `load` is missing or invalid (`prometheus_compare` not `off`,
`measure` or `enforce`; `measure` or `enforce` without `testcell_config`;
`data_lost_revisions` outside 1 to 100; `data_lost_days` outside 1 to 90); `--baseline` or `--candidate` is not a
revision; `--alert` without `load.alert_sink`.

**Maturity.** No load query selects on the revision: a rate over `window` taken right
after a deploy is mostly the previous revision's traffic. So a series is evaluated,
recorded and judged only once `now - since >= window`, where `since` is the running
revision's start time in the testcell deploy state. Before that it is `not_mature`:
nothing is queried or recorded, `enforce` is insufficient with the seconds left, and
`measure` prints a note. A missing or malformed start time ("no usable start time")
or a future one ("start time is in the future", a clock that went backwards) is never
mature, and the not-mature reason is then the only reason line.
The guard is only as good as `running.since`: it must be stamped when all controller
nodes run the revision, not when the rollout starts, or a window that still holds the
previous revision's traffic counts as mature. Deploy paths call
`testcell deploy running set --component controller --revision <commit>` after a
rollout, and that command stamps `since` only once `gate.revision_converged` reports
through Prometheus that every controller node runs the commit. Its convergence guard
is what makes the maturity timing here correct
([`../README.md`](../README.md#running-revision)).
Follow-up, not built: `cfgms_build_info{revision,version}` is exported per controller
node, so a query could require every node to have reported the revision for the whole
window (for example with `min_over_time` over a `cfgms_build_info{revision=...}`
selector) instead of trusting the deploy state's start time.

**A regression stays a regression.** A value that compared as a regression is recorded
with `regression: true` and is never a reference. The next revision is judged against
the last usable value that was not itself a regression, so one more deploy does not
clear a regression (A = 10, B = 1000: regression; C = 1000 is still judged against A).
To accept a new level on purpose:

```
testcell baseline accept --query <name@version> --revision <full revision>
```

It clears the flag on that query version's records at that revision, prints how many
it changed, rewrites the store atomically under its lock, and refuses while the kill
switch (testcell `<state_dir>/KILL`) is engaged. A bare query name is refused with the versions found in the store,
a short revision is refused, and when nothing matched it exits 1.

**Alert sink failures.** If `--alert` cannot write the sink (for example a directory
or an unwritable file at `load.alert_sink`), compare prints one `LOAD NOTE` naming the
exception type and the sink path, and the exit code stays the verdict's (3 or 4, or 0).
It never becomes 1, and never 0 because of the failure.

**A series that stops.** A series counts as `data_lost` only while one of the last
`load.data_lost_revisions` revisions recorded for it (default 3; the current revision
and no-retry revisions count) had a value, and that value is not older than
`load.data_lost_days` (default 7, range 1 to 90). After either bound it is `no_data`,
reported but not insufficient on its own. So a scenario that was turned off, or a
metric only a rolled-back revision had, stops holding the verdict at 4 after three
revisions, and, with no new deploy at all (one revision, or flipping between a few),
after seven days. If every series is empty, the verdict stays insufficient.

**Repair and size.** One damaged line in `baselines.jsonl` makes every later `enforce`
compare insufficient until it is repaired:

```
testcell baseline repair                  # damaged lines -> baselines.damaged.jsonl
testcell baseline prune --keep-days 30    # drop old records
```

Both (and `accept`) refuse while the testcell kill switch (`<state_dir>/KILL`) is
engaged; the testcell CLI does not read the load composition, so keep
`load.kill_switch` on the same file. They rewrite the store atomically (a temp file in
the same directory, `os.replace`, then a sync of the directory) under the store's
lock; a temp file of that pattern older than an hour, left by a crash, is removed by
the next rewrite. `repair` appends each damaged line, with its line number, to
`baselines.damaged.jsonl` and prints what it moved. `prune` refuses a store with
damaged lines. Whatever their age, it keeps for each series and revision the newest
record of any kind (the revision history the `data_lost` bound counts), the newest
usable record (the reference) and the newest flagged record, so a compare gives the
same verdict and alerts before and after a prune. New store and sink files are
created 0600 (before this change: 0640). The compare reads the store in one streamed pass and
keeps only one record per series and revision in memory. Measured on this harness
with 17 series and a new revision every 12 ticks: one month (146,880 lines, 61 MB) in
0.56 s at 32 MiB peak RSS (reading the whole file into a list took 293 MiB); one year
(1,787,040 lines, 738 MB) in 6.9 s at 147 MiB. Prune keeps the read time down.

A series that never had data (`no_data`) changes nothing on its own: the series the
drivers do not feed stay silent. The full rules (reference, tolerance edge, `+Inf`,
the same revision twice, rolled-back revisions, drift) are in
[`../README.md`](../README.md#load-baselines-and-regression-alerts).

The load queries and the series they compare:

| Query | Series (`each`) | Worse | Tolerance |
|---|---|---|---|
| `load.stewards_heartbeat_fresh` | none | lower | 5% or 1 steward |
| `load.command_completion_p95` | `command_type`: `sync_config`, `sync_dna`, `execute_script` | higher | 25% or 0.5 s |
| `load.config_convergence_p95` | none | higher | 25% or 2 s |
| `load.api_request_p95` | `route_class`: `config`, `stewards`, `fleet`, `jobs`, `automation`, `web` | higher | 25% or 0.05 s |
| `load.api_5xx_ratio` | `route_class`: as above | higher | 50% or 0.005 |

What the scenarios feed, read from cfgms `develop` and `scenarios.py`:

- **`load.command_completion_p95`.** The controller records
  `cfgms_command_completion_seconds` only for commands sent with a completion callback
  (`features/controller/commands/publisher.go`: `PublishCommandWithCallback` and
  `PublishCommandWithSignerAndCallback`; the callers are batch jobs, batch rollbacks,
  steward upgrades and the signing-certificate migration).
  - `sync_config` is fed. `config_push` ends with `job submit`, and the batch job sends
    `sync_config` to each steward with a callback
    (`features/controller/batchjob/executor.go`, `dispatchBatch` ->
    `dispatchSyncConfig`).
  - `sync_dna` and `execute_script` stay empty until cfg-is/cfgms#6518 makes the
    product record completion on those paths. A DNA sync (`PublishCommand`) and a
    script run (the dispatcher's direct send) record nothing, and no scenario sends
    either with a callback. They never raise an alert while they have never had a
    value.
- **`load.config_convergence_p95`** stays empty with this scenario mix. The
  product records `cfgms_config_convergence_seconds` only for a delivery row that
  carries a `push_id` (`features/controller/server/convergence_signal.go`,
  `isPushDelivery`), and only `POST /api/v1/config/push` writes such rows
  (`features/controller/api/handlers_push.go`). `config upload` is
  `PUT /api/v1/stewards/{id}/config`: its delivery row
  (`recordConfigUpdateDelivery`) has no `push_id`, so its completion is not
  measured, and the cfg CLI has no command for `POST /api/v1/config/push`. Until
  the product measures one of the paths this scenario can drive, the
  `config_push/converge` step is the load cell's per-steward convergence
  measurement. The series never raises an alert while it has never had a value.
- **API route classes.** The controller labels a request with the first path segment
  after `/api/v1` (`features/controller/api/signals_middleware.go`). The cfg CLI calls
  behind each step (`cmd/cfg/cmd`):

  | Route class | Calls | Scenarios |
  |---|---|---|
  | `web` | `/api/v1/web/csrf`, `/web/passkey/login/*`, `/web/logout`: the passkey login of every CLI call with `--authenticator` | every CLI step: `api_reads`, `config_push`, `web_session` |
  | `fleet` | `POST /api/v1/fleet/resolve`: the `id:` selector of `steward status` and `steward dna` | `api_reads`, `web_session` |
  | `stewards` | `GET /api/v1/stewards`, `/stewards/{id}`, `/stewards/{id}/dna`; `PUT /stewards/{id}/config` (`config upload`) | `api_reads`, `config_push`, `web_session` |
  | `jobs` | `POST /api/v1/jobs`, `GET /api/v1/jobs/{id}` (`job submit`, `job status`) | `config_push` |
  | `automation` | `/api/v1/automation/runs/...` (grant run, reads, workflow run) | `api_read`, `workflow_run` (both off by default) |
  | `config` | none | the series stays empty unless something else on the cell calls a `/api/v1/config/...` route |

  `steward list` also reads `/api/v1/registration/pending` (class `registration`),
  which no load query compares.

Adding `jobs` to the `each` lists bumped both API queries to version 2. The version
is part of every series key, so this restarts the baseline of every series of both
queries, not only the new `jobs` series.

**Per-node scrape.** Prometheus scrapes each controller node as its own target
(`../prometheus.example.yml`: one target per node through the scrape relay, `node`
becomes `instance`), and every load query sums over `job`, so the sum covers all
nodes:

| Query | Per-node series | Double count? |
|---|---|---|
| `load.api_request_p95`, `load.api_5xx_ratio` | each node counts the requests it served | no: a request is served by one node |
| `load.command_completion_p95` | recorded by the node that published the command with the callback | no, by the code: only that node holds the callback |
| `load.config_convergence_p95` | recorded by the node that handles the completion event; the delivery row's durable terminal status dedupes across nodes | at risk only if two nodes handle the same event at the same moment; needs live data |
| `load.stewards_heartbeat_fresh` | each node counts stewards whose heartbeat it received itself (`cfgms_stewards_heartbeat_fresh` help text, `heartbeat/service.go`) | no in steady state; at risk after a steward moves to another node: the old node keeps counting it until its offline timeout. Needs live data |

If a node name in the relay's configuration points at a shared address instead of
one node, every query above counts that address once per target.

Load alerts stay warnings, whatever the cell's `mode`. The tolerances are first
guesses; set them from the spread of the first baselines before anything acts on a
load verdict.

No product signal carries a tenant label, so these values cover the whole cell, the
cell's real stewards and every API caller included, not the load tenant alone. See
[`../README.md`](../README.md#isolation-from-the-load-tenant).
