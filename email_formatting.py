"""Accessible HTML and plain-text firmware notification templates."""

from html import escape
import json
import re


DEVICE_NAMES = {
  'dfm': 'AirScape DFM ventilation monitor',
  'idf': 'AirScape DFM ventilation monitor (ESP-IDF platform software)',
  'esphome': 'climate sensors (ESPHome firmware)',
  'climate-sensor': 'climate sensor',
  'check': 'Firmware update check for AirScape DFM and climate sensors',
  'build': 'Firmware test builds for AirScape DFM and climate sensors',
  'office': 'Office climate sensor',
  'bedroom': 'Bedroom climate sensor',
  'livingroom': 'Livingroom climate sensor',
  'outside': 'Outside climate sensor',
  'kid': 'Kid climate sensor',
  'environment': 'environment climate sensors',
}


def display_title(title: str) -> str:
  """Expand legacy device IDs so already queued events remain clear."""
  match = re.match(r'^([A-Za-z0-9_-]+):\s*(.*)$', title)
  if not match:
    return title
  name = DEVICE_NAMES.get(match[1].lower())
  if not name:
    return title
  return f'{name}: {match[2]}'


def presentation(title: str, detail: str = '') -> tuple[str, str, str]:
  lower = title.lower()
  if 'rollback failed' in lower or 'recovery_required' in lower:
    return (
      'Investigate now',
      '#a42b32',
      'Check whether the named device is reachable and arrange physical '
      'recovery if it is not. Keep updates halted for this device group.',
    )
  if 'rollback recovered' in lower or 'rollback recovered' in detail.lower():
    return (
      'Device recovered',
      '#18704a',
      'The device is running its known-good firmware. Paste this alert into '
      'our chat and ask me to review the quarantined candidate and failed '
      'acceptance result before a retry.',
    )
  if 'monitoring recovered' in lower:
    return 'Recovered', '#18704a', 'No action needed unless the issue returns.'
  if 'fresh readings verified' in lower and 'updated' in lower:
    return (
      'Updated and verified',
      '#18704a',
      'No action needed. The update passed its observation period.',
    )
  if 'blocked' in lower and 'device unchanged' in lower:
    return (
      'Update blocked',
      '#936010',
      'Paste this alert into our chat and ask me to review the named release '
      'gate before another attempt. The device firmware was not changed.',
    )
  if 'candidate' in lower:
    return (
      'Test candidate',
      '#215ab5',
      'Paste this alert into our chat and ask me to review the dependencies '
      'and test report. Complete hardware acceptance and an approved '
      'production build before deployment. Do not flash the test artifact.',
    )
  if 'support expired' in detail.lower() or 'supported-version review' in lower:
    return (
      'Supported-version review',
      '#936010',
      'Paste this alert into our chat and ask me to review a supported '
      'framework version for the named device before planning a change.',
    )
  if 'unreviewed public advisories are listed' in detail.lower() or (
    'advisory' in lower and 'security' in lower
  ):
    return (
      'Applicability review',
      '#936010',
      'Paste this alert into our chat and ask me to review whether the listed '
      'advisories apply to the named device. Affected status is unknown; this '
      'notice does not claim a vulnerability.',
    )
  if 'newer series available' in lower or detail.lower().startswith(
    'optional compatibility review:'
  ):
    return (
      'Optional compatibility review',
      '#215ab5',
      'No immediate action required. To consider an upgrade, paste this '
      'alert into our chat and ask for a compatibility review.',
    )
  if 'advisory index changed' in lower:
    return (
      'Index review',
      '#936010',
      'Paste this alert into our chat and ask me to review the linked '
      'Espressif bulletins for the named device group.',
    )
  if 'failed' in lower and ('check' in lower or 'build' in lower):
    return (
      'Updater job failed',
      '#a42b32',
      'Paste this alert into our chat and ask me to investigate the named job '
      'using its report and runner log. This does not by itself mean a device '
      'is broken.',
    )
  if 'overdue' in lower or 'stalled' in lower:
    return (
      'Check updater job',
      '#936010',
      'Paste this alert into our chat and ask me to check the updater process, '
      'schedule and runner log. A slow or missing run does not establish a '
      'device failure.',
    )
  return (
    'Review needed',
    '#936010',
    'Paste this alert into our chat and ask me to review the proposed '
    'firmware change or reported condition for the named device.',
  )


def json_span(detail: str) -> tuple[int, int, str] | None:
  """Return the first complete JSON object/array embedded in a detail."""
  start = next(
    (index for index, char in enumerate(detail) if char in '[{'), None
  )
  if start is None:
    return None
  try:
    parsed, length = json.JSONDecoder().raw_decode(detail[start:])
  except json.JSONDecodeError:
    return None
  if not isinstance(parsed, (dict, list)):
    return None
  return start, start + length, json.dumps(parsed, indent=2, ensure_ascii=False)


TOKEN = re.compile(
  r'("(?:\\.|[^"\\])*")|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|'
  r'\b(true|false|null)\b'
)


def highlight_json(value: str) -> str:
  """Escape JSON and apply accessible inline syntax colors."""
  colors = {
    'key': '#174ea6',
    'string': '#137333',
    'number': '#8a3d00',
    'literal': '#7b1fa2',
  }
  parts = []
  cursor = 0
  for match in TOKEN.finditer(value):
    parts.append(escape(value[cursor : match.start()]))
    if match[1]:
      kind = 'key' if re.match(r'\s*:', value[match.end() :]) else 'string'
      token = match[1]
    elif match[2]:
      kind, token = 'number', match[2]
    else:
      kind, token = 'literal', match[3]
    parts.append(f'<span style="color:{colors[kind]}">{escape(token)}</span>')
    cursor = match.end()
  parts.append(escape(value[cursor:]))
  return ''.join(parts)


def render_detail(detail: str) -> tuple[str, str]:
  embedded = json_span(detail)
  if embedded is None:
    safe = escape(detail).replace('\n', '<br>')
    return f'<p style="margin:12px 0 0">{safe}</p>', detail
  start, end, pretty = embedded
  before, after = detail[:start].strip(), detail[end:].strip()
  if after == '.' or after.startswith('. '):
    after = after[1:].lstrip()
  html = []
  plain = []
  if before:
    html.append(f'<p style="margin:12px 0 0">{escape(before)}</p>')
    plain.append(before)
  html.append(
    '<pre style="margin:12px 0 0;padding:14px;overflow-wrap:anywhere;'
    'white-space:pre-wrap;background:#f2f5f8;color:#172333;border-radius:4px;'
    'font:13px/1.5 Consolas,Monaco,monospace"><code>'
    + highlight_json(pretty)
    + '</code></pre>'
  )
  plain.append(pretty)
  if after:
    html.append(f'<p style="margin:12px 0 0">{escape(after)}</p>')
    plain.append(after)
  return ''.join(html), '\n\n'.join(plain)


def render_email(
  events: list[dict],
  preview_label: str | None = None,
) -> tuple[str, str, str]:
  if not events:
    raise ValueError('An email needs at least one event')
  titles = [display_title(item['title']) for item in events]
  subject_text = (
    titles[0]
    if len(titles) == 1
    else f'{len(titles)} notices: {titles[0]} and related devices'
  )
  subject = '[Firmware] ' + subject_text
  heading = titles[0] if len(events) == 1 else 'Firmware status summary'
  preview = ''
  plain_preview = ''
  if preview_label:
    subject = f'[{preview_label}] ' + subject
    plain_preview = (
      'PREVIEW ONLY: sample data. This does not report a real incident '
      'or a newly available firmware build.\n\n'
    )
    preview = (
      '<div style="background:#fff2cb;color:#654500;padding:16px 24px;'
      'font-size:14px;line-height:1.5;border-bottom:1px solid #e7d49c">'
      '<strong>PREVIEW ONLY</strong><br>Sample data. No real incident or '
      'new firmware build is being reported.</div>'
    )
  cards = []
  plain = []
  for item, title in zip(events, titles):
    detail = item['detail']
    label, color, action = presentation(title, detail)
    detail_html, detail_plain = render_detail(detail)
    cards.append(
      '<tr><td style="padding:0 24px 24px">'
      '<table role="presentation" width="100%" cellpadding="0" '
      'cellspacing="0" style="border:1px solid #dce2e9;'
      f'border-top:4px solid {color};border-radius:6px">'
      '<tr><td style="padding:20px">'
      f'<p style="margin:0 0 10px;color:{color};font-size:12px;'
      f'font-weight:700;text-transform:uppercase">{escape(label)}</p>'
      '<h2 style="margin:0;font-size:20px;line-height:1.3;'
      f'color:#172333">{escape(title)}</h2>'
      '<div style="margin-top:18px;padding:14px;background:#f2f5f8;'
      'border-radius:4px;font-size:14px;line-height:1.5;color:#172333">'
      '<strong>Your next step</strong><br>' + escape(action) + '</div>'
      '<p style="margin:16px 0 0;font-size:12px;font-weight:700;'
      'letter-spacing:.5px;color:#526279">WHY YOU RECEIVED THIS</p>'
      + detail_html
      + '</td></tr></table></td></tr>'
    )
    plain.append(
      title
      + '\n'
      + label
      + '\n\nYOUR NEXT STEP\n'
      + action
      + '\n\nWHY YOU RECEIVED THIS\n'
      + detail_plain
    )
  footer = (
    'Automatic deployment is limited to explicitly enabled production pilots '
    'that pass release gates. Test artifacts cannot be flashed. '
    'Security advisory coverage is partial.'
  )
  html = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1">'
    f'<title>{escape(heading)}</title></head>'
    '<body style="margin:0;padding:24px 8px;background:#edf1f5;'
    'font-family:Arial,Helvetica,sans-serif">'
    '<table role="presentation" width="100%" cellpadding="0" '
    'cellspacing="0"><tr><td align="center">'
    '<table role="presentation" width="100%" cellpadding="0" '
    'cellspacing="0" style="max-width:660px;background:#ffffff;'
    'border:1px solid #dce2e9;border-radius:8px">'
    f'<tr><td>{preview}</td></tr>'
    '<tr><td style="padding:28px 24px 24px">'
    '<p style="margin:0 0 10px;font-size:12px;letter-spacing:1px;'
    'font-weight:700;color:#526279">FIRMWARE UPDATE CHECKER</p>'
    '<h1 style="margin:0;font-size:26px;line-height:1.25;'
    f'color:#172333">{escape(heading)}</h1>'
    '<p style="margin:12px 0 0;font-size:14px;line-height:1.5;'
    'color:#526279">A clear status, the reason, and what to do next.</p>'
    '</td></tr>'
    + ''.join(cards)
    + '<tr><td style="padding:0 24px 24px;font-size:12px;'
    f'line-height:1.6;color:#617084">{escape(footer)}</td></tr>'
    '</table></td></tr></table></body></html>'
  )
  return (
    subject,
    plain_preview + '\n\n---\n\n'.join(plain) + '\n\n' + footer,
    html,
  )
