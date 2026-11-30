import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import orchestrate as m


class PolicyTests(unittest.TestCase):
  @staticmethod
  def vendor_lock(source):
    tools = source / 'tools'
    tools.mkdir(exist_ok=True)
    hashes = {
      name: hashlib.sha256(
        (source / 'components/json' / name).read_bytes()
      ).hexdigest()
      for name in ('cJSON.c', 'cJSON.h', 'LICENSE')
    }
    (tools / 'build-env.json').write_text(
      json.dumps(
        {
          'external_components': [
            {'name': 'cJSON', 'path': 'components/json', 'sha256': hashes}
          ]
        }
      )
    )

  def setUp(self):
    self.vendor = patch.object(m, 'vendor_index', return_value={})
    self.vendor.start()
    self.addCleanup(self.vendor.stop)

  def test_git_reads_do_not_rewrite_owner_checkout_index(self):
    with patch.object(m, 'run', return_value='clean') as run:
      self.assertEqual(m.git('/source', 'status', '--porcelain'), 'clean')
    self.assertIn('--no-optional-locks', run.call_args.args[0])

  def test_patch_selection_not_latest_minor_or_prerelease(self):
    releases = [
      {'tag_name': v}
      for v in ['v5.5.4', 'v5.5.6', 'v5.6.0', 'v6.0.0', 'v5.5.7-rc1']
    ]
    self.assertEqual(m.select_patch('v5.5.5', releases), 'v5.5.6')
    releases[1]['draft'] = True
    self.assertEqual(m.select_patch('v5.5.5', releases), 'v5.5.5')

  def test_ranges_do_not_call_unknown_clean(self):
    self.assertTrue(m.affected('2026.10.0', '>=2026.9.0, <2026.10.1'))
    self.assertFalse(m.affected('2026.10.2', '>=2026.9.0, <2026.10.1'))
    self.assertIsNone(m.affected('5.5.5', 'all releases before the fix'))
    with self.assertRaises(ValueError):
      m.version('v5.5.6-rc1')

  def test_api_failure_stays_unknown(self):
    config = {
      'dependencies': {
        'idf': {
          'version': 'v5.5.5',
          'image': 'x@sha256:abc',
          'repository': 'espressif/esp-idf',
        }
      }
    }
    with patch.object(m, 'fetch', side_effect=OSError('offline')):
      self.assertEqual(m.discover(config)['idf']['status'], 'unknown')

  def test_docker_has_no_socket_or_deployment_access(self):
    with tempfile.TemporaryDirectory() as directory:
      with patch.object(m, 'run') as run, patch.object(m.subprocess, 'run'):
        m.docker(
          'sha256:test',
          Path(directory),
          ['python3', '-V'],
          Path(directory) / 'log',
        )
      args = run.call_args.args[0]
      self.assertNotIn('--privileged', args)
      self.assertNotIn('host', args)
      self.assertFalse(
        any('docker.sock' in a or 'signing.key' in a for a in args)
      )
      self.assertIn('none', args)

  def test_idf6_profile_does_not_extract_removed_sdk_json(self):
    with tempfile.TemporaryDirectory() as directory:
      stage = Path(directory)

      def snapshot(source, work):
        (work / 'tools').mkdir(parents=True)
        (work / 'tools/build-env.json').write_text('{}')
        vendor = work / 'components/json'
        vendor.mkdir(parents=True)
        for name in ('cJSON.c', 'cJSON.h', 'LICENSE'):
          (vendor / name).write_text('accepted vendored input')
        self.vendor_lock(work)
        for build in ('build_a', 'build_b'):
          for name in (
            'airscape_dfm.bin',
            'bootloader/bootloader.bin',
            'partition_table/partition-table.bin',
          ):
            path = work / build / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'matching simulated build output')
        return 'a' * 40

      with (
        patch.object(m, 'snapshot', side_effect=snapshot),
        patch.object(m, 'docker'),
        patch.object(m.os, 'chown'),
        patch.object(
          m, 'run', return_value='unexpected SDK input'
        ) as extraction,
      ):
        result = m.build_profile(
          {'id': 'dfm', 'source': 'source', 'framework': 'esp-idf'},
          {'candidate': 'v6.0.3', 'resolved_image': 'idf@sha256:test'},
          {'test_image': 'tests'},
          stage,
        )
      extraction.assert_not_called()
      self.assertFalse(result['deployable'])
      self.assertEqual(result['candidate_version'], 'v6.0.3')

  def test_dfm_cjson_uses_vendored_files_without_docker(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      source = root / 'source'
      vendor = source / 'components/json'
      sdk = source / 'artifacts/sdk'
      vendor.mkdir(parents=True)
      sdk.mkdir(parents=True)
      expected = {
        'cJSON.c': b'accepted source\n',
        'cJSON.h': b'accepted header\n',
        'LICENSE': b'accepted license\n',
      }
      for filename, content in expected.items():
        (vendor / filename).write_bytes(content)
      self.vendor_lock(source)

      with patch.object(m, 'run') as run:
        m.stage_dfm_cjson(source, sdk, 'idf@sha256:test', run)

      run.assert_not_called()
      self.assertEqual(
        {name: (sdk / name).read_bytes() for name in expected}, expected
      )
      for name, content in expected.items():
        with self.subTest(tampered=name):
          (vendor / name).write_bytes(b'substituted input')
          with patch.object(m, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'hash'):
              m.stage_dfm_cjson(source, sdk, 'idf@sha256:test', run)
          run.assert_not_called()
          self.assertEqual(
            {key: (sdk / key).read_bytes() for key in expected}, expected
          )
          (vendor / name).write_bytes(content)
      lock = source / 'tools/build-env.json'
      record = json.loads(lock.read_text())['external_components'][0]
      for records in ([], [record, record], [{**record, 'sha256': {}}]):
        with self.subTest(records=records):
          lock.write_text(json.dumps({'external_components': records}))
          with patch.object(m, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'hash'):
              m.stage_dfm_cjson(source, sdk, 'idf@sha256:test', run)
          run.assert_not_called()
          self.assertEqual(
            {key: (sdk / key).read_bytes() for key in expected}, expected
          )

  def test_dfm_cjson_legacy_fallback_reads_exact_sdk_paths(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      source = root / 'source'
      sdk = source / 'artifacts/sdk'
      sdk.mkdir(parents=True)
      image = 'idf@sha256:test'
      with patch.object(m, 'run', side_effect=['source', 'header']) as run:
        m.stage_dfm_cjson(source, sdk, image, run)

      paths = [call.args[0][-1] for call in run.call_args_list]
      self.assertEqual(
        paths,
        [
          '/opt/esp/idf/components/json/cJSON/cJSON.c',
          '/opt/esp/idf/components/json/cJSON/cJSON.h',
        ],
      )
      self.assertEqual((sdk / 'cJSON.c').read_text(), 'source\n')
      self.assertEqual((sdk / 'cJSON.h').read_text(), 'header\n')

  def test_dfm_cjson_rejects_partial_vendor_set_without_fallback(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      source = root / 'source'
      vendor = source / 'components/json'
      sdk = source / 'artifacts/sdk'
      vendor.mkdir(parents=True)
      sdk.mkdir(parents=True)
      (vendor / 'cJSON.c').write_text('accepted source')
      (vendor / 'cJSON.h').write_text('accepted header')

      with patch.object(m, 'run') as run:
        with self.assertRaisesRegex(ValueError, 'Incomplete'):
          m.stage_dfm_cjson(source, sdk, 'idf@sha256:test', run)

      run.assert_not_called()
      self.assertEqual(list(sdk.iterdir()), [])

  def test_failed_build_preserves_last_success_and_no_candidate(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      config = {
        'state': str(root),
        'metrics': str(root / 'metrics.prom'),
        'minimum_free_bytes': 0,
        'dependencies': {},
        'profiles': [{'id': 'dfm', 'source': '/test', 'dependency': 'idf'}],
        'test_image': 'sha256:test',
      }
      m.atomic_json(
        root / 'status.json',
        {'build': {'attempt': 1, 'success': 123, 'ok': True}},
      )
      metadata = {
        'idf': {'status': 'checked', 'candidate': 'v5.5.5', 'pinned': 'v5.5.5'}
      }
      with (
        patch.object(m, 'discover', return_value=metadata),
        patch.object(m, 'git', return_value='a' * 40),
        patch.object(
          m, 'build_profile', side_effect=RuntimeError('test failed')
        ),
      ):
        result = m.execute(config, 'build')
      self.assertEqual(result['state'], 'FAILED')
      self.assertFalse(result['deployed'])
      self.assertEqual(
        json.loads((root / 'status.json').read_text())['build']['success'], 123
      )
      self.assertFalse((root / 'dfm-last.json').exists())

  def test_success_is_never_signed_deployed_or_production_ready(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      config = {
        'state': str(root),
        'metrics': str(root / 'metrics.prom'),
        'minimum_free_bytes': 0,
        'dependencies': {},
        'profiles': [{'id': 'dfm', 'source': '/test', 'dependency': 'idf'}],
        'test_image': 'sha256:test',
      }
      with (
        patch.object(
          m, 'discover', return_value={'idf': {'status': 'checked'}}
        ),
        patch.object(m, 'git', return_value='a' * 40),
        patch.object(
          m,
          'build_profile',
          return_value={
            'state': 'HOST_TESTED_AWAITING_RELEASE_REVIEW',
            'deployable': False,
          },
        ),
      ):
        first = m.execute(config, 'build')
        second = m.execute(config, 'build')
      self.assertEqual(first['state'], 'COMPLETE_BUILD_ONLY')
      self.assertFalse(first['signed'])
      self.assertEqual(second['profiles']['dfm']['state'], 'UNCHANGED')

  def test_stage_timeout_always_cleans_container(self):
    import subprocess

    with tempfile.TemporaryDirectory() as directory:
      with (
        patch.object(
          m, 'run', side_effect=subprocess.TimeoutExpired('docker', 1)
        ),
        patch.object(m.subprocess, 'run') as cleanup,
      ):
        with self.assertRaises(subprocess.TimeoutExpired):
          m.docker(
            'sha256:test', Path(directory), ['false'], Path(directory) / 'log'
          )
      self.assertEqual(cleanup.call_args.args[0][:3], ['docker', 'rm', '-f'])

  def test_pruning_keeps_last_candidate_and_ignores_foreign_paths(self):
    import os
    import time

    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      runs = root / 'runs'
      runs.mkdir()
      names = [
        '20000101T000000Z-aaaaaaaa',
        '20000102T000000Z-bbbbbbbb',
      ]
      for name in names:
        path = runs / name
        path.mkdir()
        m.atomic_json(
          path / 'report.json',
          {
            'signed': False,
            'deployed': False,
          },
        )
        old = time.time() - 100 * 86400
        os.utime(path, (old, old))
      m.atomic_json(root / 'dfm-last.json', {'run_id': names[0]})
      foreign = runs / 'not-a-run'
      foreign.mkdir()
      m.prune(root)
      self.assertTrue((runs / names[0]).exists())
      self.assertFalse((runs / names[1]).exists())
      self.assertTrue(foreign.exists())

  def test_snapshot_rejects_dirty_sources_before_copy(self):
    with tempfile.TemporaryDirectory() as directory:
      with patch.object(m, 'git', side_effect=['a' * 40, ' M source.c']):
        with self.assertRaises(ValueError):
          m.snapshot('/source', Path(directory) / 'snapshot')
      self.assertFalse((Path(directory) / 'snapshot').exists())

  def test_vendor_index_reports_review_links_not_security_verdict(self):
    import io

    self.vendor.stop()
    content = (
      b'<a href="https://example/security.pdf">ignore</a>'
      b'<a href="/advisory_downloads/Security-test.pdf">review</a>'
    )
    with patch.object(
      m.urllib.request, 'urlopen', return_value=io.BytesIO(content)
    ):
      result = m.vendor_index()
    self.assertEqual(len(result['bulletins']), 1)
    self.assertEqual(result['applicability'], 'requires_device_specific_review')

  def test_vendor_index_layout_change_cannot_report_clean(self):
    import io

    self.vendor.stop()
    with patch.object(
      m.urllib.request,
      'urlopen',
      return_value=io.BytesIO(b'<html>changed</html>'),
    ):
      with self.assertRaises(ValueError):
        m.vendor_index()

  def test_build_network_cleanup_removes_idle_bridge(self):
    with patch.object(
      m, 'run', side_effect=['firmware-build\n', 'firmware-build']
    ) as run:
      m.remove_build_network()
    self.assertEqual(
      run.call_args.args[0], ['docker', 'network', 'rm', 'firmware-build']
    )

  def test_build_network_cleanup_skips_absent_bridge(self):
    with patch.object(m, 'run', return_value='') as run:
      m.remove_build_network()
    run.assert_called_once()

  def test_build_network_cleanup_reports_attached_container(self):
    with patch.object(
      m, 'run', side_effect=['firmware-build', RuntimeError('active endpoint')]
    ) as run:
      with self.assertRaisesRegex(RuntimeError, 'active endpoint'):
        m.remove_build_network()
    self.assertEqual(
      run.call_args.args[0], ['docker', 'network', 'rm', 'firmware-build']
    )

  def test_build_cleanup_failure_marks_successful_run_failed(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      config = {
        'state': str(root),
        'metrics': str(root / 'metrics.prom'),
        'minimum_free_bytes': 0,
        'dependencies': {},
        'profiles': [],
        'test_image': 'sha256:test',
        'isolate_online_builds': True,
      }
      with (
        patch.object(m, 'discover', return_value={}),
        patch.object(m, 'git', return_value='a' * 40),
        patch.object(
          m, 'remove_build_network', side_effect=RuntimeError('active worker')
        ) as cleanup,
      ):
        result = m.execute(config, 'build')
      cleanup.assert_called_once()
      self.assertEqual(result['state'], 'FAILED')
      self.assertIn('cleanup failed', result['error'].lower())
      status = json.loads((root / 'status.json').read_text())['build']
      self.assertFalse(status['ok'])
      self.assertEqual(status['success'], 0)
      self.assertFalse(status['running'])

  def test_build_cleanup_failure_preserves_original_failure(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      config = {
        'state': str(root),
        'metrics': str(root / 'metrics.prom'),
        'minimum_free_bytes': 0,
        'dependencies': {},
        'profiles': [],
        'test_image': 'sha256:test',
        'isolate_online_builds': True,
      }
      with (
        patch.object(
          m, 'discover', side_effect=RuntimeError('build stage failed')
        ),
        patch.object(m, 'git', return_value='a' * 40),
        patch.object(
          m, 'remove_build_network', side_effect=RuntimeError('active worker')
        ),
      ):
        result = m.execute(config, 'build')
      self.assertEqual(result['state'], 'FAILED')
      self.assertIn('build stage failed', result['error'])
      self.assertIn('cleanup failed', result['error'].lower())

  def test_check_mode_does_not_remove_build_network(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      config = {
        'state': str(root),
        'metrics': str(root / 'metrics.prom'),
        'minimum_free_bytes': 0,
        'dependencies': {},
        'profiles': [],
        'test_image': 'sha256:test',
        'isolate_online_builds': True,
      }
      with (
        patch.object(m, 'discover', return_value={}),
        patch.object(m, 'git', return_value='a' * 40),
        patch.object(m, 'remove_build_network') as cleanup,
      ):
        result = m.execute(config, 'check')
      cleanup.assert_not_called()
      self.assertEqual(result['state'], 'CHECKED_PARTIAL_COVERAGE')

  def test_online_workers_use_only_restricted_network(self):
    with tempfile.TemporaryDirectory() as directory:
      with patch.object(m, 'run') as run, patch.object(m.subprocess, 'run'):
        m.docker(
          'sha256:test',
          Path(directory),
          ['python3', '-V'],
          Path(directory) / 'log',
          online=True,
        )
      args = run.call_args.args[0]
      self.assertEqual(args[args.index('--network') + 1], 'firmware-build')
      self.assertEqual(args[args.index('--dns') + 1], '1.1.1.1')

  def test_test_image_refresh_failure_sets_failed_job(self):
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      config = {
        'state': str(root),
        'metrics': str(root / 'metrics.prom'),
        'minimum_free_bytes': 0,
        'dependencies': {},
        'profiles': [],
        'test_image': 'sha256:test',
        'test_image_tag': 'test:local',
        'refresh_test_image': True,
      }
      with patch.object(m, 'discover', return_value={}):
        with patch.object(m, 'git', return_value='a' * 40):
          with patch.object(
            m, 'run', side_effect=RuntimeError('refresh failed')
          ):
            result = m.execute(config, 'build')
      self.assertEqual(result['state'], 'FAILED')
      status = json.loads((root / 'status.json').read_text())
      self.assertFalse(status['build']['ok'])
      self.assertFalse(status['build']['running'])


class PublicSourceTests(unittest.TestCase):
  def test_vendor_403_retries_then_parses_real_index(self):
    import io
    import urllib.error

    refusal = urllib.error.HTTPError(
      'https://example.invalid', 403, 'Forbidden', {}, None
    )
    page = io.BytesIO(b'<a href="/advisory_downloads/test.pdf">test</a>')
    with patch.object(m.urllib.request, 'urlopen', side_effect=[refusal, page]):
      with patch.object(m.time, 'sleep') as sleep:
        result = m.vendor_index()
    self.assertEqual(len(result['bulletins']), 1)
    sleep.assert_called_once_with(1)

  def test_permanent_403_stays_failure_and_names_source(self):
    import urllib.error

    refusal = urllib.error.HTTPError(
      'https://example.invalid', 403, 'Forbidden', {}, None
    )
    with patch.object(m.urllib.request, 'urlopen', side_effect=refusal) as url:
      with patch.object(m.time, 'sleep'):
        with self.assertRaisesRegex(OSError, 'example.invalid.*HTTP 403'):
          m.public_source('https://example.invalid/feed', 100, 'text/html')
    self.assertEqual(url.call_count, 3)

  def test_nonretryable_errors_fail_immediately(self):
    import urllib.error

    error = urllib.error.HTTPError(
      'https://example.invalid', 404, 'Not found', {}, None
    )
    with patch.object(m.urllib.request, 'urlopen', side_effect=error) as url:
      with self.assertRaisesRegex(OSError, 'HTTP 404'):
        m.public_source('https://example.invalid/feed', 100, 'text/html')
    self.assertEqual(url.call_count, 1)

  def test_size_limit_and_explicit_request_headers(self):
    import io

    with patch.object(
      m.urllib.request, 'urlopen', return_value=io.BytesIO(b'12345')
    ) as url:
      with self.assertRaisesRegex(ValueError, 'size limit'):
        m.public_source('https://example.invalid/feed', 4, 'text/html')
    request = url.call_args.args[0]
    self.assertEqual(request.get_header('Accept'), 'text/html')
    self.assertIn('firmware-update-checker', request.get_header('User-agent'))

  def test_esphome_subdirectory_profile_compiles_in_place_without_clobbering_office(self):
    import hashlib
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      stage = root / 'stage'
      stage.mkdir()
      digest = 'ghcr.io/esphome/esphome@sha256:' + ('1' * 64)
      cache = root / 'cache' / 'bedroom' / hashlib.sha256(digest.encode()).hexdigest()[:16]
      bin_dir = cache / 'build' / 'sensor_bedroom' / '.pioenvs' / 'sensor_bedroom'
      bin_dir.mkdir(parents=True)
      (bin_dir / 'firmware.bin').write_bytes(b'fw-bedroom')

      def fake_snapshot(_source, work, expected_revision=None):
        (work / 'packages').mkdir(parents=True)
        (work / 'profiles').mkdir(parents=True)
        (work / 'packages' / 'environment-common.yaml').write_text('sensor:\n  - platform: wifi_signal\n')
        (work / 'sensor-office.yaml').write_text('packages:\n  env: !include packages/environment-common.yaml\n')
        (work / 'profiles' / 'bedroom.yaml').write_text('packages:\n  env: !include ../packages/environment-common.yaml\n')
        return 'a' * 40

      docker_calls = []
      def fake_docker(image, work, command, log, **kwargs):
        docker_calls.append((command, kwargs, (work / 'sensor-office.yaml').read_text(), (work / 'profiles' / 'secrets.yaml').exists()))

      config = {'state': str(root), 'test_image': 'local/firmware-tests:maintained'}
      profile = {'id': 'bedroom', 'framework': 'esphome', 'dependency': 'esphome', 'source': '/src', 'configuration': 'profiles/bedroom.yaml'}
      dependency = {'candidate': '2026.10.2', 'resolved_image': digest}
      with (
        patch.object(m, 'snapshot', side_effect=fake_snapshot),
        patch.object(m, 'docker', side_effect=fake_docker),
        patch.object(m.os, 'chown'),
      ):
        record = m.build_profile(profile, dependency, config, stage)
      self.assertEqual(record['state'], 'HOST_TESTED_AWAITING_RELEASE_REVIEW')
      compile_call = docker_calls[-1]
      self.assertEqual(compile_call[0], ['esphome', 'compile', 'profiles/bedroom.yaml'])
      self.assertEqual(compile_call[1]['cache_mount'], '/config/profiles/.esphome')
      self.assertIn('!include packages/environment-common.yaml', compile_call[2])
      self.assertTrue(compile_call[3])


if __name__ == '__main__':
  unittest.main()
