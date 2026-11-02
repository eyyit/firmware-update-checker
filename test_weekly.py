"""Verify the actual weekly wrapper stops before deployment on earlier failure."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class WeeklySequenceTests(unittest.TestCase):
  def exercise(self, failure):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp)
      shutil.copy2(Path(__file__).with_name('run-weekly.sh'), root)
      scheduled = root / 'run-scheduled.sh'
      scheduled.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$1" >> "$TRACE"\n'
        '[ "$1" != "$FAIL_STAGE" ] || exit 7\n'
      )
      scheduled.chmod(0o755)
      python = root / 'python3'
      python.write_text(
        '#!/bin/sh\n'
        'printf "rollout\\n" >> "$TRACE"\n'
        '[ "$FAIL_STAGE" != rollout ] || exit 8\n'
      )
      python.chmod(0o755)
      trace = root / 'trace'
      result = subprocess.run(
        ['sh', str(root / 'run-weekly.sh')],
        check=False,
        env={
          **os.environ,
          'PATH': str(root) + ':/usr/bin:/bin',
          'FAIL_STAGE': failure,
          'TRACE': str(trace),
        },
      )
      return result.returncode, trace.read_text().splitlines()

  def test_success_order(self):
    self.assertEqual(self.exercise(''), (0, ['check', 'build', 'rollout']))

  def test_check_failure_prevents_build_and_deploy(self):
    self.assertEqual(self.exercise('check'), (7, ['check']))

  def test_build_failure_still_runs_guarded_group_selection(self):
    self.assertEqual(self.exercise('build'), (7, ['check', 'build', 'rollout']))

  def test_deployment_failure_propagates_to_cron_monitor(self):
    self.assertEqual(
      self.exercise('rollout'), (8, ['check', 'build', 'rollout'])
    )


if __name__ == '__main__':
  unittest.main()
