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

"""The browse content of the cast receiver: the MPD queue entries, selectable on touch displays."""

import asyncio
import logging
import pathlib
from typing import Any, Protocol

import aiohttp
import mpd.base
from yarl import URL

from . import dabserver_connector, tvheadend_connector
from . import receiver_channel as rc
from .cast_data import DEFAULT_IMAGE
from .imageserver import ImageRequestHandler
from .receiver_channel import BrowseItem
from .song import Song

logger = logging.getLogger(__name__)

BROWSE_TITLE = 'MPD'
# maximum number of MPD queue entries selectable on touch displays (CAF shows at most 30)
BROWSE_MAX_ITEMS = 30
# number of entries before the current one (the rest follows the current one)
BROWSE_ITEMS_BEFORE = 5
# image of radio streams without station logo, relative to the receiver URL
RADIO_IMAGE = '/cast_receiver/res/radio.png'


def window_start(current_pos: int | None, queue_length: int) -> int:
  """First queue position of the browse window: some entries before the current one, the rest after it."""
  if current_pos is None:
    return 0
  start = max(0, current_pos - BROWSE_ITEMS_BEFORE)
  # near the end of the queue, show more entries before the current one instead
  return max(0, min(start, queue_length - BROWSE_MAX_ITEMS))


def create_browse_item(song: Song, image_url: str, is_current: bool = False) -> BrowseItem:
  # without tags (eg radio streams not played yet), use the file name / the last part of the URL
  title = song.title or song.name or song.file_name
  if song.is_stream:
    subtitle = song.name if song.name and song.name != title else ''
  else:
    subtitle = ' - '.join(part for part in (song.artist, song.album) if part)
  return BrowseItem(entity     = rc.ENTITY_QUEUE_PREFIX + str(song.song_id),
                    title      = title,
                    subtitle   = subtitle,
                    image_url  = image_url,
                    is_radio   = song.is_stream,
                    is_current = is_current,
                    duration   = None if song.is_stream else song.duration)


class StationLogos:
  """
  Station logo URLs of radio streams: the DAB station logo of the picons directory, otherwise
  the channel icon of TvHeadend. The lookup is done once per stream URL.
  """

  def __init__(self, receiver_url: URL) -> None:
    self._receiver_url = receiver_url
    # DAB station logos, named <channel>_<station>.png. Depends on the installation prefix
    self.picons_dir = pathlib.Path('/usr/share/mpdcast-dab/picons')
    self._logos: dict[str, str | None] = {}

  def dab_logo(self, song_file: str) -> str | None:
    return dabserver_connector.DabserverStation(song_file).logo_url(self.picons_dir, self._receiver_url)

  async def logo(self, song_file: str) -> str | None:
    if song_file not in self._logos:
      logo_url = self.dab_logo(song_file)
      if not logo_url:
        tvh_channel = tvheadend_connector.TvheadendChannel(song_file)
        try:
          if await tvh_channel.initialize():
            logo_url = await tvh_channel.image_url()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError) as exc:
          logger.debug('No TvHeadend logo for %s: %s', song_file, str(exc))
      self._logos[song_file] = logo_url
    return self._logos[song_file]


class BrowseChannel(Protocol):  # pylint: disable=too-few-public-methods
  def send_browse_content(self, title: str, items: list[BrowseItem]) -> bool: ...


class BrowseContent:
  """Sends a window of the MPD queue around the current entry, when the queue or the current entry changes."""

  def __init__(self, image_cache: ImageRequestHandler, station_logos: StationLogos, receiver_url: URL) -> None:
    self._image_cache   = image_cache
    self._station_logos = station_logos
    self._radio_image   = str(receiver_url.with_path(RADIO_IMAGE))
    # cover image URLs by album (see cover()), None if there is no cover
    self._covers: dict[tuple[str, str], str | None] = {}
    # (queue version, current position) last sent; the queue version changes with every modification
    self._sent_key: tuple[Any, Any] | None = None

  def reset(self) -> None:
    """The receiver app got (re-)started: it needs the browse content again."""
    self._sent_key = None

  async def update(self, mpd_client: Any, channel: BrowseChannel | None, mpd_status: dict[str, Any]) -> None:
    current_pos = mpd_status.get('song')
    key = (mpd_status.get('playlist'), current_pos)
    if key == self._sent_key or not channel:
      return
    start = window_start(int(current_pos) if current_pos is not None else None,
                         int(mpd_status.get('playlistlength', 0)))
    try:
      queue = await mpd_client.playlistinfo(f'{start}:{start + BROWSE_MAX_ITEMS}')
    except mpd.base.CommandError as exc:
      logger.warning('Failed to read the MPD queue: %s', str(exc))
      return
    items = []
    for entry in queue:
      song = Song.from_mpd(entry)
      if not song:
        continue
      if song.is_stream:
        image_url = await self._station_logos.logo(song.file) or self._radio_image
      else:
        image_url = await self.cover(mpd_client, song)
      items.append(create_browse_item(song, image_url, is_current = song.position == current_pos))
    if channel.send_browse_content(BROWSE_TITLE, items):
      logger.info('Browse content: %d entries of the MPD queue, starting at position %d', len(items), start)
      self._sent_key = key

  async def cover(self, mpd_client: Any, song: Song) -> str:
    """
    Cover image URL of a local song (embedded picture, as for the cast metadata).
    Songs of the same album (same directory and album tag) usually share the cover, so it is read
    once per album to keep the number of readpicture calls low. Songs without album tag are read
    individually, as a directory may contain songs of different albums.
    """
    key = (song.directory, song.album) if song.album else (song.file, '')
    if key not in self._covers:
      cover_url = None
      try:
        picture_dict = await mpd_client.readpicture(song.file)
        if picture_dict:
          cover_url = self._image_cache.store_song_picture(song.file, picture_dict)
      except mpd.base.CommandError as exc:
        logger.debug('No cover for %s: %s', song.file, str(exc))
      self._covers[key] = cover_url
    return self._covers[key] or DEFAULT_IMAGE
