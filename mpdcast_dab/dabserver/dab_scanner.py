# Copyright (C) 2024 Lamarqe
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License
# as published by the Free Software Foundation, version 3.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty
# of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
# See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""DAB Scanner to find all DAB radio services and generate a playlist."""

import asyncio
import datetime
import json
import logging
import os
import pathlib
import typing

import yarl

from .welle_io import DabDevice, ChannelEventHandler, all_channel_names
from .dab_callbacks import ChannelEventPass

logger = logging.getLogger(__name__)

UiStatus = typing.TypedDict('UiStatus', {'scanner_status': str,
                                         'download_ready': bool,
                                         'save_ready': bool,
                                         'is_scan_active': bool,
                                         'progress': int,
                                         'progress_text': str})

Station = typing.TypedDict('Station', {'channel': str, 'name': str, 'ensemble': str, 'sid': int})

# file with the stations saved by the user, loaded on start
SCAN_FILE = 'dab_scan.json'
SCAN_FILE_VERSION = 2

# user application type of the SPI (EPG), signalled with FIG 0/13 (TS 101 756, table 16)
UA_TYPE_SPI = 0x7

def default_state_dir() -> pathlib.Path:
  """
  Directory for the scan results: the one of systemd (StateDirectory= of the service),
  otherwise the XDG state directory of the user (eg when started manually).
  """
  systemd_dir = os.environ.get('STATE_DIRECTORY')
  if systemd_dir:
    return pathlib.Path(systemd_dir.split(':')[0])
  xdg_dir = os.environ.get('XDG_STATE_HOME') or pathlib.Path.home() / '.local' / 'state'
  return pathlib.Path(xdg_dir) / 'mpdcast-dab'

class DabScanner(ChannelEventHandler, ChannelEventPass):
  SERVICE_DISCOVERY_TIMEOUT = 10
  # additional time to wait for service labels which were not received yet (eg weak signal)
  SERVICE_LABEL_TIMEOUT = 10

  def __init__(self, device: DabDevice, state_dir: pathlib.Path | None = None,
               preempt: typing.Callable[[], typing.Awaitable[None]] | None = None) -> None:
    ChannelEventHandler.__init__(self)
    self._dab_device: DabDevice = device
    # called before the scan takes the device: stops a running EPG grab
    self._preempt = preempt
    self._is_signal: bool | None = None
    self._scanner_task: asyncio.Task | None = None
    self._all_channel_names = all_channel_names()
    self.scan_results: dict[str, dict[int, dict[str, str]]] = {}
    # ensemble (multiplex) label by channel, eg 'DR Deutschland'. Usually names the operator
    self.ensembles: dict[str, str] = {}
    # data services (SId) of the running scan by channel, and the SPI (EPG) services among them
    self._data_services: dict[str, set[int]] = {}
    self._scanned_spi_services: dict[str, list[int]] = {}
    self.ui_status: UiStatus = {'scanner_status': '&nbsp;', 
                                'download_ready': False,
                                'save_ready': False,
                                'is_scan_active': False,
                                'progress': 0,
                                'progress_text': '&nbsp;'}

    # internal update notification event
    self._signal_presence_event = asyncio.Event()

    # stations of the last scan (or of the scan file). A running scan collects new ones in scan_results
    self.stations: list[Station] = []
    # SPI (EPG) data services by channel, of the last scan (or of the scan file)
    self.spi_services: dict[str, list[int]] = {}
    # the stations are those of the scan file (saved or loaded)
    self._saved = False
    self._scan_file = (state_dir or default_state_dir()) / SCAN_FILE
    self._load()

  async def start_scan(self) -> dict:
    if not self._scanner_task and self._preempt:
      await self._preempt()
    if self._scanner_task:
      self.ui_status['scanner_status']      = 'Scan in progress. No new scan possible.'
    elif not self._dab_device.lock.acquire(blocking=False):
      self.ui_status['scanner_status']      = 'DAB device is locked. No scan possible.'
    else:
      self._scanner_task = asyncio.create_task(self._run_scan())
      self.ui_status['scanner_status']      = 'Scan started succesfully'
    return { }

  def get_playlist(self, base_url: yarl.URL, suffix: str = '') -> str:
    playlist = '#EXTM3U\n'
    for station in self.get_stations():
      stream_url = base_url / station['channel'] / (station['name'] + suffix)
      playlist+= '#EXTINF:-1,' + station['name'] + '\n'
      playlist+= str(stream_url) + '\n'
    return playlist

  def find_station(self, channel: str, name: str) -> Station | None:
    return next((station for station in self.get_stations()
                 if station['channel'] == channel and station['name'] == name), None)

  def get_stations(self) -> list[Station]:
    """While scanning, the stations found so far. Otherwise the ones of the last scan."""
    if self._scanner_task:
      return self._scanned_stations()
    return list(self.stations)

  def _scanned_stations(self) -> list[Station]:
    stations: list[Station] = []
    for channel_name, channel_details in self.scan_results.items():
      for service_id, service_details in channel_details.items():
        # services without label can not be addressed (the stream URL contains the name)
        if service_details.get('name'):
          stations.append({'channel': channel_name, 'name': service_details['name'],
                           'ensemble': self.ensembles.get(channel_name, ''), 'sid': service_id})
    return stations

  def status(self) -> UiStatus:
    if self._scanner_task:
      self.ui_status['is_scan_active'] = True
      number_of_channels  = len(self._all_channel_names)
      scanned_channels    = max (0, len(self.scan_results.keys()) - 1)
      progress            = int(100.0 * scanned_channels / number_of_channels)
      discovered_services = 0
      self.ui_status['progress'] = progress
      for services in self.scan_results.values():
        for service_details in services.values():
          if service_details.get('name'):
            discovered_services+= 1
      self.ui_status['progress_text'] = str(progress) + '% (' + str(scanned_channels)
      self.ui_status['progress_text']+= ' of ' + str(number_of_channels) + ' channels)'
      self.ui_status['progress_text']+= ' Found ' + str(discovered_services) + ' radio services.'
      self.ui_status['scanner_status'] = 'Scan in progress. Currently scanning channel '
      self.ui_status['scanner_status']+= self._dab_device.get_channel() + '.'
    else:
      self.ui_status['progress_text'] = '&nbsp;'
      self.ui_status['progress'] = 0
      self.ui_status['is_scan_active'] = False
    self.ui_status['save_ready'] = not self._scanner_task and bool(self.stations) and not self._saved
    return self.ui_status

  def stop_scan(self) -> dict:
    if self._scanner_task:
      self._scanner_task.cancel()
    return { }

  async def _run_scan(self) -> None:
    result = 'finished'
    try:
      self.scan_results = {}
      self.ensembles = {}
      self._data_services = {}
      self._scanned_spi_services = {}
      self.ui_status['download_ready'] = False
      for channel in self._all_channel_names:
        self.scan_results[channel] = {}
        # tune to the channel
        self._dab_device.set_channel(channel, self, True)
        await self._signal_presence_event.wait()
        if self._is_signal:
          # wait for service detection
          await asyncio.sleep(DabScanner.SERVICE_DISCOVERY_TIMEOUT)
          await self._collect_service_names(channel)
          await self._collect_spi_services(channel)

        self._dab_device.reset_channel()
    except asyncio.CancelledError:
      self._dab_device.reset_channel()
      result = 'stopped'
      raise
    finally:
      # scan finished. release the DAB device and remove strong reference to running task
      self._dab_device.lock.release()
      self._scanner_task = None
      self._finish_scan(result)

  def _finish_scan(self, result: str) -> None:
    self.stations = self._scanned_stations()
    self.spi_services = dict(self._scanned_spi_services)
    self._saved = False
    self.ui_status['scanner_status'] = 'Scan ' + result + '. Found ' + str(len(self.stations)) + ' radio services.'
    self.ui_status['download_ready'] = bool(self.stations)

  def save(self) -> dict:
    """Save the stations of the last scan (user action), to load them on the next start."""
    if self._scanner_task:
      self.ui_status['scanner_status'] = 'Scan in progress. Saving not possible.'
    elif not self.stations:
      self.ui_status['scanner_status'] = 'No radio services to save.'
    elif self._save():
      self._saved = True
      self.ui_status['scanner_status'] = ('Saved ' + str(len(self.stations))
                                          + ' radio services. They are loaded on the next start.')
    else:
      self.ui_status['scanner_status'] = 'Saving the radio services failed. See the log for details.'
    return { }

  def _save(self) -> bool:
    data = {'version':   SCAN_FILE_VERSION,
            'scan_time': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
            'stations':  self.stations,
            'spi_services': self.spi_services}
    temp_file = self._scan_file.with_name(self._scan_file.name + '.tmp')
    try:
      self._scan_file.parent.mkdir(parents=True, exist_ok=True)
      temp_file.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
      # replace the previous file only once the new one is complete
      temp_file.replace(self._scan_file)
      logger.info('Saved %d radio services to %s', len(self.stations), self._scan_file)
      return True
    except OSError as error:
      logger.warning('Could not save the scan results to %s: %s', self._scan_file, error)
      return False

  def _load(self) -> None:
    try:
      data = json.loads(self._scan_file.read_text(encoding='utf-8'))
      stations: list[Station] = [{'channel':  str(station['channel']),
                                  'name':     str(station['name']),
                                  'ensemble': str(station.get('ensemble', '')),
                                  'sid':      int(station['sid'])}
                                 for station in data['stations']]
      spi_services = {str(channel): [int(sid) for sid in sids] for channel, sids in data['spi_services'].items()}
      scan_time = datetime.datetime.fromisoformat(data['scan_time'])
    except FileNotFoundError:
      return
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
      logger.warning('Could not load the scan results of %s: %s', self._scan_file, error)
      return
    # only stations which can be streamed
    self.stations = [station for station in stations
                     if station['name'] and station['channel'] in self._all_channel_names]
    self.spi_services = {channel: sids for channel, sids in spi_services.items() if channel in self._all_channel_names}
    logger.info('Loaded %d radio services from %s', len(self.stations), self._scan_file)
    self._saved = True
    if self.stations:
      self.ui_status['download_ready'] = True
      self.ui_status['scanner_status'] = ('Loaded ' + str(len(self.stations)) + ' radio services of the scan from '
                                          + scan_time.strftime('%Y-%m-%d %H:%M') + '.')

  async def _collect_service_names(self, channel: str) -> None:
    services = self.scan_results[channel]
    for _ in range(DabScanner.SERVICE_LABEL_TIMEOUT + 1):
      for service_id, details in services.items():
        if not details.get('name'):
          details['name'] = self._dab_device.get_service_name(service_id).rstrip()
      if all(details['name'] for details in services.values()):
        return
      await asyncio.sleep(1)
    missing = sum(1 for details in services.values() if not details.get('name'))
    logger.warning('Channel %s: no label received for %d service(s). They are skipped.', channel, missing)

  async def _collect_spi_services(self, channel: str) -> None:
    """The SPI (EPG) data services of the channel. The user applications (FIG 0/13) may need some more time."""
    # audio services may not have been known as such when they were detected (eg SPI in X-PAD of an audio service)
    data_services = {service_id for service_id in self._data_services.get(channel, set())
                     if not self._dab_device.is_audio_service(service_id)}
    user_applications: dict[int, list[int]] = {}
    for _ in range(DabScanner.SERVICE_LABEL_TIMEOUT + 1):
      user_applications = {service_id: self._dab_device.get_user_applications(service_id)
                           for service_id in data_services}
      if all(user_applications.values()):
        break
      await asyncio.sleep(1)
    spi_services = sorted(service_id for service_id, applications in user_applications.items()
                          if UA_TYPE_SPI in applications)
    if spi_services:
      self._scanned_spi_services[channel] = spi_services

  async def on_service_detected(self, service_id: int) -> None:
    current_channel = list(self.scan_results.keys())[-1]
    if not service_id in self.scan_results[current_channel].keys():
      if self._dab_device.is_audio_service(service_id):
        self.scan_results[current_channel][service_id] = {}
      else:
        self._data_services.setdefault(current_channel, set()).add(service_id)

  async def on_set_ensemble_label(self, label: str) -> None:
    if self.scan_results:
      current_channel = list(self.scan_results.keys())[-1]
      self.ensembles[current_channel] = label.strip()

  async def on_signal_presence(self, is_signal: bool) -> None:
    self._is_signal = is_signal
    self._signal_presence_event.set()
    self._signal_presence_event.clear()

  async def stop(self) -> None:
    if self._scanner_task:
      self._scanner_task.cancel()
      try:
        await self._scanner_task
      except asyncio.CancelledError:
        pass
