"""Exercise interrupted uploads, policy stops and recovery using fake devices."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rollout import GateError, Runner, select_candidate, verify_manifest


class FakeClock:
  def __init__(self):
    self.now = 1000000

  def __call__(self):
    return self.now

  def sleep(self, seconds):
    self.now += seconds


class FakeDevices:
  def __init__(self, root):
    self.root = root
    self.uploads = []
    self.running = 'old'
    self.fail_new = False
    self.fail_rollback = False
    self.fail_prepare = False
    self.fail_preflight = False
    self.decreasing = False
    self.uptime = 100

  def prepare(self, name, candidate, release):
    if self.fail_prepare:
      raise RuntimeError('Private preparation detail must not reach email')
    binary = release / 'production.bin'
    binary.write_bytes(b'production')
    return {
      'artifact': str(binary),
      'sha256': hashlib.sha256(b'production').hexdigest(),
      'deployable': True,
      'build_id': 'new',
      'dependency_version': '2026.10.1',
    }

  def preflight_rollback(self, name, manifest):
    if self.fail_preflight:
      raise OSError('Recovery tooling unavailable')

  def upload(self, name, manifest):
    self.uploads.append(manifest['build_id'])
    self.running = manifest['build_id']
    if self.fail_rollback and self.running == 'old':
      raise OSError('Unavailable')

  def health(self, name, manifest):
    if self.fail_new and self.running == 'new':
      raise ValueError('Stale readings')
    if self.running != manifest['build_id']:
      raise ValueError('Wrong firmware')
    self.uptime += -5 if self.decreasing else 5
    return {'uptime': self.uptime, 'sample_age': 2, 'temperature_c': 20}


class RolloutTests(unittest.TestCase):
  def setUp(self):
    self.temp = tempfile.TemporaryDirectory()
    self.addCleanup(self.temp.cleanup)
    self.root = Path(self.temp.name)
    self.clock = FakeClock()
    self.config = {
      'state': str(self.root),
      'notifications': {'enabled': True},
      'rollout': {
        'enabled': True,
        'validation_seconds': 20,
        'reconnect_seconds': 30,
        'poll_seconds': 5,
        'reviewed_vendor_index': 'reviewed',
        'devices': {
          'office': {
            'dependency': 'esphome',
            'approved_source_commit': 'abc',
            'reviewed_advisories': ['reviewed-advisory'],
          }
        },
      },
    }
    binary = self.root / 'previous.production.bin'
    binary.write_bytes(b'old')
    self.baseline = {
      'artifact': str(binary),
      'sha256': hashlib.sha256(b'old').hexdigest(),
      'deployable': True,
      'build_id': 'old',
      'dependency_version': '2026.10.0',
    }
    self.devices = FakeDevices(self.root)
    self.runner = Runner(
      self.config, self.devices, clock=self.clock, sleep=self.clock.sleep
    )
    self.runner.state['devices']['office'] = {'baseline': self.baseline}
    self.runner.save()
    self.candidate = {
      'state': 'HOST_TESTED_AWAITING_RELEASE_REVIEW',
      'deployable': False,
      'credential_mode': 'no_production_credentials',
      'commit': 'abc',
      'candidate_version': '2026.10.1',
      'image': 'repo/image@sha256:' + 'a' * 64,
    }
    self.run_id = '20261102T145839Z-42c62e27'
    folder = self.root / 'runs' / self.run_id / 'office'
    folder.mkdir(parents=True)
    self.candidate_path = folder / 'candidate.json'
    self.write(self.candidate_path, self.candidate)
    self.write(self.root / 'office-last.json', {'run_id': self.run_id})
    self.check = {
      'state': 'CHECKED_PARTIAL_COVERAGE',
      'ended': self.clock(),
      'vendor_index': {'sha256': 'reviewed'},
      'dependencies': {
        'esphome': {
          'status': 'checked',
          'candidate': '2026.10.1',
          'advisories': [],
        }
      },
    }
    self.write(self.root / 'latest-check.json', self.check)
    self.write(
      self.root / 'latest-build.json',
      {
        'state': 'COMPLETE_BUILD_ONLY',
        'ended': self.clock(),
        'profiles': {'office': self.candidate},
      },
    )
    self.write(
      self.candidate_path.parent.parent / 'report.json',
      {
        'state': 'COMPLETE_BUILD_ONLY',
        'profiles': {'office': self.candidate},
      },
    )

  def write(self, path, value):
    path.write_text(json.dumps(value))

  def test_success_preserves_old_image_and_promotes_after_health(self):
    with patch('rollout.send_email') as mail:
      result = self.runner.run()
    self.assertEqual(result['devices']['office'], 'UPDATED')
    self.assertEqual(self.devices.uploads, ['new'])
    self.assertGreaterEqual(self.clock(), 1000020)
    self.assertEqual(
      self.runner.state['devices']['office']['baseline']['build_id'], 'new'
    )
    self.assertTrue(Path(self.baseline['artifact']).exists())
    mail.assert_called_once()

  def test_stale_new_samples_trigger_one_rollback_and_quarantine(self):
    self.devices.fail_new = True
    with patch('rollout.send_email'):
      result = self.runner.run()
      second = self.runner.run()
    self.assertEqual(result['state'], 'STOPPED_AFTER_FAILURE')
    self.assertEqual(second['state'], 'QUARANTINED')
    self.assertEqual(self.devices.uploads, ['new', 'old'])
    self.assertEqual(
      self.runner.state['devices']['office']['baseline'], self.baseline
    )

  def test_rollback_failure_halts_future_deployments(self):
    self.devices.fail_new = self.devices.fail_rollback = True
    with patch('rollout.send_email'):
      self.runner.run()
      result = self.runner.run()
    self.assertEqual(result['state'], 'RECOVERY_REQUIRED')
    self.assertEqual(self.devices.uploads, ['new', 'old'])

  def test_interrupted_upload_recovers_before_any_new_work(self):
    self.runner.state['active'] = {
      'id': 'interrupted',
      'phase': 'UPLOAD',
      'device': 'office',
      'previous': self.baseline,
      'fingerprint': 'bad',
    }
    self.devices.running = 'new'
    with patch('rollout.send_email'):
      result = self.runner.run(watchdog=True)
    self.assertEqual(result['state'], 'ROLLED_BACK')
    self.assertEqual(self.devices.uploads, ['old'])

  def test_interrupted_rollback_does_not_repeat_flash(self):
    self.runner.state['active'] = {
      'id': 'interrupted',
      'phase': 'ROLLBACK_UPLOAD',
      'device': 'office',
      'previous': self.baseline,
      'fingerprint': 'bad',
      'rollback_started': True,
    }
    self.devices.running = 'new'
    with patch('rollout.send_email'):
      self.runner.run(watchdog=True)
    self.assertEqual(self.devices.uploads, [])
    self.assertTrue(
      self.runner.state['devices']['office']['manual_recovery_required']
    )

  def test_interrupted_preparation_never_touches_device(self):
    self.runner.state['active'] = {
      'id': 'interrupted',
      'phase': 'PREPARING',
      'device': 'office',
      'previous': self.baseline,
      'fingerprint': 'bad',
    }
    with patch('rollout.send_email'):
      self.runner.run(watchdog=True)
    self.assertEqual(self.devices.uploads, [])

  def test_preparation_error_is_private_and_does_not_flash(self):
    self.devices.fail_prepare = True
    with patch('rollout.send_email') as mail:
      self.runner.run()
    self.assertEqual(self.devices.uploads, [])
    self.assertNotIn('Private preparation', str(mail.call_args))

  def test_missing_recovery_tooling_stops_before_upload(self):
    self.devices.fail_preflight = True
    with patch('rollout.send_email'):
      result = self.runner.run()
    self.assertEqual(result['state'], 'STOPPED_AFTER_FAILURE')
    self.assertEqual(self.devices.uploads, [])

  def test_notification_failure_leaves_outbox_for_watchdog_retry(self):
    with patch('rollout.send_email', side_effect=OSError('mail down')):
      with self.assertRaises(OSError):
        self.runner.run()
    self.assertTrue(self.runner.state['outbox'])
    with patch('rollout.send_email') as mail:
      self.runner.run(watchdog=True)
    self.assertFalse(self.runner.state['outbox'])
    mail.assert_called_once()

  def test_bad_policy_is_reported_once_and_never_flashes(self):
    self.candidate['candidate_version'] = '2026.11.0'
    self.write(self.candidate_path, self.candidate)
    with patch('rollout.send_email') as mail:
      self.runner.run()
      self.runner.run()
    self.assertEqual(self.devices.uploads, [])
    mail.assert_called_once()

  def test_reboot_during_observation_rejected(self):
    self.devices.decreasing = True
    self.runner.state['active'] = {}
    with self.assertRaisesRegex(GateError, 'restarted'):
      self.runner.observe('office', self.baseline, 20)

  def test_tampered_previous_binary_prevents_update(self):
    Path(self.baseline['artifact']).write_bytes(b'tampered')
    with patch('rollout.send_email'):
      self.assertEqual(self.runner.run()['state'], 'BLOCKED')
    self.assertEqual(self.devices.uploads, [])

  def test_unresolved_other_device_recovery_blocks_all_new_uploads(self):
    self.runner.state['devices']['dfm'] = {'manual_recovery_required': True}
    result = self.runner.run()
    self.assertEqual(result, {'state': 'RECOVERY_REQUIRED', 'device': 'dfm'})
    self.assertEqual(self.devices.uploads, [])

  def test_fake_test_binary_manifest_rejected(self):
    with self.assertRaises(GateError):
      verify_manifest(self.candidate)

  def test_new_advisory_and_changed_vendor_index_block(self):
    for change in ['advisory', 'vendor']:
      with self.subTest(change=change):
        check = json.loads(json.dumps(self.check))
        if change == 'advisory':
          check['dependencies']['esphome']['advisories'] = [{'id': 'new'}]
        else:
          check['vendor_index']['sha256'] = 'new'
        self.write(self.root / 'latest-check.json', check)
        with self.assertRaises(GateError):
          select_candidate(self.config, 'office', self.baseline, self.clock())

  def test_altered_candidate_image_does_not_inherit_test_success(self):
    self.candidate['image'] = 'repo/image@sha256:' + 'b' * 64
    self.write(self.candidate_path, self.candidate)
    with self.assertRaisesRegex(GateError, 'successful build report'):
      select_candidate(self.config, 'office', self.baseline, self.clock())

  def test_transient_poll_failure_after_five_minutes_is_retried(self):
    original = self.devices.health
    calls = 0

    def one_failed_request(name, manifest):
      nonlocal calls
      calls += 1
      if calls == 65:
        raise OSError('Transient request failure')
      return original(name, manifest)

    self.devices.health = one_failed_request
    self.runner.state['active'] = {}
    health = self.runner.observe('office', self.baseline, 400)
    self.assertEqual(health['sample_age'], 2)
    self.assertEqual(self.clock(), 1000400)

  def test_interrupted_recovery_failure_reports_required_action(self):
    self.runner.state['active'] = {
      'id': 'interrupted',
      'phase': 'UPLOAD',
      'device': 'office',
      'previous': self.baseline,
      'fingerprint': 'bad',
    }
    self.devices.fail_rollback = True
    with patch('rollout.send_email'):
      result = self.runner.run(watchdog=True)
    self.assertEqual(result['state'], 'RECOVERY_REQUIRED')

  def test_stale_failed_build_and_unapproved_source_rejected(self):
    for state, ended, commit in [
      ('FAILED', self.clock(), 'abc'),
      ('COMPLETE_BUILD_ONLY', 0, 'abc'),
      ('COMPLETE_BUILD_ONLY', self.clock(), 'unreviewed'),
    ]:
      with self.subTest(state=state, ended=ended, commit=commit):
        self.write(
          self.root / 'latest-build.json', {'state': state, 'ended': ended}
        )
        self.candidate['commit'] = commit
        self.write(self.candidate_path, self.candidate)
        with self.assertRaises(GateError):
          select_candidate(self.config, 'office', self.baseline, self.clock())

  def authorize_fleet(self):
    self.config['rollout']['fleet_once'] = {
      'id': 'approved-once',
      'enabled': True,
      'expires': self.clock() + 1000,
      'dependency_version': '2026.10.1',
      'image': self.candidate['image'],
      'source_commit': self.candidate['commit'],
    }
    canary = dict(
      self.baseline,
      dependency_version='2026.10.1',
      image=self.candidate['image'],
      commit=self.candidate['commit'],
    )
    self.runner.state['devices']['office']['baseline'] = canary
    self.runner.state['devices']['office']['last_result'] = {
      'outcome': 'UPDATED'
    }
    for name in ['bedroom', 'livingroom', 'outside', 'kid']:
      self.config['rollout']['devices'][name] = dict(
        self.config['rollout']['devices']['office']
      )
      self.runner.state['devices'][name] = {'baseline': dict(self.baseline)}

  def test_normal_weekly_command_cannot_update_fleet(self):
    self.authorize_fleet()
    with patch(
      'rollout.select_candidate', return_value=(self.candidate, 'UNCHANGED')
    ) as select:
      result = self.runner.run()
    self.assertEqual(result['devices'], {'office': 'UNCHANGED'})
    self.assertEqual([c.args[1] for c in select.call_args_list], ['office'])
    self.assertEqual(self.devices.uploads, [])

  def test_fleet_command_requires_complete_unexpired_authorization(self):
    self.assertEqual(
      self.runner.run(fleet_once=True)['state'], 'FLEET_NOT_AUTHORIZED'
    )
    self.authorize_fleet()
    self.config['rollout']['fleet_once']['expires'] = 0
    self.assertEqual(
      self.runner.run(fleet_once=True)['state'], 'FLEET_NOT_AUTHORIZED'
    )
    self.config['rollout']['fleet_once']['expires'] = self.clock() + 1000
    del self.config['rollout']['devices']['kid']
    self.assertEqual(
      self.runner.run(fleet_once=True)['state'], 'FLEET_NOT_AUTHORIZED'
    )
    self.assertEqual(self.devices.uploads, [])

  def test_fleet_rejects_unaccepted_canary_and_different_candidate(self):
    self.authorize_fleet()
    self.runner.state['devices']['office']['last_result']['outcome'] = (
      'ROLLED_BACK'
    )
    self.assertEqual(
      self.runner.run(fleet_once=True)['state'], 'CANARY_NOT_ACCEPTED'
    )
    self.runner.state['devices']['office']['last_result']['outcome'] = 'UPDATED'
    candidate = dict(self.candidate, image='different')
    with (
      patch('rollout.select_candidate', return_value=(candidate, 'new')),
      patch('rollout.send_email'),
    ):
      self.assertEqual(self.runner.run(fleet_once=True)['state'], 'BLOCKED')
    self.assertEqual(self.devices.uploads, [])

  def test_fleet_serial_order_completion_and_no_automatic_repeat(self):
    self.authorize_fleet()
    with (
      patch('rollout.select_candidate', return_value=(self.candidate, 'new')),
      patch.object(self.runner, 'deploy', return_value=True) as deploy,
    ):
      result = self.runner.run(fleet_once=True)
      repeated = self.runner.run(fleet_once=True)
    self.assertEqual(
      [c.args[0] for c in deploy.call_args_list],
      ['bedroom', 'livingroom', 'outside', 'kid'],
    )
    self.assertEqual(result['state'], 'COMPLETE')
    self.assertEqual(repeated['state'], 'FLEET_ALREADY_COMPLETE')

  def test_fleet_stops_after_first_failed_device(self):
    self.authorize_fleet()
    with (
      patch('rollout.select_candidate', return_value=(self.candidate, 'new')),
      patch.object(self.runner, 'deploy', side_effect=[True, False]) as deploy,
    ):
      result = self.runner.run(fleet_once=True)
    self.assertEqual(
      [c.args[0] for c in deploy.call_args_list], ['bedroom', 'livingroom']
    )
    self.assertEqual(
      result, {'state': 'STOPPED_AFTER_FAILURE', 'device': 'livingroom'}
    )


if __name__ == '__main__':
  unittest.main()
