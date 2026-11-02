# Production firmware pilots

Approved on 2026-11-02: unattended Office environment-sensor and DFM HVAC monitor
patch updates, recovery and email outcomes. A separate one-time fleet rollout
for Bedroom, Livingroom, Outside and Kid is also authorized under the gates
below. Its completion is recorded in the private production journal. Routine
unattended scheduling remains Office and DFM only.

## Process and host

The Linux host runs `rollout.py` after the existing Monday maintenance check and
build steps. There is no permanent firmware container. Compilation and tests
use disposable resource-limited containers without the Docker socket. The
production build workspace is a clean Git archive of the approved source commit;
only explicitly named private build inputs are added. DFM signing stays on the
host. Test binaries retain `deployable: false` and are never used for OTA.

The host cron watchdog runs every five minutes. It cannot start an update. It
resumes interrupted recovery, reports an overdue active stage, and retries
queued production mail. Unchanged idle checks are quiet. Root's existing Monday
cron entry and unrelated scheduled jobs remain intact.

The explicit `--fleet-once` command is the only path that attempts Bedroom,
Livingroom, Outside and Kid. It requires private `rollout.fleet_once` authorization
with `enabled: true`, a unique `id`, an unexpired Unix `expires` time, and the
exact accepted Office canary `source_commit`, `dependency_version` and image
digest. Office must have a recorded `UPDATED` result and still pass health
inspection. Each fleet candidate must match the authorized source, version and
image. The devices are handled serially with the same 15-minute acceptance and
one-rollback/quarantine policy. Only a fully completed authorization ID is
recorded; a recorded ID cannot be replayed. Do not add this command to cron.

## Release gates

- Successful current check and build within 24 hours. The candidate must match
  its completed build report and the latest build's reused or rebuilt identity.
- A newer stable patch in the deployed framework major/minor series; exact
  approved source commit and immutable framework image. Source edits, new
  framework series, new advisory findings or a changed vendor index stop for
  review. Partial advisory coverage remains partial.
- Office's upstream counterparts for all vendored Wi-Fi/BME280 files must
  match the reviewed baseline hashes. Changed counterparts require review.
- Production credential/provenance checks, fault checks and compiled OTA layout
  checks. The release marker binds source commit, framework version and image.
- DFM private production tests and two clean matching builds; signed package
  verification with the existing public key. No bootloader/partition flashing.
- Known-good production artifact available with a matching hash; current
  hardware MAC, sensor identity, valid fresh data and Prometheus collection.
- Before any device write, cache the previous release's immutable ESPHome
  uploader image. Monday Docker cleanup can prune it; pull and verify it first
  if missing, and stop deployment if recovery tooling cannot be obtained.

Office's first baseline is the archived production image corroborated by its
upload receipts and current pinned-MAC endpoint. That old image exposes no
runtime firmware hash. After the first update, acceptance requires the exact
embedded release marker. DFM's baseline signed package matches its live ELF.

## Acceptance and recovery

Journal write precedes upload. Allow up to 300 seconds for reconnection, then
observe for 900 seconds. Verify expected running firmware, increasing uptime,
fresh finite sensor readings, healthy Prometheus UP and recently scraped values.
Three consecutive failed polls fail acceptance; a single HTTP request failure is
retried. A reboot during observation fails acceptance. Pressure zero with the
HVAC blower stopped is valid. No calibration or dirty-filter inference occurs.

On failure, stop the serial rollout and quarantine the candidate. Restore the
retained previous production image once and apply the same acceptance checks.
An interrupted rollback is inspected without repeating a flash. If recovery
cannot be verified, halt that device pending operator recovery. DFM retains its
own boot-time rollback gate. The ESP8266 climate sensors have no guaranteed
dual-slot rollback: if a failure removes Wi-Fi/OTA, physical USB recovery may be
necessary. This limitation was accepted before the Office pilot; the fleet uses
the same bounded recovery approach. Software tests do not prove power-loss
recovery.

State, manifests, artifacts, private inputs and the email outbox are under
`<configured state>/production`, outside Git and test-run pruning. Device outcome
emails state the framework change, health result and actual readings. Failure
mail distinguishes restored readings from unverified recovery. Local sendmail
acceptance does not prove inbox delivery. Failed mail remains queued. A crash
after mail acceptance but before ledger persistence can duplicate one message.

## Operator commands

```sh
python3 -B -m unittest -q
python3 -B rollout.py --watchdog
python3 -B rollout.py
```

The ordinary command deploys enabled Office and DFM pilots only. A one-time
fleet attempt requires the private authorization described above:

```sh
python3 -B rollout.py --fleet-once
```

This command can deploy the four authorized climate devices when its expiring
authorization and canary checks pass. Setting private
`rollout.enabled` to false stops new deployments; leave the watchdog installed
until any active recovery and queued outcome mail are resolved. Do not delete
the production state to clear an incident. Review a quarantine and its evidence
before manually clearing only that candidate. Preserve all recovery artifacts.
