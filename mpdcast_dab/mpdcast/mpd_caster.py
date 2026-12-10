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
# maximum number of MPD queue entries selectable on touch displays
BROWSE_MAX_ITEMS = 50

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
    self._sent_browse_version: str | None = None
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

  async def _handle_mpd_start_play(self, reload: bool = False) -> bool:
    """
    Start the cast receiver app and let it play the MPD stream.
    With reload, the stream is reloaded in the already running receiver app,
    eg to resume after a pause without playing the outdated stream buffer.
    """
    async with self._load_lock:
      if not (self._cast.chromecast and self._cast.controller):
        return False

      previous_session_id = None
      if reload:
        logger.info('Reloading the stream on the cast device')
        previous_session_id = self._cast.media_status.media_session_id
      else:
        self._cast.controller.update_local_receiver_path()
        # the receiver app gets (re-)started, so it does not know the MPD state yet
        self._sent_receiver_state = None
        self._sent_browse_version = None

      args: dict[str, Any] = {}
      args["content_type"] = "audio/mpga"
      if reload and self._sent_cast_data:
        # keep showing the current song details instead of the generic title
        args["metadata"] = self._cast.controller.build_music_track_media_metadata(
          self._sent_cast_data.title, self._sent_cast_data.artist, self._sent_cast_data.image_url)
      else:
        args["title"] = "Streaming MPD"

      # initiate the cast
      self._cast.chromecast.wait()
      if self._mpd_host in ('localhost', '127.0.0.1'):
        # the cast device cannot resolve localhost, so use our own IP address
        cast_url = self._cast.receiver_url.origin().with_port(self._mpd.config.streaming_port)
      else:
        cast_url = URL.build(scheme = 'http', host = self._mpd_host, port = self._mpd.config.streaming_port)
      self._cast.media_event.clear()
      self._cast.controller.play_media(str(cast_url), **args)
      try:
        await asyncio.wait_for(self._wait_for_new_media_session(previous_session_id), CAST_LOAD_TIMEOUT)
      except TimeoutError:
        logger.warning('Timeout while waiting for the cast device to load the stream')
        return False
      self._cast_active = True
      return True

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
      dab_station = DabserverStation(song_file, self._dab_logo_url(song_file))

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
        self._sent_cast_data = cast_data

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
          await self._update_browse_content(mpd_client_status)

        current_mpd_song = await self._mpd.client.currentsong()
        if self._cast_active and current_mpd_song and current_mpd_song != processed_mpd_song:
          logger.info('current_mpd_song: %s', current_mpd_song)
          await self._handle_mpd_new_song(current_mpd_song)
          processed_mpd_song = current_mpd_song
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
    # the queue version changes with every modification of the MPD queue
    queue_version = mpd_status.get('playlist')
    if queue_version == self._sent_browse_version or not self._cast.channel:
      return
    try:
      queue = await self._mpd.client.playlistinfo(f'0:{BROWSE_MAX_ITEMS}')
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
      items.append(self._create_browse_item(song, image_url))
    if self._cast.channel.send_browse_content('MPD', items):
      logger.info('Browse content: %d entries of the MPD queue', len(items))
      self._sent_browse_version = queue_version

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
  def _create_browse_item(song: dict[str, Any], image_url: str) -> BrowseItem:
    song_file = song.get('file', '')
    is_radio  = song_file.startswith('http')
    title     = song.get('title') or song.get('name') or song_file.rsplit('/', 1)[-1]
    if is_radio:
      subtitle = song.get('name', '') if song.get('name') != title else ''
    else:
      subtitle = ' - '.join(part for part in (song.get('artist'), song.get('album')) if part)
    return BrowseItem(entity    = rc.ENTITY_QUEUE_PREFIX + str(song.get('id')),
                      title     = title,
                      subtitle  = subtitle,
                      image_url = image_url,
                      is_radio  = is_radio)

  def get_routes(self, prefix: str) -> List[web.AbstractRouteDef]:
    self._picons_dir = pathlib.Path(prefix) / PICONS_DIR
    return (self._mpd.image_cache.get_routes()
         + [web.static(CAST_PATH, prefix + '/cast_receiver'),
            web.static(PICONS_PATH, self._picons_dir)])
