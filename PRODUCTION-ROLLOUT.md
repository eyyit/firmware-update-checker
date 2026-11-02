# Production firmware pilots

The user clarified the policy on 2026-11-02: one test sensor per firmware family,
then promotion to the rest of that family. Office is the canary for Bedroom,
Livingroom, Outside and Kid. DFM is a separate firmware family with one device,
so it always follows its own full test path. This supersedes the earlier
Office/DFM-only automatic scope and full per-follower observation windows.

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

Private `rollout.groups` declares `environment` (Office and four followers) and
`dfm` (DFM alone). A changed environment release first receives a full Office
canary test. Only after Office passes may its followers update. Their candidates
must match the accepted source commit, framework version and immutable image;
they receive short post-update checks, not another full canary test. Previously
accepted, unchanged Office firmware can qualify a matching follower catch-up.
Unchanged followers are skipped. DFM never inherits Office's approval.

A group failure blocks the remaining devices in that group and invokes its
recovery/notification policy. The other firmware group is still evaluated.
Successful per-profile builds can qualify even if another profile failed; stale,
failed or unmatched results cannot. The overall weekly command retains a failing
exit status if any build or group failed. Shared infrastructure failures can
still block deployment. The older `--fleet-once` authorization is retained only
for compatibility and historical records; it is not scheduled.

## Release gates

- A current check and successful profile build within 24 hours. The candidate
  must match its completed profile result and the latest build's reused or
  rebuilt identity. Another profile's failure cannot approve this profile.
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

Journal write precedes upload. Allow up to 300 seconds for reconnection. Observe
Office and DFM canaries for 900 seconds. Climate followers normally receive a
20-second check spanning at least three polls. Verify firmware, increasing uptime,
fresh finite sensor readings, healthy Prometheus UP and recently scraped values.
Three consecutive failed polls fail acceptance; a single HTTP request failure is
retried. A reboot during observation fails acceptance. Pressure zero with the
HVAC blower stopped is valid. No calibration or dirty-filter inference occurs.

On failure, stop that group's serial rollout and quarantine the candidate.
Restore the previous production image once and apply the appropriate canary or
follower recovery checks. The observation duration is journaled for interrupted
recovery.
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

The ordinary command evaluates both configured firmware groups. The public
example leaves deployment disabled and requires private device/profile setup.
Setting `rollout.enabled` to false stops new deployments; leave the watchdog installed
until any active recovery and queued outcome mail are resolved. Do not delete
the production state to clear an incident. Review a quarantine and its evidence
before manually clearing only that candidate. Preserve all recovery artifacts.
