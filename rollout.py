"""Host-only, recoverable firmware pilot for Office and the DFM monitor."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

from notify import atomic_json, event, read_json, send_email


class GateError(RuntimeError):
  """A release failed a policy or hardware acceptance gate."""


def safe_reason(exc: Exception) -> str:
  if isinstance(exc, GateError) or getattr(type(exc), 'safe_for_email', False):
    return str(exc)
  return type(exc).__name__


def digest(path: str | Path) -> str:
  return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def patch_version(value: str) -> tuple[int, int, int]:
  match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', value)
  if not match:
    raise GateError('Stable three-part framework version required')
  return tuple(map(int, match.groups()))


def verify_manifest(manifest: dict) -> None:
  """Never upload a test artifact, missing file, or changed production file."""
  if manifest.get('deployable') is not True:
    raise GateError('Production release manifest required')
  path = Path(manifest['artifact'])
  if 'test-only' in path.name or not path.is_file():
    raise GateError('Production artifact unavailable')
  if digest(path) != manifest.get('sha256'):
    raise GateError('Production artifact hash mismatch')


def select_candidate(
  config: dict,
  name: str,
  baseline: dict,
  now: float,
) -> tuple[dict, str]:
  """Use a fresh successful test build, never its fake-credential binary."""
  root = Path(config['state'])
  check = read_json(root / 'latest-check.json')
  build = read_json(root / 'latest-build.json')
  for report, state in [
    (check, 'CHECKED_PARTIAL_COVERAGE'),
    (build, 'COMPLETE_BUILD_ONLY'),
  ]:
    age = now - report.get('ended', 0)
    if report.get('state') != state or not 0 <= age <= 86400:
      raise GateError('Fresh successful check/build required (within 24 h)')
  settings = config['rollout']['devices'][name]
  last = read_json(root / f'{name}-last.json')
  run_id = last.get('run_id', '')
  if not re.fullmatch(r'\d{8}T\d{6}Z-[a-f0-9]{8}', run_id):
    raise GateError('No verified test candidate record')
  candidate = read_json(root / 'runs' / run_id / name / 'candidate.json')
  tested = read_json(root / 'runs' / run_id / 'report.json')
  recorded = tested.get('profiles', {}).get(name, {})
  latest = build.get('profiles', {}).get(name, {})
  if tested.get('state') != 'COMPLETE_BUILD_ONLY' or any(
    recorded.get(key) != candidate.get(key)
    for key in ['commit', 'image', 'candidate_version', 'sha256', 'state']
  ):
    raise GateError('Candidate does not match its successful build report')
  if latest.get('state') == 'UNCHANGED':
    if latest.get('previous') != run_id:
      raise GateError('Latest build did not reuse this candidate')
  elif any(
    latest.get(key) != candidate.get(key)
    for key in ['commit', 'image', 'candidate_version', 'sha256', 'state']
  ):
    raise GateError('Latest build does not match this candidate')
  if (
    candidate.get('state') != 'HOST_TESTED_AWAITING_RELEASE_REVIEW'
    or candidate.get('deployable') is not False
    or candidate.get('credential_mode') != 'no_production_credentials'
  ):
    raise GateError('Host-tested candidate required')
  if candidate.get('commit') != settings['approved_source_commit']:
    raise GateError('Source changes require review before automatic deployment')
  dependency = check.get('dependencies', {}).get(settings['dependency'], {})
  target = candidate.get('candidate_version', '')
  current = baseline['dependency_version']
  if patch_version(target) == patch_version(current):
    return candidate, 'UNCHANGED'
  if patch_version(target)[:2] != patch_version(current)[:2] or patch_version(
    target
  ) <= patch_version(current):
    raise GateError('Only newer stable patches in the accepted series allowed')
  if dependency.get('status') != 'checked':
    raise GateError('Dependency metadata unavailable')
  if target != dependency.get('candidate'):
    raise GateError('Tested candidate differs from current eligible patch')
  if not re.fullmatch(r'[\w./-]+@sha256:[a-f0-9]{64}', candidate['image']):
    raise GateError('Immutable candidate image required')
  if dependency.get('support_expired'):
    raise GateError('Framework support expired')
  reviewed = set(settings.get('reviewed_advisories', []))
  unknown = {a['id'] for a in dependency.get('advisories', [])} - reviewed
  if unknown:
    raise GateError('New advisory applicability requires review')
  # A changed bulletin index cannot silently inherit the old review.
  vendor = check.get('vendor_index', {}).get('sha256')
  if vendor != config['rollout'].get('reviewed_vendor_index'):
    raise GateError('Changed vendor advisory index requires review')
  fingerprint = hashlib.sha256(
    json.dumps(
      {
        'source': candidate['commit'],
        'image': candidate['image'],
        'version': target,
      },
      sort_keys=True,
    ).encode()
  ).hexdigest()
  return candidate, fingerprint


class Runner:
  """Persist intent before every device write and recover interrupted runs."""

  def __init__(self, config: dict, devices: object, *, clock=None, sleep=None):
    self.config = config
    self.settings = config['rollout']
    self.root = Path(config['state']) / 'production'
    self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    self.path = self.root / 'state.json'
    self.state = read_json(
      self.path,
      {
        'schema': 1,
        'devices': {},
        'outbox': [],
        'active': None,
      },
    )
    self.devices = devices
    self.clock = clock or time.time
    self.sleep = sleep or time.sleep

  def save(self) -> None:
    self.state['updated'] = self.clock()
    atomic_json(self.path, self.state)

  def transition(self, phase: str, timeout: int, **fields: object) -> None:
    self.state['active'].update(
      phase=phase,
      deadline=self.clock() + timeout,
      **fields,
    )
    self.save()

  def queue(self, title: str, detail: str, identity: object) -> None:
    item = event(title, detail, identity)
    if item['fingerprint'] in self.state.get('sent', []):
      return
    if not any(
      e['fingerprint'] == item['fingerprint'] for e in self.state['outbox']
    ):
      self.state['outbox'].append(item)
      self.save()

  def flush(self) -> None:
    if not self.state['outbox']:
      return
    settings = self.config.get('notifications', {})
    if not settings.get('enabled'):
      raise GateError('Deployment requires enabled outcome notifications')
    # Send one event per message so the subject contains device and outcome.
    while self.state['outbox']:
      item = self.state['outbox'][0]
      send_email(settings, [item])
      self.state['outbox'].pop(0)
      self.state.setdefault('sent', []).append(item['fingerprint'])
      self.state['last_mail_submission'] = self.clock()
      self.save()

  def observe(self, name: str, manifest: dict, seconds: int) -> dict:
    """Require fresh samples, expected firmware, scraping and steady uptime."""
    connect_by = self.clock() + self.settings.get('reconnect_seconds', 300)
    complete_by = connect_by + seconds
    started = None
    previous = None
    failures = 0
    last_error = 'Device has not returned fresh readings'
    while True:
      try:
        health = self.devices.health(name, manifest)
        uptime = health['uptime']
        if previous is not None and uptime < previous - 1:
          raise GateError('Device restarted during acceptance observation')
        previous = uptime
        failures = 0
        if started is None:
          started = self.clock()
        self.state['active']['last_health'] = health
        self.state['active']['healthy_since'] = started
        if self.clock() - started >= seconds:
          return health
      except (OSError, ValueError, RuntimeError) as exc:
        if isinstance(exc, GateError):
          raise
        # Adapters emit safe gate messages, not raw credential-bearing output.
        last_error = type(exc).__name__
        failures += 1
        if previous is not None and failures >= 3:
          raise GateError(
            'Three consecutive health polls failed; expected fresh values '
            'and healthy Prometheus collection'
          ) from None
        # A single failed HTTP request is retried. Three consecutive failed
        # polls fail acceptance; monotonic uptime still detects a reboot.
      if self.clock() >= complete_by:
        raise GateError('Continuous healthy observation exceeded 1200 s limit')
      if started is None and self.clock() >= connect_by:
        raise GateError(
          'No verified fresh readings within 300 s; actual unavailable '
          f'({last_error})'
        )
      self.state['active']['last_observation'] = self.clock()
      self.save()
      self.sleep(self.settings.get('poll_seconds', 10))

  def finish(self, outcome: str, detail: str) -> None:
    active = self.state['active']
    name = active['device']
    active.update(outcome=outcome, detail=detail, ended=self.clock())
    history = self.root / 'history'
    history.mkdir(exist_ok=True, mode=0o700)
    atomic_json(history / f'{active["id"]}.json', active)
    device = self.state['devices'].setdefault(name, {})
    device['last_result'] = dict(active)
    self.state['active'] = None
    self.save()

  def recover(self, reason: str) -> None:
    """One bounded rollback attempt; never promote a partially verified image."""
    active = self.state['active']
    name = active['device']
    device = self.state['devices'][name]
    device.setdefault('quarantined', {})[active['fingerprint']] = reason
    self.save()
    if active['phase'] == 'PREPARING':
      self.queue(
        f'{name}: firmware update blocked; device unchanged',
        'Production release preparation did not complete. Expected all '
        'release gates to pass. ' + reason,
        [active['id'], 'preparation'],
      )
      self.finish('BLOCKED', reason)
      return
    previous = active['previous']
    rollback_started = active.get('rollback_started', False)
    try:
      verify_manifest(previous)
      if rollback_started:
        # Process died during recovery: inspect first; never repeat a write.
        self.transition('ROLLBACK_VERIFY', 1500)
      else:
        self.transition('ROLLBACK_UPLOAD', 600, rollback_started=True)
        self.devices.upload(name, previous)
        self.transition('ROLLBACK_VERIFY', 1500)
      health = self.observe(
        name,
        previous,
        self.settings.get('validation_seconds', 900),
      )
      device['baseline'] = previous
      device['last_health'] = health
      detail = (
        f'{reason}\nKnown-good firmware restored and fresh readings '
        f'verified: {json.dumps(health, sort_keys=True)}. '
        'The failed candidate is quarantined; no further devices updated.'
      )
      self.queue(
        f'{name}: update failed; rollback recovered fresh readings',
        detail,
        [active['id'], 'recovered'],
      )
      self.finish('ROLLED_BACK', detail)
    except (
      OSError,
      ValueError,
      RuntimeError,
      subprocess.SubprocessError,
    ) as exc:
      detail = (
        f'{reason}\nRollback could not be verified ({type(exc).__name__}). '
        'Actual verified readings: unavailable; expected fresh sensor '
        'values and known-good firmware. Physical recovery may be needed. '
        'Automatic deployment is halted.'
      )
      device['manual_recovery_required'] = True
      self.queue(
        f'{name}: rollback failed; readings unavailable, expected fresh',
        detail,
        [active['id'], 'manual-recovery'],
      )
      self.finish('RECOVERY_REQUIRED', detail)

  def deploy(self, name: str, candidate: dict, fingerprint: str) -> bool:
    device = self.state['devices'][name]
    previous = device['baseline']
    verify_manifest(previous)
    self.devices.health(name, previous)
    identifier = f'{int(self.clock())}-{name}-{fingerprint[:12]}'
    release = self.root / 'releases' / identifier
    release.mkdir(parents=True, mode=0o700)
    self.state['active'] = {
      'id': identifier,
      'device': name,
      'fingerprint': fingerprint,
      'previous': previous,
      'candidate': candidate,
      'phase': 'PREPARING',
      'started': self.clock(),
      'deadline': self.clock() + 5400,
    }
    self.save()
    try:
      self.devices.preflight_rollback(name, previous)
      manifest = self.devices.prepare(name, candidate, release)
      verify_manifest(manifest)
      atomic_json(release / 'manifest.json', manifest)
      self.transition('UPLOAD', 600, manifest=manifest)
      self.devices.upload(name, manifest)
      self.transition('VERIFY', 1500)
      health = self.observe(
        name,
        manifest,
        self.settings.get('validation_seconds', 900),
      )
      device['baseline'] = manifest
      device['last_health'] = health
      self.save()
      detail = (
        f'Framework {previous["dependency_version"]} → '
        f'{manifest["dependency_version"]}. '
        f'Firmware identity confirmed; {self.settings.get("validation_seconds", 900)} s '
        'of healthy operation completed. '
        f'Readings: {json.dumps(health, sort_keys=True)}. '
        'Previous production image retained for recovery.'
      )
      self.queue(
        f'{name}: firmware updated; fresh readings verified',
        detail,
        [identifier, 'success'],
      )
      self.finish('UPDATED', detail)
      return True
    except (
      OSError,
      ValueError,
      RuntimeError,
      subprocess.SubprocessError,
    ) as exc:
      reason = safe_reason(exc)
      self.recover(reason)
      return False

  def run(self, *, watchdog: bool = False, fleet_once: bool = False) -> dict:
    if self.state.get('active'):
      name = self.state['active']['device']
      self.recover('Previous deployment runner stopped before acceptance')
      self.flush()
      outcome = self.state['devices'][name]['last_result']['outcome']
      return {'state': outcome, 'device': name}
    self.flush()
    if watchdog:
      return {'state': 'IDLE'}
    if not self.settings.get('enabled'):
      return {'state': 'DISABLED'}
    for name, device in self.state['devices'].items():
      if device.get('manual_recovery_required'):
        return {'state': 'RECOVERY_REQUIRED', 'device': name}
    order = ['office', 'dfm']
    once = self.settings.get('fleet_once', {})
    if fleet_once:
      if (
        once.get('enabled') is not True
        or self.clock() > once.get('expires', 0)
        or not once.get('id')
      ):
        return {'state': 'FLEET_NOT_AUTHORIZED'}
      if once['id'] in self.state.get('completed_fleet_runs', []):
        return {'state': 'FLEET_ALREADY_COMPLETE'}
      order = ['bedroom', 'livingroom', 'outside', 'kid']
      if any(
        name not in self.settings['devices']
        or 'baseline' not in self.state['devices'].get(name, {})
        for name in order
      ):
        return {'state': 'FLEET_NOT_AUTHORIZED'}
      canary = self.state['devices'].get('office', {})
      baseline = canary.get('baseline', {})
      if (
        baseline.get('dependency_version') != once.get('dependency_version')
        or baseline.get('image') != once.get('image')
        or baseline.get('commit') != once.get('source_commit')
        or canary.get('last_result', {}).get('outcome') != 'UPDATED'
      ):
        return {'state': 'CANARY_NOT_ACCEPTED'}
      self.devices.health('office', baseline)
    results = {}
    for name in order:
      if name not in self.settings['devices']:
        continue
      device = self.state['devices'].get(name, {})
      if device.get('manual_recovery_required'):
        return {'state': 'RECOVERY_REQUIRED', 'device': name}
      try:
        baseline = device['baseline']
        verify_manifest(baseline)
        candidate, fingerprint = select_candidate(
          self.config,
          name,
          baseline,
          self.clock(),
        )
        if fleet_once and any(
          [
            candidate.get('image') != once['image'],
            candidate.get('commit') != once['source_commit'],
            candidate.get('candidate_version') != once['dependency_version'],
          ]
        ):
          raise GateError('Fleet candidate differs from the accepted canary')
        if fingerprint == 'UNCHANGED':
          results[name] = 'UNCHANGED'
          continue
        if fingerprint in device.get('quarantined', {}):
          return {'state': 'QUARANTINED', 'device': name}
        if not self.deploy(name, candidate, fingerprint):
          results[name] = 'FAILED'
        else:
          results[name] = 'UPDATED'
      except (
        KeyError,
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
      ) as exc:
        reason = safe_reason(exc)
        self.queue(
          f'{name}: firmware update blocked; device unchanged',
          'Actual release gates: incomplete; expected all checks passed. '
          + reason,
          [name, 'gate', reason],
        )
        self.flush()
        return {'state': 'BLOCKED', 'device': name, 'reason': reason}
      # Mail failure leaves the completed device outcome in the outbox;
      # it must not be recast as a pre-deployment gate failure.
      self.flush()
      if results.get(name) == 'FAILED':
        return {'state': 'STOPPED_AFTER_FAILURE', 'device': name}
    if fleet_once:
      self.state.setdefault('completed_fleet_runs', []).append(once['id'])
      self.save()
    return {'state': 'COMPLETE', 'devices': results}


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
    '--config', type=Path, default=Path(__file__).with_name('config.json')
  )
  mode = parser.add_mutually_exclusive_group()
  mode.add_argument('--watchdog', action='store_true')
  mode.add_argument('--fleet-once', action='store_true')
  args = parser.parse_args()
  os.umask(0o077)
  config = read_json(args.config)
  if not config.get('rollout'):
    print(json.dumps({'state': 'NOT_CONFIGURED'}))
    return
  from release_devices import Devices

  runner = Runner(config, Devices(config))
  with (runner.root / 'run.lock').open('a') as lock:
    try:
      fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
      # Independent stalled-run alert; do not corrupt the runner's journal.
      active = read_json(runner.path).get('active')
      if args.watchdog and active and time.time() > active['deadline']:
        marker = runner.root / 'stalled-alert.json'
        if read_json(marker).get('id') != active['id']:
          send_email(
            config['notifications'],
            [
              event(
                f'{active["device"]}: firmware runner stalled beyond deadline',
                f'Actual stage {active["phase"]} exceeded its bounded deadline. '
                'Expected completion before that deadline. Device recovery '
                'will resume when the runner releases its lock.',
                active['id'],
              )
            ],
          )
          atomic_json(marker, {'id': active['id']})
      print(json.dumps({'state': 'BUSY'}))
      return
    # Reload after acquiring the lock to avoid a journal read/write race.
    runner = Runner(config, Devices(config))

    def interrupted(signum: int, frame: object) -> None:
      raise InterruptedError('Deployment interrupted')

    signal.signal(signal.SIGTERM, interrupted)
    with (Path(config['state']) / 'run.lock').open('a') as build_lock:
      try:
        fcntl.flock(build_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        print(json.dumps({'state': 'BUILD_BUSY'}))
        return
      result = runner.run(watchdog=args.watchdog, fleet_once=args.fleet_once)
    print(json.dumps(result))
    if result['state'] in {
      'BLOCKED',
      'RECOVERY_REQUIRED',
      'QUARANTINED',
      'STOPPED_AFTER_FAILURE',
      'FLEET_NOT_AUTHORIZED',
      'CANARY_NOT_ACCEPTED',
    }:
      raise SystemExit(1)


if __name__ == '__main__':
  main()
