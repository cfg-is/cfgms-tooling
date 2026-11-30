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
| 2 | Workload drivers (`driver.py`): API reads and config push | partial: library scripts and web sessions next |
| 5 | Runner (`driver.py run`): restart-safe across deploys, results keyed by revision | partial: service wrapper next |
| 6 | Baseline compare and alerts (`driver.py compare --alert`) | partial: Prometheus `load` queries next |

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
| Run as root | default | a non-root steward always reports degraded |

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
```

| Scenario | Steps |
|---|---|
| `api_reads` | `steward status <job_selector>`, `steward list`, `steward dna` for one virtual steward (rotating) |
| `config_push` | `config upload` of one file resource to every enrolled virtual steward, then `job submit` over `job_selector`, polled until the job ends; the `job` step is ok only when the job completed |

- **Restart-safe.** `run` keeps no state: every cycle reads the revision and the cell
  afresh, and results are append-only. A failing step (for example during a
  controller deploy) is recorded and the loop continues.
- **Authentication.** With a software authenticator in `controller_cli`, every step
  is one passkey login, which is how agent automation uses the CLI today.
- **Compare.** The candidate is the revision with the most recent result, which is
  the one running now, also after a rollback. The baseline is the other revision with
  at least `min_samples` whose results are most recent. A step regresses when:
  - its error rate rises by more than `max_error_rate_increase`;
  - its p95 latency grows by more than `max_p95_ratio`; or
  - it ran on the baseline and never on the candidate.

  Outcomes:
  - Each regression prints a `LOAD REGRESSION` line, and the exit code is 3.
  - When no step has enough samples on both revisions, for example right after a
    deploy, it prints `LOAD INSUFFICIENT` and exits 4, never `LOAD OK`.
  - Torn or unreadable result lines are skipped and reported as `LOAD NOTE`.
- **Alerts.** With `--alert`, a regression raises one `warning` in the cell's alert
  sink (`load.alert_sink`, the same `alerts.jsonl` the deploy agent uses), keyed by
  the revision pair. Load alerts are measure-only and never page.
- **Live queries** are not part of the mix.

### Unattended runs

Run one cycle per scheduler tick and compare right after it, from a checkout that is
not a scratch directory:

```
python3 -I testcell/load/driver.py --composition <cell.json> run --once
python3 -I testcell/load/driver.py --composition <cell.json> compare --alert
```

Use a systemd timer on Linux (`OnUnitActiveSec=` the composition's
`interval_seconds`) or a Windows scheduled task every `interval_seconds`, as the
account that owns the controller CLI's software authenticator and can run podman.
With `--once` the cycle number comes from the clock (`time // interval_seconds`), so
rotating steps still move across stewards between scheduled runs. A scheduler that
restarts the process each tick also covers a host reboot. Nothing is lost between
ticks, because the driver keeps no state.

The image's entrypoint prepares the container under umask 077 and starts the steward
under 022, the default for a systemd service, so modules see production create modes.

### First live run

One cycle against the lab controller cluster, 10 virtual stewards, develop f6b024c1:

| Step | Result |
|---|---|
| `api_reads/*` (3 calls) | ok, 581 to 697 ms each, including one passkey login per call |
| `config_push/upload` (10 calls) | ok, 628 to 692 ms each; every steward applied the file in about 1 ms |
| `config_push/job` | failed: the job paused with all 5 stewards of the first wave counted as failed, although each applied the configuration (cfgms #6535) |

## Footprint sampler

`footprint.py` runs on the container host (cgroup v2, rootful podman). It reads each
`vsteward-*` container's own cgroup at the start and end of a window and prints JSON:
CPU percent of one core, `memory.current` (all memory the kernel charges, including
slab, stacks, page tables and socket buffers), anonymous memory, page cache,
`memory.peak`, task count, totals, and a density estimate for a memory budget. A
container that exits or restarts during the window is listed under `skipped` with the
reason instead of failing the run.

```
sudo python3 testcell/load/footprint.py --window 600 --budget-mib 4096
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
