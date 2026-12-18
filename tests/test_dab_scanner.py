"""Tests of the DAB scanner: station list, saving and loading of the scan results."""

import asyncio
import json
import threading

import pytest

# the scanner needs the DAB+ library (C++ extension)
pytest.importorskip('mpdcast_dab.dabserver.welle_io')

# pylint: disable=wrong-import-position
from mpdcast_dab.dabserver import dab_scanner
from mpdcast_dab.dabserver.dab_scanner import DabScanner

CHANNELS = ['5C', '5D', '11D']


class FakeDevice:
  """
  DAB device with the services and ensemble labels of channels.
  Tuning to a channel reports the signal presence, its ensemble label and its services.
  """

  def __init__(self, channels, spi_services=None):
    # channel -> (ensemble label, {service id: name})
    self.channels = channels
    # data services with the SPI user application (0x7)
    self.spi_services = spi_services or set()
    self.lock = threading.Lock()
    self.channel = ''
    self._tasks = set()

  def set_channel(self, channel, handler, is_scan):
    assert is_scan
    self.channel = channel
    task = asyncio.get_running_loop().create_task(self._report(channel, handler))
    self._tasks.add(task)
    task.add_done_callback(self._tasks.discard)
    return True

  async def _report(self, channel, handler):
    await asyncio.sleep(0)
    if channel not in self.channels:
      await handler.on_signal_presence(False)
      return
    await handler.on_signal_presence(True)
    ensemble, services = self.channels[channel]
    await handler.on_set_ensemble_label(ensemble)
    for service_id in services:
      await handler.on_service_detected(service_id)
    for service_id in self.spi_services:
      await handler.on_service_detected(service_id)

  def reset_channel(self):
    self.channel = ''

  def get_channel(self):
    return self.channel

  def is_audio_service(self, service_id):
    return service_id not in self.spi_services

  def get_user_applications(self, service_id):
    return [0x7] if service_id in self.spi_services else [0x2]

  def get_service_name(self, service_id):
    for _, services in self.channels.values():
      if service_id in services:
        # the library pads the names with spaces
        return services[service_id].ljust(16)
    return ''


@pytest.fixture(autouse=True)
def fast_scan(monkeypatch):
  monkeypatch.setattr(DabScanner, 'SERVICE_DISCOVERY_TIMEOUT', 0)
  monkeypatch.setattr(DabScanner, 'SERVICE_LABEL_TIMEOUT', 0)
  monkeypatch.setattr(dab_scanner, 'all_channel_names', lambda: CHANNELS)


def create_scanner(tmp_path, channels=None, spi_services=None):
  return DabScanner(FakeDevice(channels or {}, spi_services), state_dir=tmp_path)


async def scan(scanner):
  await scanner.start_scan()
  await scanner._scanner_task  # pylint: disable=protected-access


DEFAULT_CHANNELS = {'5C':  ('DR Deutschland ', {1: 'Dlf', 2: 'Dlf Kultur'}),
                    '11D': ('BR Bayern', {3: 'BAYERN 1 Nby/Opf'})}
DEFAULT_STATIONS = [{'channel': '5C',  'name': 'Dlf',              'ensemble': 'DR Deutschland', 'sid': 1},
                    {'channel': '5C',  'name': 'Dlf Kultur',       'ensemble': 'DR Deutschland', 'sid': 2},
                    {'channel': '11D', 'name': 'BAYERN 1 Nby/Opf', 'ensemble': 'BR Bayern',      'sid': 3}]


async def test_scan_does_not_save(tmp_path):
  scanner = create_scanner(tmp_path, DEFAULT_CHANNELS)
  await scan(scanner)
  assert scanner.get_stations() == DEFAULT_STATIONS
  status = scanner.status()
  assert status['scanner_status'] == 'Scan finished. Found 3 radio services.'
  assert status['download_ready']
  assert status['save_ready']
  assert not (tmp_path / 'dab_scan.json').exists()


async def test_save(tmp_path):
  scanner = create_scanner(tmp_path, DEFAULT_CHANNELS)
  await scan(scanner)
  scanner.save()
  status = scanner.status()
  assert status['scanner_status'] == 'Saved 3 radio services. They are loaded on the next start.'
  assert not status['save_ready']
  data = json.loads((tmp_path / 'dab_scan.json').read_text(encoding='utf-8'))
  assert data['version'] == 2
  assert data['stations'] == DEFAULT_STATIONS
  assert data['spi_services'] == {}
  assert not (tmp_path / 'dab_scan.json.tmp').exists()


async def test_restart_loads_the_saved_stations(tmp_path):
  scanner = create_scanner(tmp_path, DEFAULT_CHANNELS)
  await scan(scanner)
  scanner.save()
  # new scanner, as after a restart: no scan needed
  scanner = create_scanner(tmp_path)
  assert scanner.get_stations() == DEFAULT_STATIONS
  status = scanner.status()
  assert status['download_ready']
  assert not status['save_ready']
  assert status['scanner_status'].startswith('Loaded 3 radio services of the scan from ')
  playlist = scanner.get_playlist(dab_scanner.yarl.URL('http://host:8864/stream/'))
  assert 'http://host:8864/stream/5C/Dlf%20Kultur' in playlist


async def test_new_scan_replaces_the_loaded_stations_until_saved(tmp_path):
  scanner = create_scanner(tmp_path, DEFAULT_CHANNELS)
  await scan(scanner)
  scanner.save()
  saved = (tmp_path / 'dab_scan.json').read_text(encoding='utf-8')
  scanner = create_scanner(tmp_path, {'5D': ('Antenne DE', {7: 'ROCK ANTENNE'})})
  await scan(scanner)
  assert scanner.get_stations() == [{'channel': '5D', 'name': 'ROCK ANTENNE', 'ensemble': 'Antenne DE', 'sid': 7}]
  assert scanner.status()['save_ready']
  # the file stays unchanged until the user saves
  assert (tmp_path / 'dab_scan.json').read_text(encoding='utf-8') == saved


async def test_nothing_to_save(tmp_path):
  scanner = create_scanner(tmp_path)
  await scan(scanner)
  assert scanner.status()['scanner_status'] == 'Scan finished. Found 0 radio services.'
  assert not scanner.status()['save_ready']
  scanner.save()
  assert scanner.status()['scanner_status'] == 'No radio services to save.'
  assert not (tmp_path / 'dab_scan.json').exists()


async def test_no_save_while_scanning(tmp_path):
  scanner = create_scanner(tmp_path, DEFAULT_CHANNELS)
  await scanner.start_scan()
  assert not scanner.status()['save_ready']
  scanner.save()
  assert scanner.ui_status['scanner_status'] == 'Scan in progress. Saving not possible.'
  await scanner._scanner_task  # pylint: disable=protected-access
  assert not (tmp_path / 'dab_scan.json').exists()


async def test_stopped_scan_keeps_the_stations_found_so_far(tmp_path):
  scanner = create_scanner(tmp_path, DEFAULT_CHANNELS)
  # stop the scan once the first channel was scanned
  original = scanner._collect_service_names  # pylint: disable=protected-access
  async def collect_and_stop(channel):
    await original(channel)
    scanner.stop_scan()
  scanner._collect_service_names = collect_and_stop  # pylint: disable=protected-access
  await scanner.start_scan()
  with pytest.raises(asyncio.CancelledError):
    await scanner._scanner_task  # pylint: disable=protected-access
  assert scanner.get_stations() == DEFAULT_STATIONS[:2]
  assert scanner.status()['scanner_status'] == 'Scan stopped. Found 2 radio services.'
  scanner.save()
  assert create_scanner(tmp_path).get_stations() == DEFAULT_STATIONS[:2]


async def test_no_scan_file(tmp_path):
  scanner = create_scanner(tmp_path)
  assert scanner.get_stations() == []
  assert not scanner.status()['download_ready']


@pytest.mark.parametrize('content', [
  'no json', '{}',
  '{"stations": [1], "spi_services": {}, "scan_time": "2026-12-13T10:00:00+01:00"}',
  '{"stations": [], "spi_services": {}, "scan_time": "yesterday"}',
  '{"stations": [], "scan_time": "2026-12-13T10:00:00+01:00"}'])
async def test_invalid_scan_file(tmp_path, caplog, content):
  (tmp_path / 'dab_scan.json').write_text(content, encoding='utf-8')
  scanner = create_scanner(tmp_path)
  assert scanner.get_stations() == []
  assert 'Could not load the scan results' in caplog.text


async def test_scan_file_with_unknown_channels(tmp_path):
  stations = [{'channel': '5C', 'name': 'Dlf', 'sid': 1}, {'channel': 'XX', 'name': 'Unknown', 'sid': 2},
              {'channel': '5D', 'name': '', 'sid': 3}]
  (tmp_path / 'dab_scan.json').write_text(json.dumps({'version': 2, 'scan_time': '2026-12-13T10:00:00+01:00',
                                                      'stations': stations, 'spi_services': {'XX': [9]}}),
                                          encoding='utf-8')
  scanner = create_scanner(tmp_path)
  assert scanner.get_stations() == [{'channel': '5C', 'name': 'Dlf', 'ensemble': '', 'sid': 1}]
  assert scanner.spi_services == {}



async def test_spi_services(tmp_path):
  # the SPI data service 0xe0d110bc is no station, but is saved as SPI service of its channel
  scanner = create_scanner(tmp_path, {'5C': ('DR Deutschland', {1: 'Dlf', 0xe0d110bc: 'EPG Deutschland'})},
                           spi_services={0xe0d110bc})
  await scan(scanner)
  assert scanner.get_stations() == [{'channel': '5C', 'name': 'Dlf', 'ensemble': 'DR Deutschland', 'sid': 1}]
  assert scanner.spi_services == {'5C': [0xe0d110bc]}
  scanner.save()
  assert create_scanner(tmp_path).spi_services == {'5C': [0xe0d110bc]}


async def test_scan_preempts_the_epg_grab(tmp_path):
  calls = []
  async def preempt():
    calls.append('preempt')
  scanner = DabScanner(FakeDevice(DEFAULT_CHANNELS), state_dir=tmp_path, preempt=preempt)
  await scan(scanner)
  assert calls == ['preempt']


async def test_unwritable_state_dir(tmp_path, caplog):
  blocker = tmp_path / 'file'
  blocker.write_text('')
  scanner = create_scanner(blocker / 'state', DEFAULT_CHANNELS)
  await scan(scanner)
  scanner.save()
  assert scanner.status()['scanner_status'] == 'Saving the radio services failed. See the log for details.'
  # the user can try again
  assert scanner.status()['save_ready']
  # the scan result is still available until the restart
  assert scanner.get_stations() == DEFAULT_STATIONS
  assert 'Could not save the scan results' in caplog.text


def test_default_state_dir(monkeypatch, tmp_path):
  monkeypatch.setenv('STATE_DIRECTORY', '/var/lib/mpdcast-dab')
  assert dab_scanner.default_state_dir() == dab_scanner.pathlib.Path('/var/lib/mpdcast-dab')
  monkeypatch.delenv('STATE_DIRECTORY')
  monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path))
  assert dab_scanner.default_state_dir() == tmp_path / 'mpdcast-dab'
  monkeypatch.delenv('XDG_STATE_HOME')
  monkeypatch.setenv('HOME', str(tmp_path))
  assert dab_scanner.default_state_dir() == tmp_path / '.local' / 'state' / 'mpdcast-dab'
