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
import re
import logging
import dataclasses
from typing import List, Any
import tomllib
import zeroconf
from aiohttp import web
from yarl import URL
import pychromecast
import mpd.asyncio

from .imageserver import ImageRequestHandler
from .local_media_player import LocalMediaPlayerController, APP_LOCAL
from .navigation_controller import NavigationController, NAVIGATE_NEXT
from .cast_finder import CastFinder
from .tvheadend_connector import TvheadendChannel
from .dabserver_connector import DabserverStation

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
# pychromecast retries to connect every few seconds, so a disconnect can take that long
CAST_DISCONNECT_TIMEOUT = 15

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


@dataclasses.dataclass
class CastData:
  title:     str = ''
  artist:    str = ''
  image_url: str = ''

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
    navigation:   NavigationController                       | None = None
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
    # navigation state (has_next, has_previous) last sent to the cast receiver
    self._sent_navigation_state: tuple[bool, bool] | None = None
    # running MPD next / previous commands
    self._navigation_tasks: set[asyncio.Task] = set()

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
        self._cast.chromecast = await loop.run_in_executor(None,
                                                           pychromecast.get_chromecast_from_cast_info,
                                                           cast_device,
                                                           self._cast.zconf)
        await loop.run_in_executor(None, self._cast.chromecast.wait)
        if self._cast.chromecast.app_id != pychromecast.IDLE_APP_ID:
          self._cast.chromecast.quit_app()
          await asyncio.sleep(0.5)
        self._cast.controller = LocalMediaPlayerController(self._cast.receiver_url, False)
        self._cast.navigation = NavigationController(self._on_navigation_request)
        self._cast_lost_event.clear()
        self._cast.chromecast.register_handler(self._cast.controller)  # allows Chromecast to use Local Media Player app
        self._cast.chromecast.register_handler(self._cast.navigation)  # next / previous requests of the cast receiver
        self._cast.chromecast.register_connection_listener(self)  # await new_connection_status() => re-initialize
        self._cast.controller.register_status_listener(self)      # await new_media_status() / load_media_failed()
        #self._cast.chromecast.register_status_listener(self)     # await new_cast_status()  => not of interest

  def new_media_status(self, status: pychromecast.controllers.media.MediaStatus) -> None:
    self._cast.media_status = status
    if status.media_session_id:
      self._cast.media_event.set()

  def load_media_failed(self, queue_item_id: int, error_code: int) -> None:
    pass

  async def _handle_mpd_start_play(self) -> bool:
    if not (self._cast.chromecast and self._cast.controller):
      return False

    self._cast.controller.update_local_receiver_path()
    # the receiver app gets (re-)started, so it does not know the navigation state yet
    self._sent_navigation_state = None

    args = {}
    args["content_type"] = "audio/mpga"
    args["title"] = "Streaming MPD"

    # initiate the cast
    self._cast.chromecast.wait()
    if self._mpd_host in ('localhost', '127.0.0.1'):
      # the cast device cannot resolve localhost, so use our own IP address
      cast_url = self._cast.receiver_url.origin().with_port(self._mpd.config.streaming_port)
    else:
      cast_url = URL.build(scheme = 'http', host = self._mpd_host, port = self._mpd.config.streaming_port)
    self._cast.controller.play_media(str(cast_url), **args)
    await self._cast.media_event.wait()
    self._cast.media_event.clear()
    while self._cast.media_status.media_session_id is None:
      await self._cast.media_event.wait()
      self._cast.media_event.clear()
    return True

  def _handle_mpd_stop_play(self) -> None:
    self._stop_update_tasks()
    if self._cast.chromecast and self._cast.chromecast.status.app_id == APP_LOCAL:
      self._cast.chromecast.wait()
      self._cast.chromecast.quit_app()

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
      dab_station = DabserverStation(song_file)

      if self._dabserver_current_station:
        # Label or image update of a DAB station
        self._dabserver_current_station.fill_cast_data(cast_data)
      elif await tvh_channel.initialize():
        # new TvHeadend URL or EPG update
        await tvh_channel.fill_cast_data(cast_data)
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

    if self._cast.chromecast:
      self._cast.chromecast.wait()
      logger.info('update details: title: %s artist: %s image_url: %s',
                  cast_data.title, cast_data.artist, cast_data.image_url)
      if self._cast.controller:
        self._cast.controller.set_music_track_media_metadata(cast_data.title, cast_data.artist, cast_data.image_url)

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

  def new_cast_status(self, status: pychromecast.controllers.receiver.CastStatus) -> None:
    if self._cast.chromecast:
      logger.info ("Chromecast Session ID: %s",  str(self._cast.chromecast.status.session_id))
    if self._cast.controller:
      logger.info ("Controller Session ID: %s", str(self._cast.controller.status.media_session_id))
    logger.info ("Listener Session ID: %s", str(status.session_id))

  def new_connection_status(self, status: pychromecast.socket_client.ConnectionStatus) -> None:
    # Handle when the chromecast device gets shut down or loses network connection.
    # Called from the pychromecast thread, so only notify the event loop.
    if status.status == 'LOST' and self._loop:
      self._loop.call_soon_threadsafe(self._cast_lost_event.set)

  async def _handle_cast_lost(self) -> None:
    logger.warning('Connection to cast device lost')
    self._cast_lost_event.clear()
    self._mpd_playing_when_cast_lost = self._mpd_is_playing
    # Disable internal update events
    self._stop_update_tasks()
    chromecast = self._cast.chromecast
    self._cast.controller = None
    self._cast.navigation = None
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
    ignore_current_playback = self._mpd_is_playing and self._mpd_playing_when_cast_lost is not False
    self._mpd_playing_when_cast_lost = None

    # Wait for MPD events and for a connection loss of the cast device in parallel,
    # so that a lost cast device is rediscovered right away and not only on the next MPD event.
    mpd_task  = asyncio.create_task(self._process_mpd_events(ignore_current_playback))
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

  async def _process_mpd_events(self, ignore_current_playback: bool) -> None:
    cast_is_active      = False
    processed_mpd_song  = ''

    try:
      async for _ in self._mpd.client.idle():
        mpd_client_status = await self._mpd.client.status()
        mpd_is_playing = bool(mpd_client_status['state'] == 'play')
        self._mpd_is_playing = mpd_is_playing

        # continue to ignore playback if we ignored until now and MPD is still playing
        ignore_current_playback = bool(ignore_current_playback and mpd_is_playing)
        if ignore_current_playback:
          # Dont process
          continue

        if not cast_is_active and mpd_is_playing:
          await self._handle_mpd_start_play()
          cast_is_active = True
        elif cast_is_active and not mpd_is_playing:
          self._handle_mpd_stop_play()
          processed_mpd_song = ''
          cast_is_active = False

        if cast_is_active:
          self._update_navigation_state(mpd_client_status)

        current_mpd_song = await self._mpd.client.currentsong()
        if cast_is_active and current_mpd_song and current_mpd_song != processed_mpd_song:
          logger.info('current_mpd_song: %s', current_mpd_song)
          await self._handle_mpd_new_song(current_mpd_song)
          processed_mpd_song = current_mpd_song
    except mpd.base.ConnectionError:
      # Connection to MPD lost
      self._handle_mpd_stop_play()

  def _on_navigation_request(self, direction: str) -> None:
    # Called from the pychromecast thread, so only notify the event loop.
    if self._loop:
      self._loop.call_soon_threadsafe(self._start_navigation, direction)

  def _start_navigation(self, direction: str) -> None:
    task = asyncio.create_task(self._navigate(direction))
    self._navigation_tasks.add(task)
    task.add_done_callback(self._navigation_tasks.discard)

  async def _navigate(self, direction: str) -> None:
    if not (self._mpd.client.connected and self._mpd_is_playing):
      return
    logger.info('Navigation request from cast device: %s', direction)
    try:
      if direction == NAVIGATE_NEXT:
        await self._mpd.client.next()
      else:
        await self._mpd.client.previous()
    except (mpd.base.CommandError, mpd.base.ConnectionError) as exc:
      logger.warning('Failed to navigate MPD playlist: %s', str(exc))
    # The song change is reported by MPD via idle and processed in _process_mpd_events

  @staticmethod
  def _get_navigation_state(mpd_status: dict[str, Any]) -> tuple[bool, bool]:
    has_next = 'nextsong' in mpd_status
    song     = mpd_status.get('song')
    has_previous = song is not None and (int(song) > 0
                                         or mpd_status.get('repeat') == '1'
                                         or mpd_status.get('random') == '1')
    return has_next, has_previous

  def _update_navigation_state(self, mpd_status: dict[str, Any]) -> None:
    state = self._get_navigation_state(mpd_status)
    if state == self._sent_navigation_state or not self._cast.navigation:
      return
    if self._cast.navigation.send_navigation_state(*state):
      logger.info('Navigation state: next: %s previous: %s', *state)
      self._sent_navigation_state = state

  def get_routes(self, prefix: str) -> List[web.AbstractRouteDef]:
    return (self._mpd.image_cache.get_routes()
         + [web.static(CAST_PATH, prefix + '/cast_receiver')])
