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

"""MPD http server stream to google cast sync module."""

import asyncio
import pathlib
import re
import time
import urllib.parse
import logging
import dataclasses
from typing import List, Any, Coroutine
import tomllib
import zeroconf
import aiohttp
from aiohttp import web
from yarl import URL
import pychromecast
import mpd.asyncio

from .imageserver import ImageRequestHandler
from .local_media_player import LocalMediaPlayerController, APP_LOCAL
from . import receiver_channel as rc
from .receiver_channel import ReceiverChannel, ReceiverCommand, ReceiverState, BrowseItem
from .cast_finder import CastFinder
from .tvheadend_connector import TvheadendChannel
from .dabserver_connector import DabserverStation, PICONS_PATH

logger = logging.getLogger(__name__)

'''
AudioOutput = typing.TypedDict('AudioOutput', {'type': NotRequired[str], 
              'port': NotRequired[int], 'name': NotRequired[str]})
FullConf = typing.TypedDict('FullConf', {'port': NotRequired[int], 
           'audio_output': NotRequired[list[AudioOutput]]})
'''

CAST_PATH     = '/cast_receiver'
CAST_PAGE     = 'receiver.html'
DEFAULT_IMAGE = 'https://www.musicpd.org/logo.png'
RADIO_IMAGE   = CAST_PATH + '/res/radio.png'
# directory of the DAB station logos, relative to the installation prefix
PICONS_DIR    = 'picons'
# pychromecast retries to connect every few seconds, so a disconnect can take that long
CAST_DISCONNECT_TIMEOUT = 15
# maximum time to wait for the cast device to load the stream
CAST_LOAD_TIMEOUT = 30
# maximum time to wait for the status of the cast device, before reconnecting
CAST_READY_TIMEOUT = 10
# maximum time to wait for the MPD http stream to deliver data before loading it on the cast device
STREAM_START_TIMEOUT = 30
# time to wait before reconnecting to MPD after a failed connection attempt
MPD_RETRY_DELAY = 10
# maximum number of MPD queue entries selectable on touch displays (CAF shows at most 30)
BROWSE_MAX_ITEMS = 30
# number of entries before the current one, shown on touch displays (the rest follows the current one)
BROWSE_ITEMS_BEFORE = 5
# deviation (in seconds) of the MPD song position from the expected one, which is considered as a seek
SEEK_DETECTION_TOLERANCE = 3
# cast stream types: radio streams are live, songs are seekable (via MPD).
# The touch UI of the cast device (Nest Hub) does not offer seeking within live streams.
STREAM_TYPE_LIVE     = 'LIVE'
STREAM_TYPE_BUFFERED = 'BUFFERED'

class MpdConfig():
  def __init__(self, filename: str) -> None:
    self._filename:      str      = filename
    self._config:        dict[str, Any]
    self.port:           int
    self.streaming_port: int
    self.device_name:    str

  def initialize(self) -> bool:
    try:
      self.load()
      self.read()
      return True
    except (FileNotFoundError, SyntaxError) as error:
      logger.warning('Failed to read MPD Cast configuration. Disabling.')
      logger.warning(str(error))
      return False

  def load(self) -> None:
    logger.info('Loading config from %s', self._filename)
    with open(self._filename, 'r', encoding='utf-8') as cfg_file:
      config_string = cfg_file.read()
      # convert curly brace groups to toml arrays
      config_string = re.sub(r"(?:^|\n)([^\s#]*?)\s*{(.*?)}", r"\n[[\1]]\2\n", config_string, flags=re.S, count=0)
      # separate key and value with equals sign
      config_string = re.sub(r"^\s*(\w+)\s*(.*)$", r"\1 = \2", config_string, flags=re.M, count=0)
      # now the config should adhere to toml spec.
      self._config = tomllib.loads(config_string)

  def read(self) -> None:
    self.port = int(self._config.get("port", "6600"))

    httpd_defined   = False
    httpd_port: Any = None

    if "audio_output" in self._config:
      for audio_output in self._config["audio_output"]:
        if 'type' in audio_output and audio_output['type'] == 'httpd':
          httpd_defined = True
          if 'port' in audio_output:
            httpd_port = audio_output['port']
          if 'name' in audio_output:
            self.device_name = audio_output['name']

    if not httpd_defined:
      raise SyntaxError('No httpd audio output defined.')
    if httpd_port is None:
      raise SyntaxError('No httpd streaming port defined.')
    if httpd_port.isdigit():
      self.streaming_port = int(httpd_port)
    else:
      raise SyntaxError('Invalid http streaming port defined: ' + httpd_port + '.')
    if not self.device_name:
      raise SyntaxError('No cast device name defined')


@dataclasses.dataclass(frozen=True)
class Progress:
  """Position within the current song or show, shown as progress bar by the cast receiver"""
  elapsed:  float
  duration: float
  # seeking is done by MPD (seekcur), so only songs of MPD (no radio streams) are seekable
  seekable: bool = False

  def custom_data(self) -> dict[str, Any]:
    return {'progress': {'elapsed': self.elapsed, 'duration': self.duration, 'seekable': self.seekable}}


@dataclasses.dataclass
class CastData:
  title:     str = ''
  artist:    str = ''
  image_url: str = ''
  # None: live stream without progress bar
  progress:  Progress | None = None

class MpdCaster(pychromecast.controllers.receiver.CastStatusListener,
                pychromecast.socket_client.ConnectionStatusListener,
                pychromecast.controllers.media.MediaStatusListener):
  """
  This class is reponsible to cast all media
  that is played on the mpd http server stream (defined via handed over config)
  to the chromecast device which is listed in the config

  Casting is activated using cast_forever.
  cast_forever returns as soon as the connection to the mpdclient instance is lost
  """

  @dataclasses.dataclass
  class CastStatus:
    receiver_url: URL
    controller:   LocalMediaPlayerController                 | None = None
    channel:      ReceiverChannel                            | None = None
    chromecast:   pychromecast.Chromecast                    | None = None
    media_status: pychromecast.controllers.media.MediaStatus = pychromecast.controllers.media.MediaStatus()
    media_event:  asyncio.Event     = asyncio.Event()
    zconf:        zeroconf.Zeroconf = zeroconf.Zeroconf()

  @dataclasses.dataclass
  class MpdStatus:
    config:      MpdConfig
    image_cache: ImageRequestHandler
    client:      mpd.asyncio.MPDClient

  @dataclasses.dataclass
  class StreamStatus:
    """The stream loaded on the cast device"""
    # stream type (STREAM_TYPE_LIVE / STREAM_TYPE_BUFFERED), None if no stream is loaded
    type:          str | None   = None
    # MPD song position last sent to the cast receiver: (song id, elapsed, time.monotonic() when sent).
    # Used to detect seeks of other MPD clients. None if the current song is not seekable.
    sent_position: tuple[str, float, float] | None = None
    # True while a seek requested by the cast receiver is processed (no seek detection meanwhile)
    seeking:       bool         = False
    # latest seek position requested by the cast receiver, not yet processed
    seek_target:   float | None = None

  @dataclasses.dataclass
  class UpdateTasks:
    tvh_show:  asyncio.Task | None = None
    dab_label: asyncio.Task | None = None
    dab_image: asyncio.Task | None = None

  def __init__(self, config_filename: str, my_ip: str, port: int, mpd_host: str = 'localhost') -> None:
    self._mpd_host = mpd_host
    self._mpd = self.MpdStatus(MpdConfig(config_filename),
                               ImageRequestHandler(my_ip, port),
                               mpd.asyncio.MPDClient())
    self._updater         = self.UpdateTasks()
    self._cast = self.CastStatus(URL.build(scheme = 'http', host = my_ip,
                                           port = port, path = CAST_PATH + '/' + CAST_PAGE))

    self._dabserver_current_station: DabserverStation | None = None
    self._main_task: asyncio.Task                     | None = None
    self._loop:      asyncio.AbstractEventLoop        | None = None
    # set (from the pychromecast thread) when the connection to the cast device is lost
    self._cast_lost_event: asyncio.Event = asyncio.Event()
    # last known MPD playback state
    self._mpd_is_playing: bool = False
    # MPD playback state at the time the cast device got lost, None if not lost
    self._mpd_playing_when_cast_lost: bool | None = None
    # True while the cast receiver app plays the MPD stream (or is paused)
    self._cast_active: bool = False
    # Do not cast the current MPD playback (until MPD is not playing anymore)
    self._ignore_current_playback: bool = False
    # metadata last sent to the cast receiver, used when reloading the stream
    self._sent_cast_data: CastData | None = None
    # MPD queue version last sent to the cast receiver as browse content
    self._sent_browse_key: tuple[Any, Any] | None = None
    # cover image URLs of the browse items by album (see _get_browse_cover), None if there is no cover
    self._browse_covers: dict[tuple[str, str], str | None] = {}
    # station logo URLs of the radio browse items by stream URL (see _get_browse_logo), None if there is no logo
    self._browse_logos: dict[str, str | None] = {}
    # DAB station logos, named <channel>_<station>.png. Set with the routes (depends on the installation prefix)
    self._picons_dir: pathlib.Path = pathlib.Path('/usr/share/mpdcast-dab') / PICONS_DIR
    # MPD state last sent to the cast receiver
    self._sent_receiver_state: ReceiverState | None = None
    # serializes loading the stream to the cast device
    self._load_lock: asyncio.Lock = asyncio.Lock()
    # running MPD commands, triggered by the cast receiver
    self._command_tasks: set[asyncio.Task] = set()
    self._stream = self.StreamStatus()

  def initialize(self) -> bool:
    return self._mpd.config.initialize()

  async def start(self) -> None:
    self._loop = asyncio.get_running_loop()
    self._main_task = self._loop.create_task(self.run())

  async def run(self) -> None:
    while True:
      try:
        cast_finder = CastFinder(self._mpd.config.device_name)
        # wait until we find the cast device in the network
        await self.waitfor_and_register_castdevice(cast_finder)
      except asyncio.CancelledError:
        cast_finder.cancel()
        raise
      try:
        # run the cast (until chromecast or MPD disconnect)
        await self.cast_until_connection_lost()
      except (OSError, mpd.base.ConnectionError) as exc:
        logger.error('Connection to MPD at %s:%d failed: %s. Retrying in %d seconds.',
                     self._mpd_host, self._mpd.config.port, str(exc) or type(exc).__name__, MPD_RETRY_DELAY)
        self._mpd.client.disconnect()
        await asyncio.sleep(MPD_RETRY_DELAY)
      except asyncio.CancelledError:
        self._mpd.client.stop()
        self._mpd.client.disconnect()
        self._handle_mpd_stop_play()
        raise

  async def stop(self) -> None:
    if self._main_task is not None:
      self._main_task.cancel()
      try:
        await self._main_task
      except asyncio.CancelledError:
        pass
      self._main_task = None

  async def waitfor_and_register_castdevice(self, cast_finder: CastFinder) -> None:
    if not self._cast.chromecast:
      logger.info('Waiting for cast device "%s" to appear on the network', self._mpd.config.device_name)
      cast_device = await cast_finder.find_device()
      if cast_device:
        logger.info('Found cast device "%s" at %s', self._mpd.config.device_name, cast_device.host)
        loop = asyncio.get_running_loop()
        chromecast = await loop.run_in_executor(None,
                                                pychromecast.get_chromecast_from_cast_info,
                                                cast_device,
                                                self._cast.zconf)
        self._cast.chromecast = chromecast
        # without status, the connection gets re-established when casting (see _cast_device_ready)
        await loop.run_in_executor(None, chromecast.wait, CAST_READY_TIMEOUT)
        if chromecast.status_event.is_set() and chromecast.app_id != pychromecast.IDLE_APP_ID:
          chromecast.quit_app()
          await asyncio.sleep(0.5)
        self._cast.controller = LocalMediaPlayerController(self._cast.receiver_url, False)
        self._cast.channel    = ReceiverChannel(self._on_receiver_command)
        self._cast_lost_event.clear()
        self._cast.chromecast.register_handler(self._cast.controller)  # allows Chromecast to use Local Media Player app
        self._cast.chromecast.register_handler(self._cast.channel)     # commands of the cast receiver / MPD state
        self._cast.chromecast.register_connection_listener(self)  # await new_connection_status() => re-initialize
        self._cast.controller.register_status_listener(self)      # await new_media_status() / load_media_failed()
        self._cast.chromecast.register_status_listener(self)      # await new_cast_status() => app closed

  def new_media_status(self, status: pychromecast.controllers.media.MediaStatus) -> None:
    self._cast.media_status = status
    if status.media_session_id:
      self._cast.media_event.set()

  def load_media_failed(self, queue_item_id: int, error_code: int) -> None:
    pass

  @staticmethod
  def _get_stream_type(song_info: dict[str, Any] | None) -> str:
    if song_info and not song_info.get('file', '').startswith('http'):
      return STREAM_TYPE_BUFFERED
    return STREAM_TYPE_LIVE

  async def _handle_mpd_start_play(self, reload: bool = False, if_stream_type_changed: bool = False) -> bool:
    """
    Start the cast receiver app and let it play the MPD stream.
    With reload, the stream is reloaded in the already running receiver app,
    eg to resume after a pause without playing the outdated stream buffer.
    With if_stream_type_changed, the stream is only reloaded if the current MPD entry
    requires another stream type (radio <-> song).
    """
    async with self._load_lock:
      if not (self._cast.chromecast and self._cast.controller):
        return False
      current_mpd_song = await self._mpd.client.currentsong()
      stream_type = self._get_stream_type(current_mpd_song)
      if if_stream_type_changed and stream_type == self._stream.type:
        return True

      previous_session_id = None
      if reload:
        logger.info('Reloading the stream on the cast device')
        previous_session_id = self._cast.media_status.media_session_id
      else:
        self._cast.controller.update_local_receiver_path()
        # the receiver app gets (re-)started, so it does not know the MPD state yet
        self._sent_receiver_state = None
        self._sent_browse_key = None

      args: dict[str, Any] = {}
      args["content_type"] = "audio/mpga"
      # Radio streams are live. Songs are loaded as buffered stream: the stream itself is endless
      # and not seekable, but the receiver forwards seeks within the song to MPD.
      args["stream_type"]  = stream_type
      # Show the song details already while the cast device loads the stream (takes several seconds).
      # The full details (eg progress, DAB labels) follow once the stream is loaded.
      load_data = self._sent_cast_data if reload else await self._get_load_cast_data(current_mpd_song)
      if load_data:
        args["metadata"] = self._cast.controller.build_music_track_media_metadata(
          load_data.title, load_data.artist, load_data.image_url)
      else:
        args["title"] = "Streaming MPD"

      # initiate the cast
      if not await self._cast_device_ready():
        return False
      if self._mpd_host in ('localhost', '127.0.0.1'):
        # the cast device cannot resolve localhost, so use our own IP address
        cast_url = self._cast.receiver_url.origin().with_port(self._mpd.config.streaming_port)
      else:
        cast_url = URL.build(scheme = 'http', host = self._mpd_host, port = self._mpd.config.streaming_port)
      start_time = time.monotonic()
      await self._wait_for_stream(cast_url)
      stream_time = time.monotonic()
      self._cast.media_event.clear()
      self._cast.controller.play_media(str(cast_url), **args)
      try:
        await asyncio.wait_for(self._wait_for_new_media_session(previous_session_id), CAST_LOAD_TIMEOUT)
      except TimeoutError:
        logger.warning('Timeout while waiting for the cast device to load the stream')
        return False
      logger.info('Stream loaded on the cast device: waited %.1f s for the MPD stream, loading took %.1f s',
                  stream_time - start_time, time.monotonic() - stream_time)
      self._cast_active = True
      self._stream.type = stream_type
      return True

  async def _cast_device_ready(self) -> bool:
    """
    Waits until the cast device reported its status (pychromecast needs it to communicate).
    If it does not within CAST_READY_TIMEOUT, the connection is considered as lost and gets
    re-established. A running MPD playback is then cast again.
    """
    chromecast = self._cast.chromecast
    if not chromecast:
      return False
    if not chromecast.status_event.is_set():
      # chromecast.wait blocks, so do not block the event loop
      await asyncio.get_running_loop().run_in_executor(None, chromecast.wait, CAST_READY_TIMEOUT)
    if chromecast.status_event.is_set():
      return True
    logger.warning('No status from the cast device within %d seconds. Reconnecting.', CAST_READY_TIMEOUT)
    # not a loss of the cast device (eg after nightly reboot): continue a running playback after reconnecting
    self._mpd_playing_when_cast_lost = False
    self._cast_lost_event.set()
    return False

  async def _get_load_cast_data(self, song_info: dict[str, Any] | None) -> CastData | None:
    """Basic song details for the initial load of the stream: title, artist and cover / station logo."""
    if not song_info:
      return None
    cast_data = CastData(image_url = DEFAULT_IMAGE)
    song_file = song_info.get('file', '')
    try:
      if song_file.startswith('http'):
        self._fill_stream_cast_data(cast_data, song_info)
        cast_data.image_url = (await self._get_browse_logo(song_file)
                               or str(self._cast.receiver_url.with_path(RADIO_IMAGE)))
      else:
        await self._fill_cast_data(cast_data, song_info)
    except mpd.base.CommandError as exc:
      logger.warning('Failed to read the song details: %s', str(exc))
      return None
    return cast_data

  @staticmethod
  async def _wait_for_stream(url: URL) -> bool:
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
    logger.warning('MPD stream %s did not deliver data within %d seconds', url, STREAM_START_TIMEOUT)
    return False

  async def _wait_for_new_media_session(self, previous_session_id: int | None) -> None:
    while True:
      await self._cast.media_event.wait()
      self._cast.media_event.clear()
      session_id = self._cast.media_status.media_session_id
      if session_id is not None and session_id != previous_session_id:
        return

  def _handle_mpd_stop_play(self) -> None:
    # reset before quitting the app, so that new_cast_status does not consider it as closed externally
    self._cast_active = False
    self._sent_cast_data = None
    self._stream.sent_position = None
    self._stream.type          = None
    self._stop_update_tasks()
    chromecast = self._cast.chromecast
    # (only if the cast device reported its status, otherwise the app state is unknown)
    if chromecast and chromecast.status_event.is_set() and chromecast.status.app_id == APP_LOCAL:
      chromecast.quit_app()

  async def _handle_mpd_new_song_delayed(self, song_info: dict[str, Any], delay: int) -> None:
    await asyncio.sleep(delay)
    await self._handle_mpd_new_song(song_info, True)

  async def _check_new_dab_label(self, song_info: dict[str, Any]) -> None:
    assert self._dabserver_current_station
    while True:
      await self._dabserver_current_station.new_label()
      await self._handle_mpd_new_song(song_info, True)

  async def _check_new_dab_image(self, song_info: dict[str, Any]) -> None:
    assert self._dabserver_current_station
    while True:
      await self._dabserver_current_station.new_image()
      await self._handle_mpd_new_song(song_info, True)

  def _stop_update_tasks(self) -> None:
    if self._updater.tvh_show:
      self._updater.tvh_show.cancel()
      self._updater.tvh_show = None
    if self._updater.dab_label:
      self._updater.dab_label.cancel()
      self._updater.dab_label = None
    if self._updater.dab_image:
      self._updater.dab_image.cancel()
      self._updater.dab_image = None
    if self._dabserver_current_station:
      self._dabserver_current_station = None

  async def _handle_mpd_new_song(self, song_info: dict[str, Any], dynamic_update: bool = False) -> None:
    if not dynamic_update:
      self._stop_update_tasks()

    song_file = song_info['file']
    cast_data = CastData(image_url = DEFAULT_IMAGE)

    if song_file.startswith('http'):
      tvh_channel = TvheadendChannel(song_file)
      dab_station = DabserverStation(song_file, self._dab_logo_url(song_file))

      if self._dabserver_current_station:
        # Label or image update of a DAB station
        self._dabserver_current_station.fill_cast_data(cast_data)
      elif await tvh_channel.initialize():
        # new TvHeadend URL or EPG update
        await tvh_channel.fill_cast_data(cast_data)
        show_progress = tvh_channel.get_show_progress()
        if show_progress:
          cast_data.progress = Progress(*show_progress)
        remaining_time = tvh_channel.get_remaining_show_time()
        if remaining_time:
          tvh_coro = self._handle_mpd_new_song_delayed(song_info, remaining_time + 10)
          self._updater.tvh_show = asyncio.create_task(tvh_coro)
      elif await dab_station.initialize():
        logger.info('new DAB station')
        # New DAB station
        dab_station.fill_cast_data(cast_data)
        self._dabserver_current_station = dab_station
        # Create tasks which will update the image and song details
        self._updater.dab_label = asyncio.create_task(self._check_new_dab_label(song_info))
        self._updater.dab_image = asyncio.create_task(self._check_new_dab_image(song_info))
      else:
        # Generic web radio stream: use the (ICY) tags provided by MPD
        self._fill_stream_cast_data(cast_data, song_info)
    else:
      try:
        await self._fill_cast_data(cast_data, song_info)
      except mpd.base.CommandError as exc:
        logger.exception('Received exception from MPD')
        logger.exception(str(exc))

    if await self._cast_device_ready():
      self._send_cast_data(cast_data, song_info)

  def _send_cast_data(self, cast_data: CastData, song_info: dict[str, Any]) -> None:
    if self._cast.chromecast:
      logger.info('update details: title: %s artist: %s image_url: %s progress: %s',
                  cast_data.title, cast_data.artist, cast_data.image_url, cast_data.progress)
      if self._cast.controller:
        self._cast.controller.set_music_track_media_metadata(
          cast_data.title, cast_data.artist, cast_data.image_url,
          cast_data.progress.custom_data() if cast_data.progress else None)
        self._sent_cast_data = cast_data
        if cast_data.progress and cast_data.progress.seekable:
          self._stream.sent_position = (str(song_info.get('id')), cast_data.progress.elapsed, time.monotonic())
        else:
          self._stream.sent_position = None

  @staticmethod
  def _fill_stream_cast_data(cast_data: CastData, song_info: dict[str, Any]) -> None:
    # MPD reports the ICY StreamTitle as 'title' and the ICY station name as 'name'
    station_name = song_info.get('name', '')
    stream_title = song_info.get('title', '')
    if stream_title and stream_title != station_name:
      cast_data.title  = stream_title
      cast_data.artist = station_name
    else:
      cast_data.title  = station_name or stream_title

  async def _fill_cast_data(self, cast_data: CastData, song_info: dict[str, Any]) -> None:
    song_file = song_info['file']
    if 'title' in song_info:
      cast_data.title = song_info['title']
    elif 'name' in song_info:
      cast_data.title = song_info['name']
    else:
      cast_data.title = ''

    if 'artist' in song_info:
      cast_data.artist = song_info['artist']
      picture_dict = await self._mpd.client.readpicture(song_file)
      if picture_dict:
        cast_data.image_url = self._mpd.image_cache.store_song_picture(song_file, picture_dict)

    cast_data.progress = self._get_song_progress(await self._mpd.client.status())

  @staticmethod
  def _get_song_progress(mpd_status: dict[str, Any]) -> Progress | None:
    try:
      elapsed  = float(mpd_status['elapsed'])
      duration = float(mpd_status['duration'])
    except (KeyError, ValueError):
      return None
    if duration <= 0:
      return None
    return Progress(elapsed, duration, seekable = True)

  def _song_position_jumped(self, mpd_status: dict[str, Any]) -> bool:
    """Detects a seek within the current song, eg by another MPD client."""
    if self._stream.seeking or not self._stream.sent_position or mpd_status.get('state') != 'play':
      return False
    song_id, elapsed, sent_time = self._stream.sent_position
    if mpd_status.get('songid') != song_id or 'elapsed' not in mpd_status:
      return False
    expected = elapsed + time.monotonic() - sent_time
    return abs(float(mpd_status['elapsed']) - expected) > SEEK_DETECTION_TOLERANCE

  def new_cast_status(self, status: pychromecast.controllers.receiver.CastStatus) -> None:
    # Called from the pychromecast thread, so only notify the event loop.
    if status.app_id != APP_LOCAL and self._loop:
      self._loop.call_soon_threadsafe(self._handle_cast_app_closed)

  def _handle_cast_app_closed(self) -> None:
    # The receiver app was closed on the cast device (eg stop casting via Google Home app,
    # another app was started or idle timeout after a long pause): stop MPD as well.
    if not self._cast_active:
      return
    logger.info('Cast receiver app got closed on the cast device. Stopping MPD.')
    self._cast_active = False
    self._stop_update_tasks()
    # Make sure the app does not get started again before MPD processed the stop
    self._ignore_current_playback = True
    self._start_command_task(self._mpd_stop())

  async def _mpd_stop(self) -> None:
    try:
      await self._mpd.client.stop()
    except (mpd.base.CommandError, mpd.base.ConnectionError) as exc:
      logger.warning('Failed to stop MPD: %s', str(exc))

  def new_connection_status(self, status: pychromecast.socket_client.ConnectionStatus) -> None:
    # Handle when the chromecast device gets shut down or loses network connection.
    # Called from the pychromecast thread, so only notify the event loop.
    if status.status == 'LOST' and self._loop:
      self._loop.call_soon_threadsafe(self._cast_lost_event.set)

  async def _handle_cast_lost(self) -> None:
    logger.warning('Connection to cast device lost')
    self._cast_lost_event.clear()
    if self._mpd_playing_when_cast_lost is None:
      # (already set by _cast_device_ready if the playback shall continue)
      self._mpd_playing_when_cast_lost = self._mpd_is_playing
    # Disable internal update events
    self._stop_update_tasks()
    chromecast = self._cast.chromecast
    self._cast_active     = False
    self._cast.controller = None
    self._cast.channel    = None
    self._cast.chromecast = None
    if chromecast:
      # Stop the reconnection attempts of pychromecast. Otherwise the orphaned
      # connection would reconnect later on and report its status changes to us.
      try:
        await asyncio.get_running_loop().run_in_executor(None, chromecast.disconnect, CAST_DISCONNECT_TIMEOUT)
      except TimeoutError:
        logger.warning('Timeout while disconnecting from the cast device')

  async def cast_until_connection_lost(self) -> None:
    if not self._mpd.client.connected:
      await self._mpd.client.connect(self._mpd_host, self._mpd.config.port)

    initial_mpd_status = await self._mpd.client.status()
    self._mpd_is_playing = bool(initial_mpd_status['state'] == 'play')
    # avoid spontaneous playback when chromecast becomes available, eg after nightly reboot:
    # Ignore a playback which was already active when the chromecast got lost (or at startup).
    # A playback which was started while the chromecast was unavailable is cast right away.
    self._ignore_current_playback = self._mpd_is_playing and self._mpd_playing_when_cast_lost is not False
    self._mpd_playing_when_cast_lost = None

    # Wait for MPD events and for a connection loss of the cast device in parallel,
    # so that a lost cast device is rediscovered right away and not only on the next MPD event.
    mpd_task  = asyncio.create_task(self._process_mpd_events())
    lost_task = asyncio.create_task(self._cast_lost_event.wait())
    try:
      done, _ = await asyncio.wait({mpd_task, lost_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
      mpd_task.cancel()
      lost_task.cancel()
      await asyncio.gather(mpd_task, lost_task, return_exceptions=True)

    if lost_task in done:
      await self._handle_cast_lost()
    if mpd_task in done:
      # re-raise unexpected exceptions
      mpd_task.result()

  async def _process_mpd_events(self) -> None:
    self._cast_active  = False
    processed_mpd_song = ''
    previous_state     = ''

    try:
      async for _ in self._mpd.client.idle():
        mpd_client_status = await self._mpd.client.status()
        mpd_state = mpd_client_status['state']   # play, pause or stop
        self._mpd_is_playing = bool(mpd_state == 'play')

        # continue to ignore playback if we ignored until now and MPD is still playing
        self._ignore_current_playback = bool(self._ignore_current_playback and self._mpd_is_playing)
        if self._ignore_current_playback:
          # Dont process
          continue

        if not self._cast_active:
          if mpd_state == 'play':
            await self._handle_mpd_start_play()
            processed_mpd_song = ''
        elif mpd_state == 'stop':
          self._handle_mpd_stop_play()
          processed_mpd_song = ''
        elif mpd_state == 'play' and previous_state == 'pause':
          # resume after pause: reload the stream instead of playing the outdated buffer
          await self._handle_mpd_start_play(reload = True)
          # the reload created a new queue item, which needs the metadata again
          processed_mpd_song = ''
        # pause: the cast receiver gets paused via the receiver state
        previous_state = mpd_state

        if self._cast_active:
          self._update_receiver_state(mpd_client_status)

        current_mpd_song = await self._mpd.client.currentsong()
        if (self._cast_active and mpd_state == 'play' and current_mpd_song
            and self._get_stream_type(current_mpd_song) != self._stream.type):
          # switch between radio and song: reload with the matching stream type
          await self._handle_mpd_start_play(reload = True, if_stream_type_changed = True)
          processed_mpd_song = ''
        if self._cast_active and current_mpd_song and current_mpd_song != processed_mpd_song:
          logger.info('current_mpd_song: %s', current_mpd_song)
          await self._handle_mpd_new_song(current_mpd_song)
          processed_mpd_song = current_mpd_song
        elif self._cast_active and current_mpd_song and self._song_position_jumped(mpd_client_status):
          logger.info('Song position changed to %s', mpd_client_status.get('elapsed'))
          await self._handle_mpd_new_song(current_mpd_song)

        if self._cast_active:
          # Only after the song details: building the browse content reads the covers
          # of all albums in the MPD queue, which takes several seconds on a new queue.
          await self._update_browse_content(mpd_client_status)
    except mpd.base.ConnectionError:
      # Connection to MPD lost
      self._handle_mpd_stop_play()

  def _on_receiver_command(self, command: ReceiverCommand) -> None:
    # Called from the pychromecast thread, so only notify the event loop.
    if self._loop:
      self._loop.call_soon_threadsafe(self._start_command_task, self._execute_receiver_command(command))

  def _start_command_task(self, coro: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(coro)
    self._command_tasks.add(task)
    task.add_done_callback(self._command_tasks.discard)

  async def _execute_receiver_command(self, command: ReceiverCommand) -> None:
    if not (self._mpd.client.connected and self._cast_active):
      return
    logger.info('Command from cast device: %s %s', command.command, command.repeat_mode or '')
    client = self._mpd.client
    try:
      if command.command == rc.COMMAND_NEXT:
        await client.next()
      elif command.command == rc.COMMAND_PREVIOUS:
        await client.previous()
      elif command.command == rc.COMMAND_PAUSE:
        await client.pause(1)
      elif command.command == rc.COMMAND_STOP:
        await client.stop()
      elif command.command == rc.COMMAND_PLAY:
        await self._execute_play_command()
      elif command.command == rc.COMMAND_SHUFFLE:
        shuffle = command.shuffle
        if shuffle is None:
          # toggle
          shuffle = (await client.status()).get('random') != '1'
        await client.random(1 if shuffle else 0)
      elif command.command == rc.COMMAND_REPEAT:
        await self._set_mpd_repeat_mode(command.repeat_mode)
      elif command.command == rc.COMMAND_SELECT and command.entity:
        await self._execute_select_command(command)
      elif command.command == rc.COMMAND_SEEK and command.position is not None:
        await self._execute_seek_command(command.position)
    except (mpd.base.CommandError, mpd.base.ConnectionError, ValueError) as exc:
      logger.warning('Failed to execute command %s: %s', command.command, str(exc))
    # The resulting MPD changes are reported via idle and processed in _process_mpd_events

  async def _execute_play_command(self) -> None:
    mpd_state = (await self._mpd.client.status())['state']
    if mpd_state == 'pause':
      # resuming triggers the reload of the stream in _process_mpd_events
      await self._mpd.client.pause(0)
    elif mpd_state == 'stop':
      await self._mpd.client.play()
    else:
      # MPD is already playing (eg it did not follow a pause request): just resume the receiver
      await self._handle_mpd_start_play(reload = True)
      current_mpd_song = await self._mpd.client.currentsong()
      if current_mpd_song:
        await self._handle_mpd_new_song(current_mpd_song)

  async def _execute_seek_command(self, position: float) -> None:
    """
    Seeks are processed one after another, only the latest requested position counts:
    reloading the stream takes several seconds, during which further seeks may arrive (eg dragging).
    """
    self._stream.seek_target = position
    if self._stream.seeking:
      # the running seek picks up the new position
      return
    self._stream.seeking = True
    try:
      while self._stream.seek_target is not None:
        target, self._stream.seek_target = self._stream.seek_target, None
        current_mpd_song = await self._mpd.client.currentsong()
        if not current_mpd_song or current_mpd_song.get('file', '').startswith('http'):
          # radio streams are not seekable
          continue
        logger.info('Seeking to %.1f s', target)
        await self._mpd.client.seekcur(f'{target:.1f}')
        if self._newer_seek_requested():
          # a newer position was requested meanwhile
          continue
        if (await self._mpd.client.status())['state'] == 'play':
          # reload the stream, otherwise the buffer of the old position would be played first
          await self._handle_mpd_start_play(reload = True)
        # (when paused, the stream gets reloaded on resume)
        if not self._newer_seek_requested():
          await self._handle_mpd_new_song(await self._mpd.client.currentsong() or current_mpd_song)
    finally:
      self._stream.seeking     = False
      self._stream.seek_target = None

  def _newer_seek_requested(self) -> bool:
    # (a method, as the position may be changed by another command while awaiting)
    return self._stream.seek_target is not None

  async def _execute_select_command(self, command: ReceiverCommand) -> None:
    """
    A browse entry got selected on the cast device. The receiver waits with (re)loading the stream
    until MPD switched to the selected entry, so that the end of the previous song is not played.
    """
    assert command.entity
    song_id = int(command.entity.removeprefix(rc.ENTITY_QUEUE_PREFIX))
    async with self._load_lock:
      previous_session_id = self._cast.media_status.media_session_id
      self._cast.media_event.clear()
      try:
        await self._mpd.client.playid(song_id)
      finally:
        # let the receiver load the stream in any case, otherwise it waits until its timeout
        if self._cast.channel and command.selection_id is not None:
          self._cast.channel.send_selected(command.selection_id)
      try:
        await asyncio.wait_for(self._wait_for_new_media_session(previous_session_id), CAST_LOAD_TIMEOUT)
      except TimeoutError:
        logger.warning('Timeout while waiting for the cast device to load the selected entry')
      # the receiver loads the selected entry with the matching stream type
      self._stream.type = self._get_stream_type(await self._mpd.client.currentsong())
    # Send the full details to the new queue item, also if the selected song was already playing
    # (no song change reported by MPD then).
    current_mpd_song = await self._mpd.client.currentsong()
    if current_mpd_song:
      await self._handle_mpd_new_song(current_mpd_song)

  async def _set_mpd_repeat_mode(self, repeat_mode: str | None) -> None:
    client = self._mpd.client
    if repeat_mode == rc.REPEAT_OFF:
      await client.repeat(0)
      await client.single(0)
    elif repeat_mode == rc.REPEAT_ALL:
      await client.repeat(1)
      await client.single(0)
    elif repeat_mode == rc.REPEAT_SINGLE:
      await client.repeat(1)
      await client.single(1)
    elif repeat_mode == rc.REPEAT_ALL_AND_SHUFFLE:
      await client.repeat(1)
      await client.single(0)
      await client.random(1)

  @staticmethod
  def _get_receiver_state(mpd_status: dict[str, Any]) -> ReceiverState:
    repeat = mpd_status.get('repeat') == '1'
    random = mpd_status.get('random') == '1'
    single = mpd_status.get('single') == '1'
    song   = mpd_status.get('song')

    # random is reported separately as shuffle
    if repeat and single:
      repeat_mode = rc.REPEAT_SINGLE
    elif repeat:
      repeat_mode = rc.REPEAT_ALL
    else:
      repeat_mode = rc.REPEAT_OFF

    return ReceiverState(has_next     = 'nextsong' in mpd_status,
                         has_previous = song is not None and (int(song) > 0 or repeat or random),
                         paused       = mpd_status.get('state') == 'pause',
                         shuffle      = random,
                         repeat_mode  = repeat_mode)

  def _update_receiver_state(self, mpd_status: dict[str, Any]) -> None:
    state = self._get_receiver_state(mpd_status)
    if state == self._sent_receiver_state or not self._cast.channel:
      return
    if self._cast.channel.send_state(state):
      logger.info('Receiver state: %s', state)
      self._sent_receiver_state = state

  async def _update_browse_content(self, mpd_status: dict[str, Any]) -> None:
    """
    Sends the selectable MPD queue entries to the cast receiver: a window around the current entry.
    Updated whenever the queue (its version changes with every modification) or the current entry changes.
    """
    current_pos  = mpd_status.get('song')
    browse_key   = (mpd_status.get('playlist'), current_pos)
    if browse_key == self._sent_browse_key or not self._cast.channel:
      return
    start = self._get_browse_start(int(current_pos) if current_pos is not None else None,
                                   int(mpd_status.get('playlistlength', 0)))
    try:
      queue = await self._mpd.client.playlistinfo(f'{start}:{start + BROWSE_MAX_ITEMS}')
    except mpd.base.CommandError as exc:
      logger.warning('Failed to read the MPD queue: %s', str(exc))
      return
    radio_image = str(self._cast.receiver_url.with_path(RADIO_IMAGE))
    items = []
    for song in queue:
      song_file = song.get('file', '')
      if song_file.startswith('http'):
        image_url = await self._get_browse_logo(song_file) or radio_image
      else:
        image_url = await self._get_browse_cover(song)
      items.append(self._create_browse_item(song, image_url, is_current = song.get('pos') == current_pos))
    if self._cast.channel.send_browse_content('MPD', items):
      logger.info('Browse content: %d entries of the MPD queue, starting at position %d', len(items), start)
      self._sent_browse_key = browse_key

  @staticmethod
  def _get_browse_start(current_pos: int | None, queue_length: int) -> int:
    """First queue position of the browse window: some entries before the current one, the rest after it."""
    if current_pos is None:
      return 0
    start = max(0, current_pos - BROWSE_ITEMS_BEFORE)
    # near the end of the queue, show more entries before the current one instead
    return max(0, min(start, queue_length - BROWSE_MAX_ITEMS))

  async def _get_browse_cover(self, song: dict[str, Any]) -> str:
    """
    Cover image URL of a local song (embedded picture, as for the cast metadata).
    Songs of the same album (same directory and album tag) usually share the cover, so it is read
    once per album to keep the number of readpicture calls low. Songs without album tag are read
    individually, as a directory may contain songs of different albums.
    """
    song_file = song.get('file', '')
    directory = song_file.rsplit('/', 1)[0] if '/' in song_file else ''
    album     = song.get('album')
    if isinstance(album, list):
      album = album[0]
    key = (directory, album) if album else (song_file, '')
    if key not in self._browse_covers:
      cover_url = None
      try:
        picture_dict = await self._mpd.client.readpicture(song_file)
        if picture_dict:
          cover_url = self._mpd.image_cache.store_song_picture(song_file, picture_dict)
      except mpd.base.CommandError as exc:
        logger.debug('No cover for %s: %s', song_file, str(exc))
      self._browse_covers[key] = cover_url
    return self._browse_covers[key] or DEFAULT_IMAGE

  def _dab_logo_url(self, song_file: str) -> str | None:
    return DabserverStation(song_file).logo_url(self._picons_dir, self._cast.receiver_url)

  async def _get_browse_logo(self, song_file: str) -> str | None:
    """
    Station logo URL of a radio stream: the DAB station logo of the picons directory,
    otherwise the channel icon of TvHeadend. The lookup is done once per stream URL.
    """
    if song_file not in self._browse_logos:
      logo_url = self._dab_logo_url(song_file)
      if not logo_url:
        tvh_channel = TvheadendChannel(song_file)
        try:
          if await tvh_channel.initialize():
            logo_url = await tvh_channel.image_url()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError) as exc:
          logger.debug('No TvHeadend logo for %s: %s', song_file, str(exc))
      self._browse_logos[song_file] = logo_url
    return self._browse_logos[song_file]

  @staticmethod
  def _create_browse_item(song: dict[str, Any], image_url: str, is_current: bool = False) -> BrowseItem:
    song_file = song.get('file', '')
    is_radio  = song_file.startswith('http')
    # without tags (eg radio streams not played yet), use the last part of the file name / URL (URL encoded)
    file_name = song_file.rsplit('/', 1)[-1]
    title     = song.get('title') or song.get('name') or (urllib.parse.unquote(file_name) if is_radio else file_name)
    if is_radio:
      subtitle = song.get('name', '') if song.get('name') != title else ''
    else:
      subtitle = ' - '.join(part for part in (song.get('artist'), song.get('album')) if part)
    return BrowseItem(entity     = rc.ENTITY_QUEUE_PREFIX + str(song.get('id')),
                      title      = title,
                      subtitle   = subtitle,
                      image_url  = image_url,
                      is_radio   = is_radio,
                      is_current = is_current,
                      duration   = None if is_radio else MpdCaster._get_song_duration(song))

  @staticmethod
  def _get_song_duration(song: dict[str, Any]) -> float | None:
    try:
      duration = float(song['duration'])
    except (KeyError, ValueError):
      return None
    return duration if duration > 0 else None

  def get_routes(self, prefix: str) -> List[web.AbstractRouteDef]:
    self._picons_dir = pathlib.Path(prefix) / PICONS_DIR
    return (self._mpd.image_cache.get_routes()
         + [web.static(CAST_PATH, prefix + '/cast_receiver'),
            web.static(PICONS_PATH, self._picons_dir)])
