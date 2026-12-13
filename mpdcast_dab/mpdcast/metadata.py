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

"""
The sources of the song details (metadata) shown by the cast device: local songs of MPD,
web radio streams (ICY tags), TvHeadend channels (EPG) and stations of the DAB server (labels, slides).
"""

import abc
import asyncio
import logging
from typing import Any

import aiohttp

from . import dabserver_connector, tvheadend_connector
from .browse import StationLogos
from .cast_data import CastData, Progress
from .imageserver import ImageRequestHandler
from .song import Song, parse_seconds

logger = logging.getLogger(__name__)

# time after the end of a show, until the details of the next show are requested from TvHeadend
TVHEADEND_EPG_DELAY = 10
# errors of a server, which is not a source of the stream (eg the stream URL looks like one of the DAB server)
SOURCE_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError)


class Source(abc.ABC):
  """The source of the details of the current song / stream."""

  @abc.abstractmethod
  async def fill(self, cast_data: CastData) -> None:
    """Fills the current details."""

  async def changed(self) -> None:
    """Waits until the details changed (by default: never)."""
    await asyncio.Event().wait()

  def close(self) -> None:
    """Stops following the changes."""


class LocalSongSource(Source):
  """A song of MPD: tags, embedded cover picture and the (seekable) position."""

  def __init__(self, song: Song, mpd_client: Any, image_cache: ImageRequestHandler) -> None:
    self._song        = song
    self._mpd_client  = mpd_client
    self._image_cache = image_cache

  async def fill(self, cast_data: CastData) -> None:
    cast_data.title = self._song.title or self._song.name or ''
    if self._song.artist:
      cast_data.artist = self._song.artist
      picture_dict = await self._mpd_client.readpicture(self._song.file)
      if picture_dict:
        cast_data.image_url = self._image_cache.store_song_picture(self._song.file, picture_dict)
    cast_data.progress = song_progress(await self._mpd_client.status())


def song_progress(mpd_status: dict[str, Any]) -> Progress | None:
  """The position within the current song of MPD, None if its duration is unknown."""
  try:
    elapsed = float(mpd_status['elapsed'])
  except (KeyError, ValueError):
    return None
  duration = parse_seconds(mpd_status.get('duration'))
  if duration is None:
    return None
  return Progress(elapsed, duration, seekable = True)


class IcyStreamSource(Source):
  """A web radio stream: MPD reports the ICY StreamTitle as title and the ICY station name as name."""

  def __init__(self, song: Song) -> None:
    self._song = song

  async def fill(self, cast_data: CastData) -> None:
    station_name = self._song.name or ''
    stream_title = self._song.title or ''
    if stream_title and stream_title != station_name:
      cast_data.title  = stream_title
      cast_data.artist = station_name
    else:
      cast_data.title  = station_name or stream_title


class TvheadendSource(Source):
  """A radio channel of TvHeadend: the current show of the EPG, updated when it ends."""

  def __init__(self, channel: tvheadend_connector.TvheadendChannel) -> None:
    self._channel = channel

  async def fill(self, cast_data: CastData) -> None:
    await self._channel.fill_cast_data(cast_data)
    show_progress = self._channel.get_show_progress()
    if show_progress:
      cast_data.progress = Progress(*show_progress)

  async def changed(self) -> None:
    remaining_time = self._channel.get_remaining_show_time()
    if remaining_time is None:
      # no EPG data
      await super().changed()
    else:
      await asyncio.sleep(max(0, remaining_time + TVHEADEND_EPG_DELAY))


class DabSource(Source):
  """A station of the DAB server: dynamic label and slides (images) change while playing."""

  def __init__(self, station: dabserver_connector.DabserverStation) -> None:
    self._station = station
    self._label_task: asyncio.Task | None = None
    self._image_task: asyncio.Task | None = None

  async def fill(self, cast_data: CastData) -> None:
    self._station.fill_cast_data(cast_data)

  async def changed(self) -> None:
    if not self._label_task:
      self._label_task = asyncio.create_task(self._station.new_label())
    if not self._image_task:
      self._image_task = asyncio.create_task(self._station.new_image())
    done, _ = await asyncio.wait({self._label_task, self._image_task}, return_when=asyncio.FIRST_COMPLETED)
    # follow the next change of the finished one(s)
    if self._label_task in done:
      self._label_task = None
    if self._image_task in done:
      self._image_task = None
    for task in done:
      task.result()

  def close(self) -> None:
    for task in (self._label_task, self._image_task):
      if task:
        task.cancel()


async def detect_source(song: Song, mpd_client: Any, image_cache: ImageRequestHandler,
                        station_logos: StationLogos) -> Source:
  if not song.is_stream:
    return LocalSongSource(song, mpd_client, image_cache)
  tvh_channel = tvheadend_connector.TvheadendChannel(song.file)
  if await _initialize(tvh_channel, 'TvHeadend', song):
    return TvheadendSource(tvh_channel)
  dab_station = dabserver_connector.DabserverStation(song.file, await station_logos.logo(song.file))
  if await _initialize(dab_station, 'DAB server', song):
    logger.info('new DAB station')
    return DabSource(dab_station)
  # generic web radio stream: use the (ICY) tags provided by MPD
  return IcyStreamSource(song)


async def _initialize(connector: Any, server: str, song: Song) -> bool:
  try:
    return bool(await connector.initialize())
  except SOURCE_ERRORS as exc:
    logger.debug('%s is no source of %s: %s', server, song.file, str(exc))
    return False
