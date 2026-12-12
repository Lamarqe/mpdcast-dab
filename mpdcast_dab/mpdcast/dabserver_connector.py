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

"""This module retrieves stream metadata from MpdCasts DAB server."""

from __future__ import annotations
import asyncio
import pathlib
import re
import time
import logging
import typing
import urllib.parse
import aiohttp
import yarl

if typing.TYPE_CHECKING:
  from .cast_data import CastData

logger = logging.getLogger(__name__)

# URL path of the station logos (picons) on the web server of MpdCast
PICONS_PATH = '/picons'
# DAB channel names like 5C or 11D, as in the routes of the DAB server
DAB_CHANNEL = re.compile(r'[0-9]{1,2}[A-Z]')
DAB_IMAGE = 'https://www.worlddab.org/image/content/2054/400x235_DABplus_Logo_Farbe_sRGB.png'

class DabserverStation():
  """
  Connector to interact with Dabserver.
  Handle playlist items like: http://<dab_server>:8080/stream/11D/BAYERN%203
  """

  def __init__(self, song_urlstring: str, logo_url: str | None = None) -> None:
    self.song_url = yarl.URL(song_urlstring)
    self._initialized = False
    # the station logo is shown until the station sends its first slide
    self.image_url = logo_url or DAB_IMAGE
    self.label = ''
    self.channel_name: str
    self.station_name: str

  async def initialize(self) -> bool:
    logger.debug('initializing dab server')
    stream = self._parse_stream_path()

    if stream:
      self.channel_name, self.station_name = stream
      # validate the dab server presence by checking the initial label
      label_path = 'label/current/' + self.channel_name + '/' + self.station_name
      label_url = self.song_url.with_path(label_path)

      try:
        async with aiohttp.ClientSession() as session:
          async with session.get(label_url, timeout=aiohttp.ClientTimeout(total=300)) as label_response:
            # the dab server is reachable, but has no label (yet) for this station
            if label_response.status != 200:
              self.label = ''
            else:
              self.label = await label_response.text()
            self._initialized = True
            return True

      except (aiohttp.ClientError, TimeoutError) as exc:
        # no (reachable) DAB server
        logger.debug('No DAB server at %s: %s', self.song_url.origin(), str(exc) or type(exc).__name__)
        return False
    else:
      return False

  def _parse_stream_path(self) -> tuple[str, str] | None:
    """
    Channel and station name of a stream URL like .../stream/11D/BAYERN%203
    A '/' in the station name (eg 'BAYERN 1 Nby/Opf') may or may not be escaped in the playlist.
    The MPEG-TS stream variant with embedded metadata ends with .ts: .../stream/11D/BAYERN%203.ts
    """
    path_items = self.song_url.parts
    if len(path_items) < 4 or path_items[1] != 'stream' or not DAB_CHANNEL.fullmatch(path_items[2]):
      return None
    return path_items[2], '/'.join(path_items[3:]).removesuffix('.ts')

  def logo_url(self, picons_dir: pathlib.Path, base_url: yarl.URL) -> str | None:
    """
    URL of the station logo, served by MpdCast from the picons directory, if there is one.
    The logo files are named <channel>_<station>.png, a '/' in the station name is stored as '%2F'.
    """
    stream = self._parse_stream_path()
    if not stream:
      return None
    channel_name, station_name = stream
    file_name = channel_name + '_' + station_name.replace('/', '%2F') + '.png'
    if not (picons_dir / file_name).is_file():
      return None
    return str(base_url.with_path(PICONS_PATH + '/' + urllib.parse.quote(file_name), encoded=True))

  def fill_cast_data(self, cast_data: CastData) -> bool:
    if not self._initialized:
      return False
    cast_data.title     = self.station_name
    cast_data.artist    = self.label
    cast_data.image_url = self.image_url
    return True


  async def new_label(self) -> None:
    label_path = 'label/next/' + self.channel_name + '/' + self.station_name
    label_url = self.song_url.with_path(label_path)

    async with aiohttp.ClientSession() as session:
      while True:
        async with session.get(label_url, timeout=None) as label_response:
          if label_response.status != 200:
            await asyncio.sleep(1)
          else:
            self.label = await label_response.text()
            return

  async def new_image(self) -> None:
    image_path = 'image/next/' + self.channel_name + '/' + self.station_name
    image_url = self.song_url.with_path(image_path)

    async with aiohttp.ClientSession() as session:
      while True:
        async with session.get(image_url, timeout=None) as image_response:
          if image_response.status != 200:
            await asyncio.sleep(1)
          else:
            image_path = 'image/current/' + self.channel_name + '/' + self.station_name
            image_url = self.song_url.with_path(image_path).with_query(str(int(time.time())))
            self.image_url = str(image_url)
            return
