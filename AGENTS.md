# Firmware maintenance runner

Automated firmware update policy, grouped canary rollout, and durable notification runner for the climate (ESPHome) and Airscape DFM fleets.

## Validation Gate
- Run all offline unit tests and shell syntax checks:
  ```sh
  make check
  ```
- Note: `release_devices.py` and `orchestrate.py` are absent in this checkout snapshot; `make check` runs all available suites (`test_email_formatting.py`, `test_notify.py`, `test_rollout.py`, `test_weekly.py`) plus `bash -n` on `run-weekly.sh`, `run-scheduled.sh`, and `ensure-network.sh`, and automatically includes `test_release_devices.py` / `test_orchestrate.py` when those source modules are present.
- Tests must stay offline, non-root, and never touch live devices, Docker sockets, signing keys, or production mail.

## Repository Layout
- `rollout.py` — grouped canary/follower rollout policy, quarantine, and rollback state machine.
- `notify.py` — durable notification outbox, deduplication, and atomic JSON persistence (`fsync` temp + parent dir).
- `email_formatting.py`, `email_previews.py` — HTML/plain email formatting and preview helpers.
- `run-weekly.sh`, `run-scheduled.sh`, `ensure-network.sh` — host-side scheduled entrypoints and network preflight.
- `test_rollout.py`, `test_notify.py`, `test_email_formatting.py`, `test_weekly.py`, `test_release_devices.py` — offline regression suites.
- `ruff.toml`, `Dockerfile.tests`, `config.example.json`, `cron.example`, `logrotate.example` — lint/test configuration and deployment examples.
- `PRODUCTION-ROLLOUT.md`, `RELEASE-REVIEW.md`, `PUBLICATION.md`, `README.md` — operational runbooks and policy docs (note: `README.md` still contains legacy one-time fleet language superseded by the grouped canary policy below).

## Style & Policy Invariants
Use two-space Python indentation, single quotes, and an 80-column limit.
`ruff.toml` records these preferences. Run policy tests and formatting/lint checks.

Linux source is `/opt/repos/firmware-update-checker`. The host-side runner is trusted
to launch Docker. Test workers must never receive the Docker socket, signing
key, production secrets, or an upload command. `orchestrate.py` cannot deploy.
The unattended `rollout.py` schedule uses one canary per firmware family.
Office is the environment group's canary: give it the full 15-minute hardware
acceptance test, then promote its exact accepted source/framework/image to
Bedroom, Livingroom, Outside and Kid with brief identity/fresh-reading checks.
Do not repeat the full canary test on each follower. DFM is a separate firmware
group with one device; it always needs its own full acceptance test. An Office
success never approves DFM firmware. A group failure stops that group's rollout
while the other group is evaluated independently. Production compile workers
receive explicitly selected private inputs, never the signing key or Docker
socket. Signing stays on the host; upload runs separately from compilation.

Test artifacts use fake credentials and MUST NOT be flashed. Keep `deployable`
false. Public repository advisory coverage is partial; unknown is never clean.
Do not conflate successful metadata fetch, clean tests, security assurance,
emulator acceptance, hardware acceptance, and release approval.

Preserve the DFM's independent firmware and the existing ESPHome climate fleet.
Review local ESPHome component patches before production framework upgrades.
Source repositories are versioned Linux snapshots. Do not silently overwrite
Windows development sources or import private files into Git.

The user clarified this grouped canary policy on 2026-11-02, superseding the
earlier Office/DFM-only automatic scope and full per-follower test windows.
The legacy `--fleet-once` authorization remains historical and is not scheduled.
New framework series, source changes and changed component inputs require
review. Preserve production manifests,
recovery images and durable deployment state. Never upload test-only artifacts.
Verify pinned hardware identity, exact running firmware, fresh device values
and external Prometheus collection. Canary acceptance lasts 15 minutes; follower
checks last at least three polls (normally 20 seconds).
On failure stop deployment, quarantine the candidate, restore known-good
firmware where possible and verify recovery. The Office ESP8266 may require
USB recovery if Wi-Fi/OTA fails; the user explicitly accepted this limitation.
Do not alter historical check/build candidate records to claim deployment.
