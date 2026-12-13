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

"""The connection to the cast device and the mpdcast receiver app running on it."""

import asyncio
import enum
import logging
import time
from typing import Any, Callable

import aiohttp
import pychromecast
import zeroconf
from yarl import URL

from .cast_data import CastData
from .local_media_player import APP_LOCAL, LocalMediaPlayerController
from .receiver_channel import ReceiverChannel, ReceiverCommand

logger = logging.getLogger(__name__)

# pychromecast retries to connect every few seconds, so a disconnect can take that long
CAST_DISCONNECT_TIMEOUT = 15
# maximum time to wait for the cast device to load the stream
CAST_LOAD_TIMEOUT = 30
# maximum time to wait for the status of the cast device, before reconnecting
CAST_READY_TIMEOUT = 10
# maximum time to wait for the MPD http stream to deliver data before loading it on the cast device
STREAM_START_TIMEOUT = 30


class LostReason(enum.Enum):
  # the cast device got lost (eg shut down, nightly reboot, network problem)
  DEVICE_LOST = 'device lost'
  # the cast device is connected, but does not report its status: the connection gets re-established
  NO_STATUS = 'no status'


async def wait_for_stream(url: URL) -> bool:
  """
  Waits until the MPD http stream delivers data. MPD opens the httpd output only when the audio data
  is available. For radio streams (eg DAB+), this can take several seconds after MPD reports 'play'.
  Loading the stream on the cast device before fails (and is not retried by the cast device).
  """
  loop = asyncio.get_running_loop()
  deadline = loop.time() + STREAM_START_TIMEOUT
  async with aiohttp.ClientSession() as session:
    while loop.time() < deadline:
      try:
        timeout = aiohttp.ClientTimeout(total = max(1.0, deadline - loop.time()))
        async with session.get(url, timeout = timeout) as response:
          if response.status == 200 and await response.content.readany():
            return True
      except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        pass
      await asyncio.sleep(0.5)
  logger.warning('MPD stream %s did not deliver data within %s seconds', url, STREAM_START_TIMEOUT)
  return False


class CastDevice(pychromecast.controllers.receiver.CastStatusListener,
                 pychromecast.socket_client.ConnectionStatusListener,
                 pychromecast.controllers.media.MediaStatusListener):
  """
  The cast device: loads the MPD stream in the mpdcast receiver app and sends the song details.
  The listener methods are called by pychromecast from its thread, they only notify the event loop.
  """

  def __init__(self, receiver_url: URL, on_command: Callable[[ReceiverCommand], None],
               on_app_closed: Callable[[], None]) -> None:
    self.receiver_url = receiver_url
    self._on_command    = on_command
    self._on_app_closed = on_app_closed
    self.chromecast: pychromecast.Chromecast | None = None
    self.controller: LocalMediaPlayerController | None = None
    self.channel:    ReceiverChannel | None = None
    self._zconf:     zeroconf.Zeroconf | None = None
    self._loop:      asyncio.AbstractEventLoop | None = None
    self._media_session_id: int | None = None
    self._media_event = asyncio.Event()
    # set when the connection to the cast device is lost (or has to be re-established)
    self.lost = asyncio.Event()
    self.lost_reason: LostReason | None = None
    # serializes loading the stream
    self.load_lock = asyncio.Lock()
    # stream type of the loaded stream (STREAM_TYPE_LIVE / STREAM_TYPE_BUFFERED), None if none is loaded
    self.stream_type: str | None = None
    # song details last sent, used when reloading the stream
    self.sent_cast_data: CastData | None = None

  @property
  def connected(self) -> bool:
    return self.chromecast is not None and self.controller is not None

  async def connect(self, cast_info: Any) -> None:
    """Connects to the found cast device and registers the controllers of the receiver app."""
    self._loop = asyncio.get_running_loop()
    if not self._zconf:
      self._zconf = zeroconf.Zeroconf()
    chromecast = await self._loop.run_in_executor(None, pychromecast.get_chromecast_from_cast_info,
                                                  cast_info, self._zconf)
    self.chromecast = chromecast
    # without status, the connection gets re-established when casting (see ready)
    await self._loop.run_in_executor(None, chromecast.wait, CAST_READY_TIMEOUT)
    if chromecast.status_event.is_set() and chromecast.app_id != pychromecast.IDLE_APP_ID:
      chromecast.quit_app()
      await asyncio.sleep(0.5)
    self.controller = LocalMediaPlayerController(self.receiver_url)
    self.channel    = ReceiverChannel(self._on_command)
    self.lost.clear()
    self.lost_reason = None
    chromecast.register_handler(self.controller)   # media namespace of the receiver app
    chromecast.register_handler(self.channel)      # commands of the cast receiver / MPD state
    chromecast.register_connection_listener(self)  # new_connection_status: lost connection
    self.controller.register_status_listener(self) # new_media_status: loaded stream
    chromecast.register_status_listener(self)      # new_cast_status: app closed

  async def disconnect(self) -> None:
    chromecast = self.chromecast
    self.chromecast = None
    self.controller = None
    self.channel    = None
    self.stream_type = None
    self.sent_cast_data = None
    if chromecast:
      # Stop the reconnection attempts of pychromecast. Otherwise the orphaned
      # connection would reconnect later on and report its status changes to us.
      try:
        await asyncio.get_running_loop().run_in_executor(None, chromecast.disconnect, CAST_DISCONNECT_TIMEOUT)
      except TimeoutError:
        logger.warning('Timeout while disconnecting from the cast device')

  async def ready(self) -> bool:
    """
    Waits until the cast device reported its status (pychromecast needs it to communicate).
    If it does not within CAST_READY_TIMEOUT, the connection is considered as lost and gets re-established.
    """
    chromecast = self.chromecast
    if not chromecast:
      return False
    if not chromecast.status_event.is_set():
      # chromecast.wait blocks, so do not block the event loop
      await asyncio.get_running_loop().run_in_executor(None, chromecast.wait, CAST_READY_TIMEOUT)
    if chromecast.status_event.is_set():
      return True
    logger.warning('No status from the cast device within %s seconds. Reconnecting.', CAST_READY_TIMEOUT)
    self._set_lost(LostReason.NO_STATUS)
    return False

  def _set_lost(self, reason: LostReason) -> None:
    if not self.lost.is_set():
      self.lost_reason = reason
      self.lost.set()

  async def load(self, url: URL, stream_type: str, cast_data: CastData | None, reload: bool) -> bool:
    """
    Loads the stream in the receiver app, starting the app unless reload. Returns whether the cast device
    loaded it. The song details are shown while loading (takes several seconds), title only without.
    Callers hold load_lock.
    """
    if not self.connected:
      return False
    assert self.controller
    if reload:
      logger.info('Reloading the stream on the cast device')
    else:
      await self.controller.update_local_receiver_path()
    args: dict[str, Any] = {'content_type': 'audio/mpga', 'stream_type': stream_type}
    if cast_data:
      args['metadata'] = self.controller.build_music_track_media_metadata(
        cast_data.title, cast_data.artist, cast_data.image_url)
    else:
      args['title'] = 'Streaming MPD'
    if not await self.ready():
      return False
    start_time = time.monotonic()
    await wait_for_stream(url)
    stream_time = time.monotonic()
    previous_session_id = self.expect_new_media_session()
    self.controller.play_media(str(url), **args)
    if not await self.wait_for_new_media_session(previous_session_id):
      logger.warning('Timeout while waiting for the cast device to load the stream')
      return False
    logger.info('Stream loaded on the cast device: waited %.1f s for the MPD stream, loading took %.1f s',
                stream_time - start_time, time.monotonic() - stream_time)
    self.stream_type = stream_type
    return True

  def expect_new_media_session(self) -> int | None:
    """Call before loading: returns the current media session, to be passed to wait_for_new_media_session."""
    self._media_event.clear()
    return self._media_session_id

  async def wait_for_new_media_session(self, previous_session_id: int | None) -> bool:
    """Waits until the receiver app loaded the stream (a new media session). False after CAST_LOAD_TIMEOUT."""
    async def new_session() -> None:
      while True:
        await self._media_event.wait()
        self._media_event.clear()
        if self._media_session_id is not None and self._media_session_id != previous_session_id:
          return
    try:
      await asyncio.wait_for(new_session(), CAST_LOAD_TIMEOUT)
      return True
    except TimeoutError:
      return False

  def send_cast_data(self, cast_data: CastData) -> bool:
    if not self.controller:
      return False
    logger.info('update details: title: %s artist: %s image_url: %s progress: %s',
                cast_data.title, cast_data.artist, cast_data.image_url, cast_data.progress)
    self.controller.set_music_track_media_metadata(
      cast_data.title, cast_data.artist, cast_data.image_url,
      cast_data.progress.custom_data() if cast_data.progress else None)
    self.sent_cast_data = cast_data
    return True

  def quit_app(self) -> None:
    """Quits the receiver app. (Only if the cast device reported its status, otherwise its app is unknown.)"""
    self.stream_type = None
    self.sent_cast_data = None
    chromecast = self.chromecast
    if chromecast and chromecast.status_event.is_set() and chromecast.app_id == APP_LOCAL:
      chromecast.quit_app()

  # listeners, called from the pychromecast thread
  def new_media_status(self, status: pychromecast.controllers.media.MediaStatus) -> None:
    if self._loop:
      self._loop.call_soon_threadsafe(self._media_session_changed, status.media_session_id)

  def _media_session_changed(self, session_id: int | None) -> None:
    # Without session (the receiver app was closed: pychromecast erases the media status), the session id
    # is forgotten: a new app instance counts its sessions from 1 again, so its first session might
    # otherwise have the id of the previous one and the load would not be recognized.
    self._media_session_id = session_id
    if session_id:
      self._media_event.set()

  def load_media_failed(self, queue_item_id: int, error_code: int) -> None:
    pass

  def new_cast_status(self, status: pychromecast.controllers.receiver.CastStatus) -> None:
    if status.app_id != APP_LOCAL and self._loop:
      self._loop.call_soon_threadsafe(self._on_app_closed)

  def new_connection_status(self, status: pychromecast.socket_client.ConnectionStatus) -> None:
    # the cast device got shut down or lost its network connection
    if status.status == 'LOST' and self._loop:
      self._loop.call_soon_threadsafe(self._set_lost, LostReason.DEVICE_LOST)
