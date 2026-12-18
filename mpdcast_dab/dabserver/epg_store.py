# Copyright (C) 2026 Lamarqe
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

"""Store of the EPG (SPI) data received over the air: services, programmes and station logos."""

import datetime
import gzip
import json
import logging
import pathlib
import re
import time
import typing
import zlib

logger = logging.getLogger(__name__)

EPG_FILE = 'epg.json.gz'
EPG_FILE_VERSION = 1
LOGO_DIR = 'logos'

# MOT ContentType of images and the ContentSubTypes of JPEG and PNG (TS 101 756, table 17)
CONTENT_TYPE_IMAGE = 2
IMAGE_EXTENSIONS = {1: 'jpg', 3: 'png'}

Programme = dict[str, typing.Any]

class EpgStore():
  """
  EPG data by service (SId), kept in memory and saved to EPG_FILE in the state directory.
  The station logos are saved as files <SId>_<width>x<height>.<ext> in LOGO_DIR.
  """
  # programmes are kept from yesterday until 8 days ahead
  KEEP_PAST = 24 * 3600
  KEEP_FUTURE = 8 * 24 * 3600
  # the EPG file is written at most once per interval (SD card), except for forced saves
  SAVE_INTERVAL = 3600
  # memory limit for the images which are not (yet) referenced by a service
  MAX_IMAGE_BYTES = 4 * 1024 * 1024

  def __init__(self, state_dir: pathlib.Path, now: typing.Callable[[], float] = time.time) -> None:
    self._file = state_dir / EPG_FILE
    self._logo_dir = state_dir / LOGO_DIR
    self._now = now
    # SId -> names and the logos referenced by the service information (ContentNames of MOT objects)
    self.services: dict[int, dict[str, typing.Any]] = {}
    # SId -> programmes sorted by start time
    self.programmes: dict[int, list[Programme]] = {}
    # channel -> time of the last complete reception of its SPI data carousel
    self.complete: dict[str, float] = {}
    # images of the carousels by channel and ContentName: (ContentSubType, data). The logos a service information
    # refers to are in the same carousel; the ContentNames of different carousels may be the same
    self._images: dict[tuple[str, str], tuple[int, bytes]] = {}
    # checksums of the logo files written or compared already: a known logo is not read again (SD card)
    self._logo_checksums: dict[pathlib.Path, int] = {}
    # logo files by SId, read again only if the logo directory changed (its modification time)
    self._logo_index: dict[int, list[pathlib.Path]] = {}
    self._logo_index_time: int | None = None
    self._dirty = False
    self._last_save = 0.0
    self._load()

  # --- received data ---

  def add_service_information(self, channel: str, info: dict[str, typing.Any]) -> None:
    """Service information received in the SPI carousel of the channel"""
    for service in info['services']:
      entry = {'channel': channel,
               'short_name': service['short_name'].strip(),
               'medium_name': service['medium_name'].strip(),
               'long_name': service['long_name'].strip(),
               'logos': [{'content_name': media['url'], 'width': media['width'], 'height': media['height']}
                         for media in service['multimedia'] if media['url']]}
      for bearer in service['bearers']:
        if bearer:
          self.services[bearer['sid']] = entry
    self._dirty = True
    self._save_referenced_logos()

  def add_schedule(self, schedule: dict[str, typing.Any]) -> None:
    """Programme information of one service: replaces the programmes within the scope of the schedule."""
    if not schedule['service'] or not schedule['programmes']:
      return
    sid = schedule['service']['sid']
    new = [self._programme(programme) for programme in schedule['programmes']]
    start = schedule['scope_start'] or min(programme['start'] for programme in new)
    end = schedule['scope_end'] or max(programme['start'] + programme['duration'] for programme in new)
    kept = [programme for programme in self.programmes.get(sid, []) if not start <= programme['start'] < end]
    self.programmes[sid] = sorted(kept + new, key=lambda programme: programme['start'])
    self._dirty = True

  def add_object(self, channel: str, content_name: str, content_type: int, content_sub_type: int,
                 data: bytes) -> None:
    """MOT object of the SPI carousel of the channel which is no SPI object, eg a logo."""
    if content_type != CONTENT_TYPE_IMAGE or content_sub_type not in IMAGE_EXTENSIONS:
      return
    # a new version replaces the former one (and becomes the newest entry for the memory limit)
    self._images.pop((channel, content_name), None)
    self._images[(channel, content_name)] = (content_sub_type, data)
    while sum(len(image) for _, image in self._images.values()) > self.MAX_IMAGE_BYTES:
      del self._images[next(iter(self._images))]
    # only the logos of this object (the service information saves all referenced ones)
    self._save_referenced_logos((channel, content_name))

  def mark_complete(self, channel: str) -> None:
    self.complete[channel] = self._now()
    self._dirty = True

  @staticmethod
  def _programme(programme: dict[str, typing.Any]) -> Programme:
    result = {key: programme[key] for key in ('start', 'duration', 'short_id', 'short_name', 'medium_name',
                                               'long_name', 'short_description', 'long_description')
              if programme[key]}
    if programme['local_time_offset']:
      result['local_time_offset'] = programme['local_time_offset']
    if programme['genres']:
      result['genres'] = [genre['href'] for genre in programme['genres']]
    result.setdefault('start', 0)
    result.setdefault('duration', 0)
    return result

  # --- queries ---

  def programmes_between(self, sid: int, start: float, end: float) -> list[Programme]:
    return [programme for programme in self.programmes.get(sid, [])
            if programme['start'] < end and programme['start'] + programme['duration'] > start]

  def current_programme(self, sid: int, now: float | None = None) -> Programme | None:
    now = self._now() if now is None else now
    return next(iter(self.programmes_between(sid, now, now + 1)), None)

  def complete_since(self, channel: str) -> float | None:
    return self.complete.get(channel)

  def logo_files(self, sid: int) -> list[pathlib.Path]:
    """The logo files of the service (asked for each station of the web UI's station list)"""
    try:
      modified: int | None = self._logo_dir.stat().st_mtime_ns
    except OSError:
      modified = None
    if modified != self._logo_index_time:
      self._logo_index = {}
      for path in sorted(self._logo_dir.iterdir()) if modified is not None else []:
        prefix = path.name.split('_', 1)[0]
        if path.name.endswith('.tmp') or not re.fullmatch('[0-9a-f]+', prefix):
          continue
        self._logo_index.setdefault(int(prefix, 16), []).append(path)
      self._logo_index_time = modified
    return list(self._logo_index.get(sid, []))

  # --- logos ---

  def _save_referenced_logos(self, image_key: tuple[str, str] | None = None) -> None:
    """
    The logos of the received images which the services refer to (only the one of image_key, if given).
    A service uses the images of the carousel of its service information.
    """
    for sid, service in self.services.items():
      for logo in service['logos']:
        key = (service.get('channel', ''), logo['content_name'])
        if image_key is not None and key != image_key:
          continue
        image = self._images.get(key)
        if image:
          self._save_logo(sid, logo, *image)

  def _save_logo(self, sid: int, logo: dict[str, typing.Any], content_sub_type: int, data: bytes) -> None:
    width, height = logo['width'], logo['height']
    if not width or not height:
      width, height = image_size(data)
    path = self._logo_dir / f'{sid:x}_{width}x{height}.{IMAGE_EXTENSIONS[content_sub_type]}'
    checksum = zlib.crc32(data)
    if self._logo_checksums.get(path) == checksum:
      return
    try:
      if path.is_file() and path.read_bytes() == data:
        self._logo_checksums[path] = checksum
        return
      self._logo_dir.mkdir(parents=True, exist_ok=True)
      temp_file = path.with_name(path.name + '.tmp')
      temp_file.write_bytes(data)
      temp_file.replace(path)
      self._logo_checksums[path] = checksum
      # the modification time of the directory may not show the change at once (eg NFS attribute cache)
      self._logo_index_time = None
      logger.info('Saved station logo %s', path.name)
    except OSError as error:
      logger.warning('Could not save the station logo %s: %s', path, error)

  # --- persistence ---

  def prune(self) -> None:
    """Removes the programmes outside of the time window to keep"""
    now = self._now()
    for sid, programmes in self.programmes.items():
      kept = [programme for programme in programmes
              if programme['start'] + programme['duration'] > now - self.KEEP_PAST
              and programme['start'] < now + self.KEEP_FUTURE]
      if len(kept) != len(programmes):
        self.programmes[sid] = kept
        self._dirty = True
    self.programmes = {sid: programmes for sid, programmes in self.programmes.items() if programmes}

  def save(self, force: bool = False) -> None:
    """Saves the changes: at once if forced, otherwise at most once per SAVE_INTERVAL"""
    if not self._dirty or (not force and self._now() - self._last_save < self.SAVE_INTERVAL):
      return
    self.prune()
    data = {'version': EPG_FILE_VERSION,
            'saved': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
            'complete': self.complete,
            'services': {str(sid): service for sid, service in self.services.items()},
            'programmes': {str(sid): programmes for sid, programmes in self.programmes.items()}}
    temp_file = self._file.with_name(self._file.name + '.tmp')
    try:
      self._file.parent.mkdir(parents=True, exist_ok=True)
      temp_file.write_bytes(gzip.compress(json.dumps(data, ensure_ascii=False).encode('utf-8')))
      temp_file.replace(self._file)
      self._dirty = False
      self._last_save = self._now()
      logger.info('Saved the EPG of %d services to %s', len(self.programmes), self._file)
    except OSError as error:
      logger.warning('Could not save the EPG to %s: %s', self._file, error)

  def _load(self) -> None:
    try:
      data = json.loads(gzip.decompress(self._file.read_bytes()).decode('utf-8'))
      complete = {str(channel): float(timestamp) for channel, timestamp in data['complete'].items()}
      services = {int(sid): service for sid, service in data['services'].items()}
      programmes = {int(sid): list(programmes) for sid, programmes in data['programmes'].items()}
    except FileNotFoundError:
      return
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError) as error:
      logger.warning('Could not load the EPG of %s: %s', self._file, error)
      return
    self.complete, self.services, self.programmes = complete, services, programmes
    self._last_save = self._now()
    self.prune()
    logger.info('Loaded the EPG of %d services from %s', len(self.programmes), self._file)


def image_size(data: bytes) -> tuple[int, int]:
  """Width and height of a PNG or JPEG image, (0, 0) if unknown"""
  if data[:8] == b'\x89PNG\r\n\x1a\n' and len(data) >= 24:
    return int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')
  if data[:2] == b'\xff\xd8':
    # JPEG: start of frame marker (SOF0 .. SOF15, except DHT, JPG and DAC) holds the size
    for match in re.finditer(b'\xff[\xc0-\xcf]', data):
      if match.group()[1] not in (0xc4, 0xc8, 0xcc) and match.start() + 9 <= len(data):
        position = match.start()
        height = int.from_bytes(data[position + 5:position + 7], 'big')
        width = int.from_bytes(data[position + 7:position + 9], 'big')
        return width, height
  return 0, 0
