"""Focused tests for production device adapter safety and telemetry parsing."""

from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import release_devices as devices


class PrometheusTests(unittest.TestCase):
  def setUp(self):
    cleanup = patch.object(devices.subprocess, 'run')
    cleanup.start()
    self.addCleanup(cleanup.stop)

  @staticmethod
  def office_metrics(
    sample_age: float = 1.5,
    fresh: int = 1,
    node: str = 'sensor_office',
    friendly_name: str = 'Office Sensor',
  ) -> str:
    rows = [
      ('uptime', 32, 'Uptime'),
      ('sensor_sample_age', sample_age, 'Sensor Sample Age'),
      ('sensor_sample_fresh', fresh, 'Sensor Sample Fresh'),
      ('temperature_celsius', 20.2, 'Temperature Celsius'),
      ('humidity', 40.0, 'Humidity'),
      ('pressure', 1020.0, 'Pressure'),
    ]
    return (
      '\n'.join(
        f'esphome_sensor_value{{node="{node}",id="{ident}",'
        f'friendly_name="{friendly_name}",name="{label}"}} {value}'
        for ident, value, label in rows
      )
      + '\n'
      + '\n'.join(
        'esphome_sensor_failed{'
        f'id="{ident}",node="{node}",friendly_name="{friendly_name}",'
        f'name="{label}"}} 0'
        for ident, label in (
          ('temperature_celsius', 'Temperature Celsius'),
          ('humidity', 'Humidity'),
          ('pressure', 'Pressure'),
        )
      )
    )

  @staticmethod
  def prom_result(value: int) -> str:
    return (
      '{"status":"success","data":{"result":[{"metric":{},'
      '"value":[0,"' + str(value) + '"]}]}}'
    )

  @staticmethod
  def office_agent(**extra: object) -> devices.Devices:
    setting = {
      'node': 'sensor_office',
      'friendly_name': 'Office Sensor',
      'metrics_url': 'http://metrics',
      'prometheus_up_url': 'http://prom',
      'device_host': 'sensor-office',
      'max_sample_age_seconds': 10,
    }
    setting.update(extra)
    return devices.Devices({'rollout': {'devices': {'office': setting}}})

  @staticmethod
  def climate_agent(name: str, **extra: object) -> devices.Devices:
    node, friendly_name = devices.CLIMATE_NODES[name]
    setting = {
      'node': node,
      'friendly_name': friendly_name,
      'metrics_url': 'http://metrics',
      'prometheus_up_url': 'http://prom',
      'device_host': f'{node}.example.invalid',
      'max_sample_age_seconds': 10,
    }
    setting.update(extra)
    return devices.Devices({'rollout': {'devices': {name: setting}}})

  def test_requires_one_sample_with_exact_identity_labels(self):
    text = (
      'sample{node="office",id="uptime"} 12.5\n'
      'sample{node="other",id="uptime"} 98\n'
    )
    self.assertEqual(
      devices.parse_prometheus(text, 'sample', {'node': 'office'}), 12.5
    )

  def test_rejects_missing_duplicate_and_nonfinite_samples(self):
    for text in ('', 'sample 1\nsample 2\n', 'sample NaN\n'):
      with self.subTest(text=text), self.assertRaises(devices.DeviceError):
        devices.parse_prometheus(text, 'sample', {})

  def test_reads_office_exporter_ids_and_release_marker(self):
    agent = self.office_agent(release_marker_url='http://marker')
    metrics = self.office_metrics()
    prom = self.prom_result(1)
    with (
      patch.object(
        devices, '_read_url', side_effect=[metrics, prom, 'release-9']
      ),
      patch.object(
        agent,
        '_network_identity',
        return_value={
          'mac': '00:11:22:33:44:55',
          'confidence': 'arp-pinned',
        },
      ),
    ):
      current = agent.inspect('office')
    self.assertTrue(current['healthy'])
    self.assertEqual(current['build_identity'], 'release-9')
    self.assertEqual(current['values']['temperature_celsius'], 20.2)

  def test_bedroom_climate_metrics_use_bedroom_node_and_identity(self):
    agent = self.climate_agent('bedroom', release_marker_url='http://marker')
    metrics = self.office_metrics(
      node='sensor_bedroom', friendly_name='Bedroom Sensor'
    )
    with (
      patch.object(
        devices,
        '_read_url',
        side_effect=[metrics, self.prom_result(1), 'bedroom-release'],
      ),
      patch.object(
        agent,
        '_network_identity',
        return_value={
          'mac': '60:01:94:06:82:31',
          'confidence': 'arp-pinned',
        },
      ),
    ):
      current = agent.inspect('bedroom')
    self.assertTrue(current['healthy'])
    self.assertEqual(current['identity']['mac'], '60:01:94:06:82:31')
    self.assertEqual(current['build_identity'], 'bedroom-release')

  def test_climate_configuration_path_accepts_profile_and_rejects_escape(self):
    with tempfile.TemporaryDirectory() as temp:
      source = Path(temp)
      profile = source / 'profiles/bedroom.yaml'
      profile.parent.mkdir()
      profile.write_text('esphome: {}')
      self.assertEqual(
        devices.Devices._configuration_path(source, 'profiles/bedroom.yaml'),
        profile.resolve(),
      )
      for invalid in (
        '../secrets.yaml',
        '/etc/passwd',
        'profiles/missing.yaml',
      ):
        with (
          self.subTest(invalid=invalid),
          self.assertRaises(devices.DeviceError),
        ):
          devices.Devices._configuration_path(source, invalid)
      secret = source.parent / 'outside.yaml'
      secret.write_text('sensitive: placeholder')
      escaped = profile.parent / 'escape.yaml'
      escaped.symlink_to(secret)
      with self.assertRaises(devices.DeviceError):
        devices.Devices._configuration_path(source, 'profiles/escape.yaml')

  def test_climate_release_markers_distinguish_profiles_but_preserve_office(
    self,
  ):
    commit = 'a' * 40
    image = 'ghcr.io/esphome/esphome@sha256:' + 'b' * 64
    office_expected = hashlib.sha256(
      f'{commit}:2026.10.1:{image}'.encode()
    ).hexdigest()
    self.assertEqual(
      devices.Devices._release_marker(
        'office', commit, '2026.10.1', image, 'sensor-office.yaml'
      ),
      office_expected,
    )
    bedroom = devices.Devices._release_marker(
      'bedroom', commit, '2026.10.1', image, 'profiles/bedroom.yaml'
    )
    livingroom = devices.Devices._release_marker(
      'livingroom', commit, '2026.10.1', image, 'profiles/livingroom.yaml'
    )
    self.assertNotEqual(bedroom, livingroom)

  def test_reads_dfm_freshness_and_build_identity_from_metrics(self):
    text = """
hvac_filter_uptime_seconds 60
hvac_filter_sample_age_seconds 1.2
hvac_filter_sensor_valid 1
hvac_filter_pressure_pa 55.2
hvac_filter_temperature_celsius 21.0
hvac_filter_build_info{version="0.4.3-dev",board="xiao-esp32c6"} 1
"""
    agent = devices.Devices(
      {
        'rollout': {
          'devices': {
            'dfm': {
              'expected_mac': '00:11:22:33:44:55',
              'status_url': 'http://dfm/api/v1/status',
            }
          }
        }
      }
    )
    status = (
      '{"firmware":"0.4.3-dev","uptime_seconds":60,'
      '"sample_age_seconds":1.2,"valid":true,'
      '"error_code":0,"consecutive_errors":0,'
      '"system":{"metrics_ready":true},'
      '"ota":{"pending_verify":false,"running_elf_sha256":"' + 'a' * 64 + '"}}'
    )
    with (
      patch.object(
        agent,
        '_network_identity',
        return_value={
          'mac': '00:11:22:33:44:55',
          'confidence': 'arp-pinned',
        },
      ),
      patch.object(devices, '_read_url', return_value=status),
    ):
      current = agent._inspect_dfm(
        {
          'expected_mac': '00:11:22:33:44:55',
          'status_url': 'http://dfm/api/v1/status',
        },
        text,
        {},
        True,
      )
    self.assertTrue(current['healthy'])
    self.assertEqual(current['build_identity'], 'a' * 64)

  def test_upload_refuses_test_only_artifacts(self):
    agent = devices.Devices({'rollout': {'devices': {'office': {}}}})
    with self.assertRaises(devices.DeviceError):
      agent.upload('office', {'deployable': False, 'artifact': 'fake.bin'})

  def test_cached_rollback_image_needs_no_registry_request(self):
    agent = self.office_agent()
    agent._run = Mock(return_value='sha256:' + 'b' * 64)
    agent.preflight_rollback(
      'office',
      {
        'image': 'ghcr.io/esphome/esphome@sha256:' + 'a' * 64,
      },
    )
    self.assertEqual(agent._run.call_count, 1)
    self.assertEqual(
      agent._run.call_args.args[0][:3], ['docker', 'image', 'inspect']
    )

  def test_pruned_rollback_uploader_is_pulled_and_verified_before_update(self):
    agent = self.office_agent()
    image = 'ghcr.io/esphome/esphome@sha256:' + 'a' * 64
    agent._run = Mock(
      side_effect=[
        devices.DeviceError('Image removed by maintenance'),
        'pulled',
        'sha256:' + 'b' * 64,
      ]
    )
    agent.preflight_rollback('office', {'image': image})
    calls = [c.args[0] for c in agent._run.call_args_list]
    self.assertEqual(calls[1], ['docker', 'pull', image])
    self.assertEqual(calls[0], calls[2])

  def test_unavailable_rollback_uploader_fails_closed(self):
    agent = self.office_agent()
    agent._run = Mock(side_effect=devices.DeviceError('Unavailable'))
    with self.assertRaisesRegex(devices.DeviceError, 'before changing'):
      agent.preflight_rollback(
        'office',
        {
          'image': 'ghcr.io/esphome/esphome@sha256:' + 'a' * 64,
        },
      )
    self.assertTrue(
      all(c.args[0][1] != 'run' for c in agent._run.call_args_list)
    )

  def test_upload_rejects_other_room_manifest_before_any_device_command(self):
    agent = devices.Devices(
      {
        'rollout': {
          'devices': {
            'bedroom': {},
            'livingroom': {},
          }
        }
      }
    )
    agent._run = Mock()
    for identity in ['bedroom', None]:
      with (
        self.subTest(identity=identity),
        self.assertRaises(devices.DeviceError),
      ):
        agent.upload(
          'livingroom',
          {
            'deployable': True,
            'device': identity,
            'artifact': 'unused.bin',
          },
        )
    agent._run.assert_not_called()

  def test_tampered_office_artifact_is_rejected_before_subprocess(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      artifact = root / 'production.bin'
      artifact.write_bytes(b'candidate firmware')
      agent = self.office_agent()
      agent._run = Mock()
      with self.assertRaises(devices.DeviceError):
        agent.upload(
          'office',
          {
            'deployable': True,
            'artifact': str(artifact),
            'sha256': '0' * 64,
          },
        )
      agent._run.assert_not_called()

  def test_office_upload_uses_exact_binary_host_and_restricted_container(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      work = root / 'release'
      work.mkdir()
      yaml = work / 'sensor-office.yaml'
      yaml.write_text('ota password stays in this file')
      artifact = work / '.esphome/build/node/.pioenvs/node/firmware.bin'
      artifact.parent.mkdir(parents=True)
      artifact.write_bytes(b'production image')
      secret_sentinel = 'secret-value-must-not-be-an-argument'
      (work / 'secrets.yaml').write_text(secret_sentinel)
      digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
      agent = self.office_agent(device_host='office.example.invalid')
      runner = Mock(return_value='')
      agent._run = runner

      agent.upload(
        'office',
        {
          'deployable': True,
          'artifact': str(artifact),
          'sha256': digest,
          'image': 'ghcr.io/esphome/esphome@sha256:' + 'a' * 64,
          'work_dir': str(work),
          'yaml_path': str(yaml),
          'compiled_artifact': str(artifact),
          'compiled_relative_path': str(artifact.relative_to(work)),
        },
      )

      args = runner.call_args.args[0]
      self.assertEqual(
        args[args.index('--file') + 1],
        '/config/.esphome/build/node/.pioenvs/node/firmware.bin',
      )
      self.assertEqual(
        args[args.index('--device') + 1], 'office.example.invalid'
      )
      self.assertEqual(args[args.index('--user') + 1], '1000:1000')
      self.assertIn('--cap-drop', args)
      self.assertIn('ALL', args)
      self.assertIn('--read-only', args)
      self.assertIn('--name', args)
      self.assertRegex(
        args[args.index('--name') + 1], r'^firmware-upload-[a-f0-9]{12}$'
      )
      self.assertNotIn('--privileged', args)
      self.assertNotIn('/var/run/docker.sock', args)
      self.assertNotIn(secret_sentinel, args)

  def test_office_upload_cleans_container_when_upload_fails(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      yaml = root / 'sensor-office.yaml'
      yaml.write_text('ota: !secret ota_password')
      artifact = root / 'firmware.bin'
      artifact.write_bytes(b'candidate')
      manifest = {
        'deployable': True,
        'artifact': str(artifact),
        'sha256': hashlib.sha256(artifact.read_bytes()).hexdigest(),
        'image': 'ghcr.io/esphome/esphome@sha256:' + 'c' * 64,
        'work_dir': str(root),
        'yaml_path': str(yaml),
      }
      agent = self.office_agent(device_host='sensor-office')
      agent._run = Mock(side_effect=devices.DeviceError('upload failed'))
      with patch.object(devices.subprocess, 'run') as cleanup:
        with self.assertRaises(devices.DeviceError):
          agent.upload('office', manifest)
      cleanup_args = cleanup.call_args.args[0]
      self.assertEqual(cleanup_args[:3], ['docker', 'rm', '-f'])
      self.assertEqual(
        cleanup_args[3],
        agent._run.call_args.args[0][
          agent._run.call_args.args[0].index('--name') + 1
        ],
      )

  def test_office_recovery_upload_passes_explicit_baseline_file(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      yaml = root / 'sensor-office.yaml'
      yaml.write_text('ota: !secret ota_password')
      artifact = root / 'known-good.bin'
      artifact.write_bytes(b'known-good production image')
      digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
      agent = self.office_agent(
        recovery_yaml=str(yaml),
        baseline_image='ghcr.io/esphome/esphome@sha256:' + 'b' * 64,
      )
      runner = Mock(return_value='')
      agent._run = runner

      agent.upload(
        'office',
        {
          'deployable': True,
          'artifact': str(artifact),
          'sha256': digest,
        },
      )

      args = runner.call_args.args[0]
      self.assertEqual(args[args.index('--file') + 1], '/artifact.bin')
      self.assertIn(f'{artifact}:/artifact.bin:ro', args)
      self.assertNotIn('compiled_artifact', args)
      self.assertNotIn('/var/run/docker.sock', args)

  def test_dfm_uses_local_signed_package_and_configured_target(self):
    with tempfile.TemporaryDirectory() as temp:
      package = Path(temp) / 'known-good.dfmota'
      package.write_bytes(b'signed-package')
      agent = devices.Devices(
        {
          'rollout': {
            'devices': {
              'dfm': {
                'firmware_tool': '/opt/firmware/tools/firmware.py',
                'signing_public_key': '/private/signing-public.pem',
                'device_url': 'http://hvac.example.invalid',
              }
            }
          }
        }
      )
      runner = Mock(return_value='')
      agent._run = runner

      agent.upload(
        'dfm',
        {
          'deployable': True,
          'artifact': str(package),
          'sha256': hashlib.sha256(package.read_bytes()).hexdigest(),
        },
      )

      args = runner.call_args.args[0]
      self.assertIn('--execute', args)
      self.assertEqual(args[args.index('--package') + 1], str(package))
      self.assertEqual(
        args[args.index('--device') + 1], 'http://hvac.example.invalid'
      )
      self.assertNotIn('ssh', args)
      self.assertNotIn('scp', args)

  def test_dfm_tampered_signed_package_never_reaches_deployer(self):
    with tempfile.TemporaryDirectory() as temp:
      package = Path(temp) / 'known-good.dfmota'
      package.write_bytes(b'signed-package')
      agent = devices.Devices({'rollout': {'devices': {'dfm': {}}}})
      runner = Mock()
      agent._run = runner
      with self.assertRaises(devices.DeviceError):
        agent.upload(
          'dfm',
          {
            'deployable': True,
            'artifact': str(package),
            'sha256': '0' * 64,
          },
        )
      runner.assert_not_called()

  def test_health_rejects_wrong_release_marker_and_stale_or_prometheus_down(
    self,
  ):
    agent = self.office_agent()
    baseline = {
      'healthy': True,
      'build_identity': 'unexpected-marker',
      'identity': {'mac': '5c:cf:7f:92:ea:79'},
    }
    with patch.object(agent, 'inspect', return_value=baseline):
      with self.assertRaises(devices.DeviceError):
        agent.health('office', {'build_id': 'expected-marker'})

    stale = self.office_metrics(sample_age=20, fresh=1)
    down = self.prom_result(0)
    for metrics, prom in (
      (stale, self.prom_result(1)),
      (self.office_metrics(), down),
    ):
      with (
        patch.object(devices, '_read_url', side_effect=[metrics, prom]),
        patch.object(
          agent,
          '_network_identity',
          return_value={
            'mac': '5c:cf:7f:92:ea:79',
            'confidence': 'arp-pinned',
          },
        ),
      ):
        self.assertFalse(agent.inspect('office')['healthy'])

  def test_hardware_mac_mismatch_blocks_identity_inspection(self):
    agent = self.office_agent(expected_mac='5c:cf:7f:92:ea:79')
    with (
      patch.object(devices.socket, 'gethostbyname', return_value='192.0.2.29'),
      patch.object(
        agent,
        '_run',
        return_value=('192.0.2.29 dev br0 lladdr 00:11:22:33:44:55 REACHABLE'),
      ),
      self.assertRaises(devices.DeviceError),
    ):
      agent._network_identity(agent._setting('office'))

  def test_external_prometheus_freshness_gate_rejects_stale_result(self):
    agent = self.office_agent(
      prometheus_fresh_url='http://prom/api/v1/query?query=sample_fresh',
      prometheus_labels={'job': 'office_sensor'},
    )
    up = (
      '{"status":"success","data":{"result":[{"metric":'
      '{"job":"office_sensor"},"value":[0,"1"]}]}}'
    )
    stale = self.prom_result(0)
    with patch.object(devices, '_read_url', side_effect=[up, stale]):
      self.assertFalse(devices._prometheus_up(agent._setting('office')))


if __name__ == '__main__':
  unittest.main()
