#!/usr/bin/env python3
"""Production firmware build, authenticated OTA and health adapters.

All production paths and endpoints come from ``rollout.devices``.  The
candidate builder is deliberately separate from the isolated test builder.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import uuid
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

import orchestrate

OFFICE_UPSTREAM_BASELINE = {
  'wifi/__init__.py': '38e007f0a61bee820ed01feab1d1ac0e1244fd179a12d64289fd211881eac0fe',
  'wifi/automation.h': '6f87bb7177dfa5b5e46cbeaeba02754f7d0979ba37718547b357cd8056050d01',
  'wifi/scan_list.h': '031f47d6c8ee255b0fd75dc2785f199e777d1062a2a144260a10bfb69ef0238d',
  'wifi/wifi_component.cpp': '70e2d82299b3fb150a7d56e875a5a5a0658c59de2edc48caa50366f1ff428dd3',
  'wifi/wifi_component.h': '805ea1d1f16b79f704bdf51186e7ea20ebbf2ac2ff5624113d389eed34066e37',
  'wifi/wifi_component_esp8266.cpp': 'ad2dd13f260b48bd0eb8f3093e951e8acc108ca2895eca768207b7eed66c104f',
  'wifi/wifi_component_esp_idf.cpp': '6bc1bbd040e2b0246c2dccd126275189d2875c9fc9712e823ce26c4c4800f051',
  'wifi/wifi_component_libretiny.cpp': 'b249831c83f4fcb36f60323554ced5f80b5f625fa93b4a6d5ccc0b743afd00e4',
  'wifi/wifi_component_pico_w.cpp': 'a6c06a0e20d6fbb7bab752e342ae9b5326776035bfea7ad9ad2597b716872a9d',
  'wifi/wpa2_eap.py': '91d7c77f2ec0f19f24bf1e52ab1b4886c3eaacf60c95d327ce61e92853b4646b',
  'bme280_base/__init__.py': '1b72eb950ca133b005477fe445f7245a8651422d71adbd45077ce66c217117ba',
  'bme280_base/bme280_base.cpp': 'b575f4fedc2366fd5cd68968ca5fc6a08b8714e914bcf7a840ae94c563532cf2',
  'bme280_base/bme280_base.h': '658846a5e3b765a3fc213e1cccf57928d839102f26fc29a5b96ccbfefa91c260',
  'bme280_i2c/__init__.py': 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
  'bme280_i2c/bme280_i2c.cpp': 'eca72856250c25100d03c0594311f4f267c714e10e43c95abf4dae6f78894676',
  'bme280_i2c/bme280_i2c.h': 'e1318898fa1610e743896f76655a3fb94dd32d85625799c91e8f066c92c3391b',
  'bme280_i2c/sensor.py': 'a696564b1e87a97583dc1082a776f86b514750f75dc60ef508da62cbee3d55ad',
}
CLIMATE_DEVICES = ('office', 'bedroom', 'livingroom', 'outside', 'kid')
CLIMATE_NODES = {
  'office': ('sensor_office', 'Office Sensor'),
  'bedroom': ('sensor_bedroom', 'Bedroom Sensor'),
  'livingroom': ('sensor_livingroom', 'Livingroom Sensor'),
  'outside': ('sensor_outside', 'Outside Sensor'),
  'kid': ('sensor_kid', 'Kid Sensor'),
}


class DeviceError(RuntimeError):
  """Safe, user-facing production device error."""

  safe_for_email = True


def parse_prometheus(text: str, metric: str, labels: dict[str, str]) -> float:
  """Return one exact-label Prometheus sample, rejecting ambiguity."""
  samples: list[float] = []
  for line in text.splitlines():
    if not line or line.startswith('#'):
      continue
    match = re.fullmatch(
      r'([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+'
      r'([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)',
      line.strip(),
    )
    if not match or match[1] != metric:
      continue
    found = dict(
      re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)="([^"]*)"', match[2] or '')
    )
    if all(found.get(key) == value for key, value in labels.items()):
      samples.append(float(match[3]))
  if len(samples) != 1:
    raise DeviceError(f'Expected one {metric} sample for configured device')
  value = samples[0]
  if not (value == value and abs(value) != float('inf')):
    raise DeviceError(f'Invalid {metric} sample')
  return value


def metric_labels(text: str, metric: str) -> list[dict[str, str]]:
  """Return label maps for a metric, rejecting malformed label syntax."""
  result = []
  for line in text.splitlines():
    if not line or line.startswith('#'):
      continue
    match = re.fullmatch(
      r'([a-zA-Z_:][a-zA-Z0-9_:]*)\{([^}]*)\}\s+'
      r'([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)',
      line.strip(),
    )
    if match and match[1] == metric:
      result.append(
        dict(re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)="([^"]*)"', match[2]))
      )
  return result


def _read_url(url: str, timeout: float = 4.0) -> str:
  from http.client import HTTPException

  parts = urlsplit(url)
  if parts.scheme not in ('http', 'https') or not parts.hostname:
    raise DeviceError('Invalid configured health endpoint')
  try:
    with urlopen(url, timeout=timeout) as response:
      if response.status != 200 or response.geturl() != url:
        raise DeviceError('Configured health endpoint returned an error')
      return response.read(2 * 1024 * 1024).decode('utf-8', 'replace')
  except (OSError, URLError, TimeoutError, HTTPException):
    raise DeviceError('Configured health endpoint is unavailable') from None


def _prometheus_up(setting: dict[str, Any]) -> bool:
  """Require an external Prometheus instant query to report this target up."""
  url = setting.get('prometheus_up_url')
  if not url:
    raise DeviceError('External Prometheus health query is not configured')
  try:
    body = json.loads(_read_url(url))
    result = body['data']['result']
    expected_labels = setting.get('prometheus_labels', {})
    healthy = (
      body.get('status') == 'success'
      and len(result) == 1
      and all(
        result[0]['metric'].get(k) == v for k, v in expected_labels.items()
      )
      and float(result[0]['value'][1]) == 1.0
    )
    fresh_url = setting.get('prometheus_fresh_url')
    if fresh_url:
      fresh = json.loads(_read_url(fresh_url))
      values = fresh.get('data', {}).get('result', [])
      healthy = (
        healthy
        and fresh.get('status') == 'success'
        and (len(values) == 1 and float(values[0]['value'][1]) == 1.0)
      )
    return healthy
  except (ValueError, KeyError, TypeError, IndexError):
    return False


def _signing_command(setting: dict[str, Any], release_dir: Path) -> list[str]:
  """Capture trusted, stdlib-only host tooling before any worker runs."""
  tool = Path(setting['firmware_tool'])
  resolved = tool.resolve(strict=True)
  if (
    not tool.is_absolute()
    or tool != resolved
    or resolved.is_relative_to(release_dir.resolve())
    or not tool.is_file()
    or tool.stat().st_uid not in (0, os.geteuid())
    or any(path.stat().st_mode & 0o022 for path in (tool, *tool.parents))
  ):
    raise DeviceError('Signing tool must be protected host-only code')
  code = tool.read_text()
  compile(code, str(tool), 'exec')
  # -I excludes the working directory, PYTHONPATH and user site packages.
  # Captured code cannot be replaced by a worker between sign and verify.
  return ['/usr/bin/python3', '-I', '-c', code]


class Devices:
  """Operate the explicitly configured Office and DFM production devices."""

  def __init__(self, config: dict[str, Any]):
    self.config = config
    rollout = config.get('rollout', {})
    self.settings: dict[str, dict[str, Any]] = rollout.get('devices', {})
    if not isinstance(self.settings, dict):
      raise ValueError('rollout.devices must be an object')

  def _setting(self, name: str) -> dict[str, Any]:
    if name not in (*CLIMATE_DEVICES, 'dfm') or name not in self.settings:
      raise DeviceError(f'No production settings configured for {name}')
    setting = self.settings[name]
    if not isinstance(setting, dict):
      raise DeviceError(f'Invalid production settings for {name}')
    return setting

  def _run(
    self,
    args: list[str],
    *,
    timeout: int = 900,
    input_text: str | None = None,
  ) -> str:
    """Run a command without exposing captured output in raised errors."""
    try:
      result = subprocess.run(
        args,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
      )
    except (OSError, subprocess.TimeoutExpired):
      raise DeviceError(
        'Production device command failed or timed out'
      ) from None
    if result.returncode:
      log_root = Path(self.config['state']) / 'production'
      log_root.mkdir(mode=0o700, parents=True, exist_ok=True)
      log = log_root / 'last-adapter-error.log'
      log.write_text(result.stdout + '\n' + result.stderr)
      log.chmod(0o600)
      raise DeviceError('Production device command failed; inspect private log')
    return result.stdout.strip()

  def inspect(self, name: str) -> dict[str, Any]:
    """Read current runtime health plus pinned network identity."""
    setting = self._setting(name)
    metrics = _read_url(setting['metrics_url'])
    prometheus_ok = _prometheus_up(setting)
    if name in CLIMATE_DEVICES:
      default_node, default_friendly = CLIMATE_NODES[name]
      node = setting.get('node', default_node)
    else:
      node, default_friendly = setting.get('node', 'hvac_filter'), ''
    labels = {'node': node}
    if setting.get('friendly_name', default_friendly):
      labels['friendly_name'] = setting.get('friendly_name', default_friendly)
    if name in CLIMATE_DEVICES:
      if not setting.get('node') or not setting.get('device_host'):
        raise DeviceError(f'{name} node and device host must be configured')
      samples = {
        'uptime': 'esphome_sensor_value',
        'sample_age': 'esphome_sensor_value',
        'sample_fresh': 'esphome_sensor_value',
        'temperature_celsius': 'esphome_sensor_value',
        'humidity': 'esphome_sensor_value',
        'pressure': 'esphome_sensor_value',
      }
      selectors = {
        'uptime': {'id': 'uptime'},
        'sample_age': {'id': 'sensor_sample_age'},
        'sample_fresh': {'id': 'sensor_sample_fresh'},
        'temperature_celsius': {'id': 'temperature_celsius'},
        'humidity': {'id': 'humidity'},
        'pressure': {'id': 'pressure'},
      }
      values: dict[str, float] = {}
      for key, metric in samples.items():
        values[key] = parse_prometheus(metrics, metric, labels | selectors[key])
      fresh = values['sample_fresh'] == 1.0
      for channel in ['temperature_celsius', 'humidity', 'pressure']:
        fresh = (
          fresh
          and parse_prometheus(
            metrics,
            'esphome_sensor_failed',
            labels | {'id': channel},
          )
          == 0
        )
      fresh = fresh and 0 <= values['humidity'] <= 100
      marker = None
      marker_url = setting.get('release_marker_url')
      if marker_url:
        try:
          marker = _read_url(marker_url).strip()
          try:
            payload = json.loads(marker)
            if isinstance(payload, dict):
              marker = str(payload.get('value', payload.get('state', '')))
          except json.JSONDecodeError:
            pass
        except DeviceError:
          marker = None
      identity = self._network_identity(setting)
      return {
        'healthy': fresh
        and 0
        <= values['sample_age']
        <= setting.get('max_sample_age_seconds', 15)
        and prometheus_ok,
        'prometheus_verified': prometheus_ok,
        'identity': identity,
        'chip': setting.get('chip', 'esp8266'),
        'build_identity': marker,
        'uptime': values['uptime'],
        'sample_age': values['sample_age'],
        'sample_age_seconds': values['sample_age'],
        'values': {
          'temperature_celsius': values['temperature_celsius'],
          'relative_humidity_percent': values['humidity'],
          'pressure_hpa': values['pressure'],
        },
      }
    return self._inspect_dfm(setting, metrics, labels, prometheus_ok)

  def _network_identity(self, setting: dict[str, Any]) -> dict[str, str | None]:
    host = setting.get('device_host')
    expected_mac = setting.get('expected_mac')
    observed_mac = None
    if host and expected_mac:
      try:
        address = socket.gethostbyname(host)
        neighbors = self._run(['ip', 'neigh', 'show', address], timeout=5)
        match = re.search(r'\blladdr\s+([0-9a-f:]{17})\b', neighbors, re.I)
        observed_mac = match.group(1).lower() if match else None
      except DeviceError:
        observed_mac = None
      if observed_mac != expected_mac.lower():
        raise DeviceError(
          'Office network identity does not match configured MAC'
        )
    return {
      'host': host,
      'mac': observed_mac or expected_mac,
      'confidence': 'arp-pinned' if observed_mac else 'configured-node',
    }

  def _inspect_dfm(
    self,
    setting: dict[str, Any],
    metrics: str,
    labels: dict[str, str],
    prometheus_ok: bool,
  ) -> dict[str, Any]:
    expected_mac = setting.get('expected_mac')
    if not expected_mac:
      raise DeviceError('DFM stable hardware identity is not configured')
    identity = self._network_identity(setting)
    uptime = parse_prometheus(metrics, 'hvac_filter_uptime_seconds', {})
    sample_age = parse_prometheus(metrics, 'hvac_filter_sample_age_seconds', {})
    valid = parse_prometheus(metrics, 'hvac_filter_sensor_valid', {})
    pressure = parse_prometheus(metrics, 'hvac_filter_pressure_pa', {})
    temperature = parse_prometheus(
      metrics, 'hvac_filter_temperature_celsius', {}
    )
    build_rows = metric_labels(metrics, 'hvac_filter_build_info')
    if len(build_rows) != 1 or build_rows[0].get('board') != 'xiao-esp32c6':
      raise DeviceError('DFM board/build identity is missing or ambiguous')
    status_url = setting.get('status_url')
    if not status_url:
      raise DeviceError('DFM authenticated status endpoint is not configured')
    try:
      status = json.loads(_read_url(status_url))
      ota = status['ota']
      system = status['system']
      elf = ota['running_elf_sha256']
      firmware = status['firmware']
      status_uptime = float(status['uptime_seconds'])
      status_age = float(status['sample_age_seconds'])
    except (ValueError, KeyError, TypeError):
      raise DeviceError('DFM runtime identity/status is invalid') from None
    if not re.fullmatch(r'[a-f0-9]{64}', elf):
      raise DeviceError('DFM running ELF identity is unavailable')
    expected_chip = setting.get('chip', 'esp32c6')
    return {
      'healthy': valid == 1
      and 0
      <= max(sample_age, status_age)
      <= setting.get('max_sample_age_seconds', 3)
      and status.get('valid') is True
      and system.get('metrics_ready') is True
      and status.get('error_code', 0) == 0
      and status.get('consecutive_errors', 0) == 0
      and not ota.get('pending_verify', False)
      and prometheus_ok,
      'identity': identity,
      'chip': expected_chip,
      'build_identity': elf,
      'firmware_version': firmware,
      'sdk': status.get('sdk'),
      'uptime': min(uptime, status_uptime),
      'sample_age': max(sample_age, status_age),
      'sample_age_seconds': max(sample_age, status_age),
      'values': {'pressure_pa': pressure, 'temperature_celsius': temperature},
      'prometheus_verified': prometheus_ok,
    }

  def prepare(
    self,
    name: str,
    candidate: dict[str, Any],
    release_dir: str | Path,
  ) -> dict[str, Any]:
    """Build a private production candidate and return its artifact manifest."""
    setting = self._setting(name)
    inputs = (
      ['secrets_file', 'provenance_file'] if name in CLIMATE_DEVICES else []
    )
    pins = setting.get('private_input_sha256', {})
    for key in inputs:
      source = Path(setting[key])
      if hashlib.sha256(source.read_bytes()).hexdigest() != pins.get(key):
        raise DeviceError('Private production inputs changed; review required')
    if name == 'dfm':
      header = Path(setting['production_source']) / 'main/deployment.local.h'
      if hashlib.sha256(header.read_bytes()).hexdigest() != pins.get('header'):
        raise DeviceError(
          'Private DFM installation header changed; review required'
        )
    if setting.get('patch_reviewed') is not True:
      raise DeviceError('Production component patch review is not approved')
    if name in CLIMATE_DEVICES:
      return self._prepare_climate(name, setting, candidate, Path(release_dir))
    return self._prepare_dfm(setting, candidate, Path(release_dir))

  def preflight_rollback(self, name: str, manifest: dict[str, Any]) -> None:
    """Cache recovery tooling after Monday pruning, before any device write."""
    if name == 'dfm':
      return
    setting = self._setting(name)
    image = manifest.get('image') or setting.get('baseline_image', '')
    if not re.fullmatch(r'[\w./-]+@sha256:[a-f0-9]{64}', image):
      raise DeviceError('Rollback uploader requires an immutable image')
    inspect = ['docker', 'image', 'inspect', image, '--format', '{{.Id}}']

    def available() -> bool:
      return bool(
        re.fullmatch(r'sha256:[a-f0-9]{64}', self._run(inspect, timeout=30))
      )

    try:
      if available():
        return
    except DeviceError:
      pass
    try:
      self._run(['docker', 'pull', image], timeout=600)
      if not available():
        raise DeviceError('Rollback uploader cache verification failed')
    except DeviceError:
      raise DeviceError(
        'Rollback uploader unavailable; expected a locally cached image. '
        'Deployment stopped before changing the device'
      ) from None

  @staticmethod
  def _configuration_path(source: str | Path, configuration: str) -> Path:
    """Resolve an approved relative YAML path inside the source tree."""
    if not isinstance(configuration, str) or not configuration.strip():
      raise DeviceError('Climate profile configuration path is missing')
    if '\\' in configuration:
      raise DeviceError('Climate profile path must use POSIX separators')
    relative = Path(configuration)
    if relative.is_absolute() or '..' in relative.parts:
      raise DeviceError('Climate profile path escapes the production source')
    root = Path(source).resolve(strict=True)
    try:
      selected = (root / relative).resolve(strict=True)
      selected.relative_to(root)
    except (OSError, ValueError):
      raise DeviceError(
        'Climate profile configuration is missing or unsafe'
      ) from None
    if not selected.is_file():
      raise DeviceError('Climate profile configuration is missing')
    return selected

  @staticmethod
  def _release_marker(
    name: str,
    commit: str,
    version: str,
    image: str,
    configuration: str,
  ) -> str:
    """Keep Office IDs stable and distinguish each other climate profile."""
    identity = f'{commit}:{version}:{image}'
    if name != 'office':
      identity += f':{configuration}'
    return hashlib.sha256(identity.encode()).hexdigest()

  def _prepare_climate(
    self,
    name: str,
    setting: dict[str, Any],
    candidate: dict[str, Any],
    release_dir: Path,
  ) -> dict[str, Any]:
    """Build one climate profile with its own pinned identity and secrets."""
    source = setting['production_source']
    commit = candidate.get('commit')
    if not commit or not re.fullmatch(r'[0-9a-f]{40}', commit):
      raise DeviceError('Office candidate requires an exact source commit')
    image = candidate.get('image')
    if not image or '@sha256:' not in image:
      raise DeviceError('Office candidate ESPHome image is not digest pinned')
    configuration = setting.get(
      'configuration',
      'sensor-office.yaml' if name == 'office' else f'profiles/{name}.yaml',
    )
    selected_config = self._configuration_path(source, configuration)
    config_relative = selected_config.relative_to(Path(source).resolve())
    config_relative_text = config_relative.as_posix()
    try:
      orchestrate.git(
        source, 'ls-files', '--error-unmatch', config_relative_text
      )
    except (RuntimeError, ValueError):
      raise DeviceError(
        'Climate profile configuration is not tracked'
      ) from None
    marker = self._release_marker(
      name,
      commit,
      str(candidate.get('candidate_version')),
      image,
      config_relative_text,
    )
    release_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(release_dir, 0o700)
    revision = orchestrate.git(source, 'rev-parse', 'HEAD')
    if revision != commit:
      raise DeviceError(
        'Office production source commit does not match candidate'
      )
    if orchestrate.git(source, 'status', '--porcelain', '--untracked-files=no'):
      raise DeviceError('Office production tracked source has local changes')
    work = release_dir / f'{name}-{marker[:12]}'
    if work.exists():
      raise DeviceError('Office candidate workspace already exists')
    orchestrate.snapshot(source, work, expected_revision=commit)
    secrets = Path(setting['secrets_file'])
    provenance = Path(setting['provenance_file'])
    if not secrets.is_file() or secrets.is_symlink():
      raise DeviceError('Private Office release secrets file is unavailable')
    if not provenance.is_file() or provenance.is_symlink():
      raise DeviceError('Office Wi-Fi provenance record is unavailable')
    shutil.copyfile(secrets, work / 'secrets.yaml')
    os.chmod(work / 'secrets.yaml', 0o600)
    os.chown(work / 'secrets.yaml', 1000, 1000)
    (work / '.private').mkdir(mode=0o700)
    shutil.copyfile(provenance, work / '.private/wifi-provenance.json')
    os.chmod(work / '.private', 0o700)
    os.chmod(work / '.private/wifi-provenance.json', 0o600)
    os.chown(work / '.private', 1000, 1000)
    os.chown(work / '.private/wifi-provenance.json', 1000, 1000)
    yaml = work / 'sensor-office.yaml'
    if config_relative_text != 'sensor-office.yaml':
      selected_path = work / config_relative_text
      rel_text = selected_path.read_text()
      def _rebase_include(match: re.Match[str]) -> str:
        raw_inc = match.group(2).strip()
        if not raw_inc or raw_inc.startswith('/') or '://' in raw_inc:
          return match.group(0)
        resolved_inc = (selected_path.parent / raw_inc).resolve()
        if not resolved_inc.is_relative_to(work.resolve()):
          raise DeviceError('Climate profile include escapes workspace')
        return f'{match.group(1)}{resolved_inc.relative_to(work.resolve()).as_posix()}'
      rel_text = re.sub(r'(!include\s+)([^\s#]+)', _rebase_include, rel_text)
      yaml.write_text(rel_text)
      os.chown(yaml, 1000, 1000)
    text = yaml.read_text()
    if 'text_sensor:' in text:
      raise DeviceError('Office release marker cannot be applied safely')
    block = (
      'text_sensor:\n'
      '  - platform: template\n'
      '    name: Firmware Release ID\n'
      '    id: firmware_release_id\n'
      f'    lambda: return std::string("{marker}");\n'
      '    update_interval: 5s\n\n'
    )
    if 'sensor:\n' in text:
      yaml.write_text(text.replace('sensor:\n', block + 'sensor:\n', 1))
    elif 'packages:\n' in text:
      yaml.write_text(text.rstrip('\n') + '\n\n' + block)
    else:
      raise DeviceError('Office release marker cannot be applied safely')
    os.chown(yaml, 1000, 1000)
    node, _ = CLIMATE_NODES[name]
    node = setting.get('node', node)
    device_host = setting.get('device_host')
    if not device_host:
      raise DeviceError(f'{name} device host is not configured')
    identity_check = (
      'import sys; sys.path.insert(0,"/config/tests"); '
      'from release_checks import load; '
      'c=load(sys.argv[1], True); '
      'sys.exit(0 if c.get("esphome",{}).get("name")==sys.argv[2] '
      'and c.get("wifi",{}).get("use_address")==sys.argv[3] else 19)'
    )
    orchestrate.docker(
      image,
      work,
      [
        'python3',
        '-c',
        identity_check,
        '/config/sensor-office.yaml',
        node,
        device_host,
      ],
      release_dir / f'{name}-identity-check.log',
      cwd='/config',
    )
    hash_code = (
      'import hashlib,json,pathlib,sys; '
      'base=pathlib.Path("/esphome/esphome/components"); '
      'want=json.loads(sys.argv[1]); '
      'got={n:hashlib.sha256((base/n).read_bytes()).hexdigest() for n in want}; '
      'sys.exit(0 if got==want else 17)'
    )
    image = candidate['image']
    self._run(
      [
        'docker',
        'run',
        '--rm',
        '--network',
        'none',
        '--entrypoint',
        'python3',
        image,
        '-c',
        hash_code,
        json.dumps(OFFICE_UPSTREAM_BASELINE),
      ]
    )
    stage = release_dir / 'office-checks'
    stage.mkdir(mode=0o700, exist_ok=True)
    for command, filename in [
      (['python3', 'tests/release_checks.py', '--preflight'], 'preflight.log'),
      (['sh', 'tests/run-fault-tests.sh'], 'fault-tests.log'),
    ]:
      orchestrate.docker(
        image,
        work,
        command,
        stage / filename,
        timeout=900,
        cwd='/config',
      )
    orchestrate.run(
      ['sh', str(Path(__file__).with_name('ensure-network.sh'))],
      log=stage / 'network.log',
    )
    try:
      orchestrate.docker(
        image,
        work,
        ['esphome', 'compile', 'sensor-office.yaml'],
        stage / 'production-build.log',
        online=True,
        timeout=1800,
        cwd='/config',
      )
    finally:
      orchestrate.remove_build_network()
    orchestrate.docker(
      image,
      work,
      ['python3', 'tests/verify_ota_layout.py'],
      stage / 'ota-layout.log',
      cwd='/config',
    )
    binaries = list(work.glob('.esphome/build/*/.pioenvs/*/firmware.bin'))
    if len(binaries) != 1:
      raise DeviceError('Office production compile did not produce one image')
    local_bin = binaries[0]
    actual = hashlib.sha256(local_bin.read_bytes()).hexdigest()
    os.chmod(local_bin, 0o600)
    binary_path = local_bin.relative_to(work)
    return {
      'deployable': True,
      'device': name,
      'artifact': str(local_bin),
      'sha256': actual,
      'commit': commit,
      'dependency_version': candidate.get('candidate_version'),
      'image': image,
      'build_id': marker,
      'configuration': config_relative_text,
      'work_dir': str(work),
      'yaml_path': str(work / 'sensor-office.yaml'),
      'compiled_artifact': str(local_bin),
      'compiled_relative_path': str(binary_path),
    }

  def _prepare_dfm(
    self,
    setting: dict[str, Any],
    candidate: dict[str, Any],
    release_dir: Path,
  ) -> dict[str, Any]:
    """Build and sign with private Linux inputs, never in test containers."""
    source = setting['production_source']
    key = setting['signing_key']
    public = setting['signing_public_key']
    commit = candidate.get('commit')
    if not commit or not re.fullmatch(r'[0-9a-f]{40}', commit):
      raise DeviceError('DFM candidate requires an exact source commit')
    image = candidate.get('image')
    if not image or '@sha256:' not in image:
      raise DeviceError('DFM candidate ESP-IDF image is not digest pinned')
    release_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(release_dir, 0o700)
    if orchestrate.git(source, 'rev-parse', 'HEAD') != commit:
      raise DeviceError('DFM production source commit differs from candidate')
    signer = _signing_command(setting, release_dir)
    work = release_dir / 'dfm-source'
    orchestrate.snapshot(source, work, expected_revision=commit)
    private_header = Path(source) / 'main/deployment.local.h'
    if not private_header.is_file() or private_header.is_symlink():
      raise DeviceError('Private DFM installation header unavailable')
    header = work / 'main/deployment.local.h'
    shutil.copyfile(private_header, header)
    os.chown(header, 1000, 1000)
    header.chmod(0o600)
    environment = work / 'tools/build-env.json'
    build_env = json.loads(environment.read_text())
    build_env.update(image=image, sdk=candidate['candidate_version'])
    environment.write_text(json.dumps(build_env, indent=2) + '\n')
    os.chown(environment, 1000, 1000)
    sdk = work / 'artifacts/sdk'
    sdk.mkdir(parents=True, exist_ok=True)
    orchestrate.stage_dfm_cjson(work, sdk, image, self._run)
    for path in [work, *work.rglob('*')]:
      os.chown(path, 1000, 1000)
    # The generic candidate already passed tests and reproducibility gates.
    # Run them again against the private installation without exposing keys.
    command = ['sh', '-c', 'sh tools/test-all.sh']
    tested_report = json.loads(
      (Path(self.config['state']) / 'latest-build.json').read_text()
    )
    test_image = tested_report.get('test_image', '')
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', test_image):
      raise DeviceError('Immutable successful host-test image unavailable')
    orchestrate.docker(
      test_image,
      work,
      command,
      release_dir / 'dfm-private-tests.log',
      timeout=900,
    )
    for directory in ['build_a', 'build_b']:
      orchestrate.docker(
        image,
        work,
        [
          '/opt/esp/entrypoint.sh',
          'idf.py',
          '-B',
          directory,
          '-DIDF_TARGET=esp32c6',
          'reconfigure',
          'build',
        ],
        release_dir / f'{directory}.log',
        timeout=1800,
      )
    for name in [
      'airscape_dfm.bin',
      'bootloader/bootloader.bin',
      'partition_table/partition-table.bin',
    ]:
      if (work / 'build_a' / name).read_bytes() != (
        work / 'build_b' / name
      ).read_bytes():
        raise DeviceError('Private DFM production builds are not reproducible')
    local = release_dir / 'dfm-production.dfmota'
    orchestrate.run(
      [
        *signer,
        'release',
        '--image',
        str(work / 'build_a/airscape_dfm.bin'),
        '--key',
        key,
        '--source-commit',
        commit,
        '--output',
        str(local),
      ],
      log=release_dir / 'signed-manifest.log',
    )
    release_json = json.loads(
      self._run(
        [
          *signer,
          'verify',
          '--package',
          str(local),
          '--public-key',
          public,
        ],
      )
    )
    actual = hashlib.sha256(local.read_bytes()).hexdigest()
    os.chmod(local, 0o600)
    return {
      'deployable': True,
      'artifact': str(local),
      'sha256': actual,
      'commit': commit,
      'dependency_version': candidate.get('candidate_version'),
      'image': image,
      'build_id': release_json['elf_sha256'],
      'elf_sha256': release_json['elf_sha256'],
      'version': release_json['version'],
    }

  def upload(self, name: str, manifest: dict[str, Any]) -> None:
    """Upload an authenticated candidate; candidate manifests only."""
    if manifest.get('deployable') is not True:
      raise DeviceError('Refusing to upload a test-only firmware artifact')
    identity = manifest.get('device')
    if identity is not None and identity != name:
      raise DeviceError('Firmware manifest belongs to a different device')
    if name in CLIMATE_DEVICES and name != 'office' and identity != name:
      raise DeviceError(
        'Fleet firmware manifest requires explicit device identity'
      )
    artifact = Path(manifest['artifact'])
    if not artifact.is_file() or hashlib.sha256(
      artifact.read_bytes()
    ).hexdigest() != manifest.get('sha256'):
      raise DeviceError('Production upload artifact is missing or changed')
    if name in CLIMATE_DEVICES:
      setting = self._setting(name)
      artifact = Path(manifest['artifact'])
      if not artifact.is_file() or hashlib.sha256(
        artifact.read_bytes()
      ).hexdigest() != manifest.get('sha256'):
        raise DeviceError('Office upload artifact is missing or has changed')
      yaml_path = Path(
        manifest.get('yaml_path') or setting.get('recovery_yaml', '')
      )
      if not yaml_path.is_file():
        raise DeviceError('Office OTA configuration is unavailable')
      work = Path(manifest.get('work_dir') or yaml_path.parent)
      if work not in yaml_path.parents and work != yaml_path.parent:
        raise DeviceError('Office OTA configuration is outside its workspace')
      compiled = manifest.get('compiled_artifact')
      if compiled:
        compiled_path = Path(compiled)
        if not compiled_path.is_file() or hashlib.sha256(
          compiled_path.read_bytes()
        ).hexdigest() != manifest.get('sha256'):
          raise DeviceError(
            'Office ESPHome cached image does not match manifest'
          )
        file_path = '/config/' + str(
          Path(manifest['compiled_relative_path']).as_posix()
        )
        artifact_mount = []
      else:
        file_path = '/artifact.bin'
        artifact_mount = ['-v', f'{artifact}:/artifact.bin:ro']
      container_yaml = '/config/' + yaml_path.relative_to(work).as_posix()
      image = manifest.get('image') or setting.get('baseline_image')
      if not image or '@sha256:' not in image:
        raise DeviceError('Office upload image is not digest pinned')
      container = 'firmware-upload-' + uuid.uuid4().hex[:12]
      command = [
        'docker',
        'run',
        '--rm',
        '--name',
        container,
        '--network',
        'host',
        '--read-only',
        '--tmpfs',
        '/tmp:rw,noexec,nosuid,size=64m',
        '--user',
        '1000:1000',
        '--cap-drop',
        'ALL',
        '--security-opt',
        'no-new-privileges',
        '-e',
        'HOME=/tmp',
        '-v',
        f'{work}:/config',
        *artifact_mount,
        '--entrypoint',
        'esphome',
        image,
        'upload',
        container_yaml,
        '--device',
        setting['device_host'],
        '--file',
        file_path,
      ]
      try:
        self._run(command, timeout=300)
      finally:
        subprocess.run(
          ['docker', 'rm', '-f', container],
          capture_output=True,
          timeout=30,
          check=False,
        )
      return
    setting = self._setting(name)
    package = manifest.get('artifact')
    if not package:
      raise DeviceError('DFM signed package is unavailable')
    command = [
      'python3',
      setting['firmware_tool'],
      'deploy',
      '--execute',
      '--package',
      package,
      '--public-key',
      setting['signing_public_key'],
      '--device',
      setting['device_url'],
    ]
    self._run(command, timeout=180)

  def health(self, name: str, manifest: dict[str, Any]) -> dict[str, Any]:
    """Validate fresh measurements and candidate runtime identity."""
    current = self.inspect(name)
    if not current.get('healthy'):
      raise DeviceError(f'{name} sensor readings are stale or unhealthy')
    expected = manifest.get('build_id')
    if not expected and not (
      name == 'office' and manifest.get('legacy_pre_marker_baseline') is True
    ):
      raise DeviceError(f'{name} release runtime identity is required')
    if expected and current.get('build_identity') != expected:
      raise DeviceError(
        f'{name} running firmware identity does not match release'
      )
    if name in CLIMATE_DEVICES and not current.get('identity', {}).get('mac'):
      raise DeviceError(f'{name} stable hardware identity is unavailable')
    return current
