from email import policy
from email.parser import BytesParser
import copy
import subprocess
import unittest
from unittest.mock import patch

from email_formatting import render_email
from email_previews import preview_cases, send_previews
import notify as n


class HtmlEmailTests(unittest.TestCase):
  def test_legacy_series_policy_does_not_make_security_review_optional(self):
    _, plain, _ = render_email(
      [
        n.event(
          'idf: update or security review needed',
          '1 potentially relevant public advisories; applicability needs review. '
          'Newer series are not automatically accepted.',
          'legacy-review',
        )
      ]
    )
    self.assertNotIn('Optional compatibility review', plain)

  def test_json_readings_are_pretty_in_both_email_versions(self):
    event = n.event(
      'dfm: firmware updated; fresh readings verified',
      'Readings: {"temperature":21.5,"nested":{"ok":true,'
      '"missing":null,"small":1e-6}}.',
      'stable',
    )
    subject, plain, html = render_email([event])
    self.assertIn('AirScape DFM ventilation monitor', subject)
    self.assertIn('"temperature": 21.5', plain)
    self.assertIn('    "ok": true', plain)
    self.assertIn('"small": 1e-06', plain)
    self.assertIn('<pre', html)
    self.assertIn(
      '<span style="color:#174ea6">&quot;temperature&quot;</span>', html
    )
    self.assertIn('<span style="color:#7b1fa2">true</span>', html)
    self.assertIn('No action needed', plain)
    self.assertLess(plain.index('YOUR NEXT STEP'), plain.index('Readings:'))
    self.assertLess(html.index('Your next step'), html.index('<pre'))

  def test_hostile_json_strings_stay_escaped_and_invalid_json_stays_text(self):
    _, _, html = render_email(
      [n.event('dfm: check', '{"message":"<script>&"}', 'json')]
    )
    self.assertNotIn('<script>', html)
    self.assertIn('&lt;script&gt;&amp;', html)
    _, plain, html = render_email(
      [n.event('dfm: check', 'Readings: {not valid JSON', 'invalid')]
    )
    self.assertIn('Readings: {not valid JSON', plain)
    self.assertNotIn('<pre', html)

  def test_review_presentation_prioritizes_advisories_and_support_expiry(self):
    _, newer_only, _ = render_email(
      [
        n.event(
          'idf: ESP-IDF platform software newer series available',
          'Optional compatibility review: newer series v6.0.3 is available.',
          'newer',
        )
      ]
    )
    self.assertIn('Optional compatibility review', newer_only)
    self.assertIn('AirScape DFM ventilation monitor', newer_only)

    _, with_advisory, _ = render_email(
      [
        n.event(
          'idf: ESP-IDF security applicability review',
          'Optional compatibility review: newer series v6.0.3 is available. '
          '2 unreviewed public advisories are listed; '
          'applicability is unknown.',
          'advisory',
        )
      ]
    )
    self.assertIn('Applicability review', with_advisory)
    self.assertNotIn('no unreviewed advisories were reported', with_advisory)

    _, expired, _ = render_email(
      [
        n.event(
          'idf: ESP-IDF supported-version review',
          'Support expired for configured baseline v5.5.6.',
          'expired',
        )
      ]
    )
    self.assertIn('Supported-version review', expired)

  def test_rollback_recovery_and_unverified_recovery_actions_differ(self):
    _, recovered, _ = render_email(
      [n.event('dfm: update failed; rollback recovered fresh readings', '', 1)]
    )
    _, uncertain, _ = render_email(
      [n.event('dfm: rollback failed; readings unavailable', '', 2)]
    )
    self.assertIn('known-good firmware', recovered)
    self.assertIn('before a retry', recovered)
    self.assertIn('arrange physical recovery', uncertain)
    self.assertNotIn('No action needed', uncertain)

  def test_production_outcomes_do_not_request_update_approval(self):
    _, plain, _ = render_email(
      [
        n.event(
          'office: firmware updated; fresh readings verified',
          'Verified.',
          'success',
        )
      ]
    )
    self.assertIn('No action needed', plain)
    _, plain, _ = render_email(
      [
        n.event(
          'dfm: update failed; rollback recovered fresh readings',
          'Known-good firmware restored.',
          'rollback',
        )
      ]
    )
    self.assertIn('review the quarantined candidate', plain)
    self.assertNotIn('No action needed', plain)

  def test_untrusted_text_is_escaped_and_preview_is_in_both_versions(self):
    events = [n.event('<script>alert(1)</script>', '<img src=x> & details', 1)]
    subject, plain, html = render_email(events, 'PREVIEW 01/14')
    self.assertTrue(subject.startswith('[PREVIEW 01/14]'))
    self.assertIn('PREVIEW ONLY', plain)
    self.assertIn('PREVIEW ONLY', html)
    self.assertNotIn('<script>', html)
    self.assertNotIn('<img src=x>', html)
    self.assertIn('&lt;img src=x&gt;', html)
    self.assertIn('Your next step', html)

  def test_actual_submission_has_html_plain_fallback_and_no_attachment(self):
    settings = {'to': ['operator@example.invalid']}
    result = subprocess.CompletedProcess([], 0, b'', b'')
    with patch.object(n.subprocess, 'run', return_value=result) as run:
      n.send_email(settings, [n.event('Firmware check failed', 'Sample.', 1)])
    message = BytesParser(policy=policy.default).parsebytes(
      run.call_args.kwargs['input']
    )
    self.assertEqual(message.get_content_type(), 'multipart/alternative')
    self.assertIn('Sample.', message.get_body(('plain',)).get_content())
    self.assertIn('Sample.', message.get_body(('html',)).get_content())
    self.assertFalse(list(message.iter_attachments()))
    self.assertNotIn('PREVIEW', message['Subject'])

  def test_catalogue_covers_each_event_and_sending_never_changes_ledger(self):
    cases = preview_cases()
    self.assertEqual(len(cases), 14)
    names = [name for name, _ in cases]
    for mode in ['check', 'build']:
      for status in ['failed', 'overdue', 'stalled', 'recovered']:
        self.assertIn(f'{mode} {status}', names)
    self.assertIn('idf review', names)
    self.assertIn('esphome review', names)
    self.assertIn('vendor advisory review', names)
    self.assertIn('dfm candidate', names)
    self.assertIn('climate-sensor candidate', names)
    self.assertIn('combined summary', names)
    settings = {'to': ['operator@example.invalid']}
    original = copy.deepcopy(settings)
    with (
      patch.object(n, 'send_email', return_value='id') as send,
      patch('email_previews.time.sleep'),
      patch('email_previews.print'),
      patch.object(n, 'notify', side_effect=AssertionError('live state used')),
    ):
      self.assertEqual(send_previews(settings)['count'], 14)
    self.assertEqual(send.call_count, 14)
    self.assertEqual(settings, original)
    for index, call in enumerate(send.call_args_list, 1):
      self.assertEqual(call.kwargs['preview_label'], f'PREVIEW {index:02d}/14')


if __name__ == '__main__':
  unittest.main()
