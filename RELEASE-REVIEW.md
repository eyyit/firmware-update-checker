# Initial automatic-pilot release review — 2026-11-02

This is a device-specific review for the accepted source commits and framework
series, not complete vulnerability coverage or approval of framework migrations.
New advisory IDs or changed vendor-index inputs require review. These records
must not be treated as evidence that every future revision of an advisory is
unchanged or that every vendor bulletin applies cleanly.

## Office

ESPHome 2026.10.0 → 2026.10.1. Reviewed
[official release notes](https://github.com/esphome/esphome/releases/tag/2026.10.1).
All 17 upstream counterparts of the vendored Wi-Fi/BME280 files match the
reviewed baseline hashes. Local fault checks, credential/provenance checks,
production compilation and compiled OTA layout checks passed for the pilot.
Source remains unchanged; the production staging copy adds only a release ID.

[GHSA-4h3h-63v6-88qx](https://github.com/esphome/esphome/security/advisories/GHSA-4h3h-63v6-88qx)
affects the plaintext API protobuf decoder in 2025.9.0 through 2025.12.6 and is
fixed in 2025.12.7. The accepted framework is newer; the Office configuration
does not enable the native API component. This finding does not block the pilot.

## DFM

Accepted source uses ESP32-C6 and ESP-IDF 5.5.6. The live running ELF matches the
retained signed production package. Current source/build configuration has
Bluetooth and HTTP WebSocket support disabled. The custom HTTP server registers
ordinary HTTP routes, with no WebSocket subprotocol handler. Hardware Secure
Boot/flash encryption are not enabled; signed application OTA and its local
boot-health rollback gate remain separate mechanisms.

- [GHSA-49x8-xqjg-2pjg](https://github.com/espressif/esp-idf/security/advisories/GHSA-49x8-xqjg-2pjg):
  5.5.6 is the patched release for the relevant 5.5 line.
- [GHSA-xcpr-5mqp-9qvv](https://github.com/espressif/esp-idf/security/advisories/GHSA-xcpr-5mqp-9qvv):
  Classic Bluetooth A2DP; Bluetooth is disabled; 5.5.6 is also patched.
- [GHSA-v335-fxwc-rc44](https://github.com/espressif/esp-idf/security/advisories/GHSA-v335-fxwc-rc44):
  Classic Bluetooth; disabled, and the 5.5 fix is in 5.5.5.
- [GHSA-3pp8-42fh-3j3c](https://github.com/espressif/esp-idf/security/advisories/GHSA-3pp8-42fh-3j3c):
  Classic Bluetooth AVRCP; disabled, and the 5.5 fix is in 5.5.4.
- [GHSA-w82j-7q63-7pqm](https://github.com/espressif/esp-idf/security/advisories/GHSA-w82j-7q63-7pqm):
  the 5.5 fix is in 5.5.5, before the accepted 5.5.6 release.
- [GHSA-9r76-858f-v6jh](https://github.com/espressif/esp-idf/security/advisories/GHSA-9r76-858f-v6jh):
  BLE protocomm provisioning Security Scheme 2; not configured; 5.5.5 is patched.
- [GHSA-3j8v-xgrq-5vg8](https://github.com/espressif/esp-idf/security/advisories/GHSA-3j8v-xgrq-5vg8):
  5.5.5 is patched; HTTP WebSocket support and negotiated handlers are absent.
- [GHSA-9w88-r2vm-qfc4](https://github.com/espressif/esp-idf/security/advisories/GHSA-9w88-r2vm-qfc4):
  the BluFi example application is not part of this custom firmware.
- [GHSA-22x6-3756-pfp8](https://github.com/espressif/esp-idf/security/advisories/GHSA-22x6-3756-pfp8):
  affected-version coverage stops at 5.2, before the accepted 5.5.6 release.

The current candidate is still 5.5.6; a test rebuild alone does not justify
flashing HVAC. The production build/sign path is validated separately without
changing the installed device. Future automatic deployment remains subject to
all release gates and fresh device acceptance.
