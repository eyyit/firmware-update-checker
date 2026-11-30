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

  def test_failed_build_uses_successful_requested_profile(self):
    build = json.loads((self.root / 'latest-build.json').read_text())
    build.update(state='FAILED', error='One or more firmware profiles failed')
    self.write(self.root / 'latest-build.json', build)
    report_path = self.candidate_path.parent.parent / 'report.json'
    tested = json.loads(report_path.read_text())
    tested.update(state='FAILED', error='One or more firmware profiles failed')
    self.write(report_path, tested)
    selected, fingerprint = select_candidate(
      self.config, 'office', self.baseline, self.clock()
    )
    self.assertEqual(selected, self.candidate)
    self.assertNotEqual(fingerprint, 'UNCHANGED')
    build['profiles']['office'] = {'state': 'FAILED'}
    self.write(self.root / 'latest-build.json', build)
    with self.assertRaisesRegex(GateError, 'profile failed'):
      select_candidate(self.config, 'office', self.baseline, self.clock())
    build['profiles']['office'] = self.candidate
    build['error'] = 'Docker host unavailable'
    self.write(self.root / 'latest-build.json', build)
    with self.assertRaisesRegex(GateError, 'check/build'):
      select_candidate(self.config, 'office', self.baseline, self.clock())

  def configure_groups(self, followers=True, dfm=True):
    self.config['rollout']['validation_seconds'] = 900
    names = ['office']
    if followers:
      names.extend(['bedroom', 'livingroom', 'outside', 'kid'])
    if dfm:
      names.append('dfm')
    for name in names:
      self.config['rollout']['devices'][name] = dict(
        self.config['rollout']['devices']['office']
      )
      if name not in self.runner.state['devices']:
        binary = self.root / f'{name}-old.bin'
        binary.write_bytes(b'old')
        self.runner.state['devices'][name] = {
          'baseline': dict(
            self.baseline,
            artifact=str(binary),
            build_id=f'{name}-old',
          )
        }
    groups = {
      'environment': {
        'canary': 'office',
        'followers': ['bedroom', 'livingroom', 'outside', 'kid']
        if followers
        else [],
        'follower_validation_seconds': 20,
      }
    }
    if dfm:
      groups['dfm'] = {'canary': 'dfm', 'followers': []}
    self.config['rollout']['groups'] = groups
    self.runner.save()

  def candidate_for(self, name, **changes):
    return dict(self.candidate, **changes)

  def select_for(self, name, fingerprint='new', **changes):
    return self.candidate_for(name, **changes), fingerprint

  def promotion_deploy(self, calls, failures=()):
    def deploy(name, candidate, fingerprint, validation_seconds=None):
      calls.append((name, validation_seconds))
      if name in failures:
        return False
      device = self.runner.state['devices'][name]
      device['baseline'].update(
        build_id=f'{name}-new',
        commit=candidate['commit'],
        image=candidate['image'],
        dependency_version=candidate['candidate_version'],
      )
      device['last_result'] = {'outcome': 'UPDATED'}
      if name == 'office':
        self.devices.running = device['baseline']['build_id']
      return True

    return deploy

  def patch_group_selection(self, mapping):
    def selected(config, name, baseline, now):
      return mapping.get(name, self.select_for(name))

    return patch('rollout.select_candidate', side_effect=selected)

  def test_groups_use_full_canary_and_short_follower_windows(self):
    self.configure_groups()
    calls = []
    with (
      self.patch_group_selection({}),
      patch.object(
        self.runner,
        'deploy',
        side_effect=self.promotion_deploy(calls),
      ),
    ):
      result = self.runner.run()
    self.assertEqual(result['state'], 'COMPLETE')
    self.assertEqual(
      calls,
      [
        ('office', 900),
        ('bedroom', 20),
        ('livingroom', 20),
        ('outside', 20),
        ('kid', 20),
        ('dfm', 900),
      ],
    )

  def test_failed_canary_blocks_environment_followers_but_runs_dfm(self):
    self.configure_groups()
    calls = []
    with (
      self.patch_group_selection({}),
      patch.object(
        self.runner,
        'deploy',
        side_effect=self.promotion_deploy(calls, failures={'office'}),
      ),
      patch('rollout.send_email'),
    ):
      result = self.runner.run()
    self.assertEqual(result['state'], 'GROUP_FAILURES')
    self.assertEqual([name for name, _ in calls], ['office', 'dfm'])
    self.assertEqual(
      result['groups']['environment']['state'], 'STOPPED_AFTER_FAILURE'
    )

  def test_failed_follower_stops_environment_and_dfm_runs(self):
    self.configure_groups()
    calls = []
    with (
      self.patch_group_selection({}),
      patch.object(
        self.runner,
        'deploy',
        side_effect=self.promotion_deploy(calls, failures={'bedroom'}),
      ),
      patch('rollout.send_email'),
    ):
      result = self.runner.run()
    self.assertEqual(result['state'], 'GROUP_FAILURES')
    self.assertEqual([name for name, _ in calls], ['office', 'bedroom', 'dfm'])

  def test_follower_candidate_must_match_accepted_canary(self):
    self.configure_groups(followers=True, dfm=False)
    calls = []
    mapping = {
      'bedroom': self.select_for(
        'bedroom', image='repo/image@sha256:' + 'b' * 64
      )
    }
    with (
      self.patch_group_selection(mapping),
      patch.object(
        self.runner, 'deploy', side_effect=self.promotion_deploy(calls)
      ),
      patch('rollout.send_email'),
    ):
      result = self.runner.run()
    self.assertEqual(result['state'], 'GROUP_FAILURES')
    self.assertEqual([name for name, _ in calls], ['office'])
    self.assertEqual(result['groups']['environment']['state'], 'BLOCKED')

  def test_unchanged_followers_skip_metadata_only_candidate_change(self):
    self.configure_groups(followers=True, dfm=False)
    self.candidate['commit'] = 'new-metadata-commit'
    calls = []
    unchanged = {
      name: self.select_for(name, 'UNCHANGED')
      for name in ['office', 'bedroom', 'livingroom', 'outside', 'kid']
    }
    with (
      self.patch_group_selection(unchanged),
      patch.object(
        self.runner, 'deploy', side_effect=self.promotion_deploy(calls)
      ),
    ):
      result = self.runner.run()
    self.assertEqual(result['state'], 'COMPLETE')
    self.assertEqual(calls, [])
    self.assertEqual(
      result['groups']['environment']['devices']['kid'], 'UNCHANGED'
    )

  def test_manual_recovery_stops_only_its_group(self):
    self.configure_groups()
    self.runner.state['devices']['bedroom']['manual_recovery_required'] = True
    calls = []
    with (
      self.patch_group_selection({}),
      patch.object(
        self.runner, 'deploy', side_effect=self.promotion_deploy(calls)
      ),
    ):
      result = self.runner.run()
    self.assertEqual(result['state'], 'GROUP_FAILURES')
    self.assertEqual([name for name, _ in calls], ['dfm'])
    self.assertEqual(
      result['groups']['environment']['state'], 'RECOVERY_REQUIRED'
    )

  def test_follower_rollback_reuses_short_validation_window(self):
    self.configure_groups(followers=True, dfm=False)
    self.devices.running = 'bedroom-old'
    self.devices.fail_new = True
    durations = []
    original = self.runner.observe

    def observe(name, manifest, seconds):
      durations.append(seconds)
      return original(name, manifest, seconds)

    with (
      patch.object(self.runner, 'observe', side_effect=observe),
      patch('rollout.send_email'),
    ):
      self.runner.deploy(
        'bedroom', self.candidate, 'f' * 16, validation_seconds=20
      )
    self.assertEqual(durations, [20, 20])
    self.assertEqual(
      self.runner.state['devices']['bedroom']['last_result']['outcome'],
      'ROLLED_BACK',
    )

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
    self.config['rollout']['validation_seconds'] = 900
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
    self.assertEqual(
      [c.kwargs['validation_seconds'] for c in deploy.call_args_list],
      [20, 20, 20, 20],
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

  def test_frozen_uptime_cannot_pass_acceptance(self):
    self.runner.state['active'] = {'device': 'office'}
    self.devices.health = lambda name, manifest: {'uptime': 100, 'healthy': True}
    with self.assertRaises(GateError) as ctx:
      self.runner.observe('office', {'build_id': 'b1'}, seconds=60, min_polls=3)
    self.assertIn('Uptime did not advance', str(ctx.exception))

  def test_canary_duration_ignores_wall_clock_steps(self):
    wall = [1000.0]
    mono = [100.0]
    polls = [0]
    def sleep_fn(dt):
      mono[0] += dt
      wall[0] += dt
      # Simulate +1000s NTP wall-clock jump on poll 2
      if polls[0] == 2:
        wall[0] += 1000.0
    runner = Runner(
      self.config,
      self.devices,
      clock=lambda: wall[0],
      monotonic=lambda: mono[0],
      sleep=sleep_fn,
    )
    runner.state['active'] = {'device': 'office'}
    def advancing_health(name, manifest):
      polls[0] += 1
      return {'uptime': 50 + int(mono[0] - 100.0), 'healthy': True}
    self.devices.health = advancing_health
    runner.observe('office', {'build_id': 'b1'}, seconds=60, min_polls=3)
    self.assertGreaterEqual(mono[0] - 100.0, 60)

  def test_disabled_notifications_block_before_prepare_or_upload(self):
    self.config['notifications']['enabled'] = False
    result = self.runner.run()
    self.assertEqual(result['state'], 'BLOCKED')
    self.assertEqual(self.devices.uploads, [])


if __name__ == '__main__':
  unittest.main()
