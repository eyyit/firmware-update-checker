# Firmware maintenance runner

Use two-space Python indentation, single quotes, and an 80-column limit.
`ruff.toml` records these preferences. Run policy tests and formatting/lint checks.

Linux source is `/opt/repos/firmware-update-checker`. The host-side runner is trusted
to launch Docker. Test workers must never receive the Docker socket, signing
key, production secrets, or an upload command. `orchestrate.py` cannot deploy.
The normal unattended `rollout.py` schedule can deploy Office and DFM stable
patches only. The separately authorized `--fleet-once` command can attempt
Bedroom, Livingroom, Outside and Kid only while its private authorization is
enabled and unexpired and their candidate source/version/image match the
accepted Office canary. A successful authorization ID is recorded against
replay. Production compile workers receive explicitly selected private build
inputs, never the signing key or Docker socket. Signing stays on the host;
authenticated upload runs separately from compilation.

Test artifacts use fake credentials and MUST NOT be flashed. Keep `deployable`
false. Public repository advisory coverage is partial; unknown is never clean.
Do not conflate successful metadata fetch, clean tests, security assurance,
emulator acceptance, hardware acceptance, and release approval.

Preserve the DFM's independent firmware and the existing ESPHome climate fleet.
Review local ESPHome component patches before production framework upgrades.
Source repositories are versioned Linux snapshots. Do not silently overwrite
Windows development sources or import private files into Git.

The user approved the Office and DFM production pilots and one explicit fleet
rollout on 2026-11-02. The fleet rollout is not complete until the explicit
command passes the canary and all device gates. New framework series, source
changes and changed custom-component inputs require review. Preserve production manifests,
recovery images and durable deployment state. Never upload test-only artifacts.
Verify pinned hardware identity, exact running firmware, fresh device values
and external Prometheus collection; observe 15 minutes before promotion.
On failure stop deployment, quarantine the candidate, restore known-good
firmware where possible and verify recovery. The Office ESP8266 may require
USB recovery if Wi-Fi/OTA fails; the user explicitly accepted this limitation.
Do not alter historical check/build candidate records to claim deployment.
