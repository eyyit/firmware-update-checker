"""Security regressions; no Docker, keys, network or device access."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import orchestrate
import release_devices


class SecurityRegressionTests(unittest.TestCase):
  def test_signer_captures_host_code_and_isolates_imports(self):
    tool = Path(release_devices.__file__).resolve()
    metadata = type('Metadata', (), {
      'st_mode': 0o100600, 'st_uid': os.geteuid(),
    })()
    with (
      patch.object(Path, 'stat', return_value=metadata),
      patch.object(Path, 'read_text', return_value='print("trusted")'),
    ):
      command = release_devices._signing_command(
        {'firmware_tool': str(tool)}, tool.parent / 'unused-release'
      )
    self.assertEqual(command, [
      '/usr/bin/python3', '-I', '-c', 'print("trusted")',
    ])

  def test_signer_rejects_worker_tree(self):
    tool = Path(release_devices.__file__).resolve()
    with self.assertRaises(release_devices.DeviceError):
      release_devices._signing_command(
        {'firmware_tool': str(tool)}, tool.parent
      )

  def test_signer_rejects_writable_tool(self):
    tool = Path(release_devices.__file__).resolve()
    metadata = type('Metadata', (), {
      'st_mode': 0o100666, 'st_uid': os.geteuid(),
    })()
    with patch.object(Path, 'stat', return_value=metadata):
      with self.assertRaises(release_devices.DeviceError):
        release_devices._signing_command(
          {'firmware_tool': str(tool)}, tool.parent / 'unused-release'
        )

  def test_releases_beyond_first_page_are_considered(self):
    config = {'dependencies': {'sdk': {
      'version': 'v5.5.1', 'image': 'sdk', 'repository': 'example/sdk',
    }}}
    first = [{'tag_name': 'v6.0.0'}] * 100
    with patch.object(orchestrate, 'fetch', side_effect=[
      first, [{'tag_name': 'v5.5.2'}], [],
    ]) as fetch:
      result = orchestrate.discover(config)['sdk']
    self.assertEqual(result['status'], 'checked')
    self.assertEqual(result['candidate'], 'v5.5.2')
    self.assertIn('page=2', fetch.call_args_list[1].args[0])

  def test_incomplete_or_malformed_pagination_fails(self):
    for value in ({}, [None], [{}] * 100):
      with self.subTest(value_type=type(value).__name__):
        with patch.object(orchestrate, 'fetch', return_value=value):
          with self.assertRaises(ValueError):
            orchestrate.fetch_pages('https://example.invalid', 'releases')

  def test_page_two_failure_stays_unknown(self):
    config = {'dependencies': {'sdk': {
      'version': 'v5.5.1', 'image': 'sdk', 'repository': 'example/sdk',
    }}}
    with patch.object(orchestrate, 'fetch', side_effect=[
      [{'tag_name': 'v6.0.0'}] * 100, OSError('unavailable'),
    ]):
      result = orchestrate.discover(config)['sdk']
    self.assertEqual(result['status'], 'unknown')
    self.assertNotIn('candidate', result)

  def test_snapshot_race_rejected_before_creating_workspace(self):
    with patch.object(orchestrate, 'git', return_value='b' * 40):
      with patch.object(Path, 'mkdir') as mkdir:
        with self.assertRaises(ValueError):
          orchestrate.snapshot(
            '/source', Path('/unused'), expected_revision='a' * 40
          )
    mkdir.assert_not_called()
