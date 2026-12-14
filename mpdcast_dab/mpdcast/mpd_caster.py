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

"""Casts the playback of MPD (its httpd stream) to a cast device, controlled by the MPD state."""

import asyncio
import enum
import logging
import time
from typing import Any, Coroutine, List

import mpd.asyncio
import mpd.base
from aiohttp import web
from yarl import URL

from .browse import RADIO_IMAGE, BrowseContent, StationLogos
from .cast_data import DEFAULT_IMAGE, CastData
from .cast_device import CastDevice, LostReason
from .cast_finder import CastFinder
from .imageserver import ImageRequestHandler
from .metadata import SOURCE_ERRORS, IcyStreamSource, LocalSongSource, Source, detect_source
from .mpd_config import MpdConfig
from .receiver_channel import ReceiverCommand, ReceiverState
from .receiver_commands import CommandHandler, receiver_state
from .song import Song, stream_type_of

logger = logging.getLogger(__name__)

CAST_PATH = '/cast_receiver'
CAST_PAGE = 'receiver.html'
# time to wait before reconnecting to MPD after a failed connection attempt
MPD_RETRY_DELAY = 10
# deviation (in seconds) of the MPD song position from the expected one, which is considered as a seek
SEEK_DETECTION_TOLERANCE = 3


class CastState(enum.Enum):
  # nothing is cast
  IDLE = 'idle'
  # the receiver app plays the MPD stream (or is paused)
  CASTING = 'casting'
  # MPD plays, but this playback is not cast (until MPD does not play anymore)
  IGNORING = 'ignoring'


class MpdCaster:
  """
  Casts the MPD playback to the cast device (named as the httpd output in the MPD configuration):
  starts the receiver app when MPD starts playing, sends the song details, forwards the commands of the
  receiver to MPD, keeps the volumes of MPD and the cast device in sync and quits the app when MPD stops.
  The connections to the cast device and to MPD are re-established when lost.
  """

  def __init__(self, config_filename: str, my_ip: str, port: int, mpd_host: str = 'localhost') -> None:
    self._mpd_host    = mpd_host
    self._config      = MpdConfig(config_filename)
    self._mpd: Any    = mpd.asyncio.MPDClient()
    self._image_cache = ImageRequestHandler(my_ip, port)
    receiver_url = URL.build(scheme = 'http', host = my_ip, port = port, path = CAST_PATH + '/' + CAST_PAGE)
    self._device        = CastDevice(receiver_url, self._on_receiver_command, self._on_app_closed,
                                     self._on_cast_volume_changed)
    self._station_logos = StationLogos()
    self._browse        = BrowseContent(self._image_cache, self._station_logos, receiver_url)
    self._commands      = CommandHandler(self._mpd, self)

    self._state = CastState.IDLE
    # MPD state (play, pause or stop) of the last processed MPD status
    self._mpd_state = ''
    # Whether a running playback gets cast at the start of the next casting cycle. Otherwise it is ignored,
    # to avoid a spontaneous playback when the cast device becomes available again (eg after nightly reboot).
    self._cast_running_playback = False
    # song of the last sent details
    self._processed_song: Song | None = None
    # MPD song position last sent: (song id, elapsed, time.monotonic() when sent), to detect seeks of other
    # MPD clients. None if the current song is not seekable.
    self._sent_position: tuple[str, float, float] | None = None
    self._sent_receiver_state: ReceiverState | None = None
    # MPD volume, known while casting: the cast device volume is forwarded to MPD and vice versa.
    # None if MPD has no volume control (requires mixer_type "null" for the httpd output).
    self._mpd_volume: int | None = None
    # follows the changes of the details of the current song (eg DAB labels, next TvHeadend show)
    self._source_task: asyncio.Task | None = None
    self._command_tasks: set[asyncio.Task] = set()
    self._main_task: asyncio.Task | None = None
    self._loop: asyncio.AbstractEventLoop | None = None
    # number of started casting cycles (each one after (re)connecting the cast device or MPD)
    self.cycles = 0

  def initialize(self) -> bool:
    return self._config.initialize()

  def get_routes(self, prefix: str) -> List[web.AbstractRouteDef]:
    return (self._image_cache.get_routes()
         + [web.static(CAST_PATH, prefix + '/cast_receiver')])

  @property
  def device(self) -> CastDevice:
    return self._device

  # lifecycle

  async def start(self) -> None:
    self._loop = asyncio.get_running_loop()
    self._main_task = self._loop.create_task(self.run())

  async def stop(self) -> None:
    if self._main_task is not None:
      self._main_task.cancel()
      try:
        await self._main_task
      except asyncio.CancelledError:
        pass
      self._main_task = None

  async def run(self) -> None:
    while True:
      if not self._device.connected:
        await self._find_and_connect_device()
      try:
        await self._cast_until_connection_lost()
      except (OSError, mpd.base.ConnectionError) as exc:
        logger.error('Connection to MPD at %s:%d failed: %s. Retrying in %d seconds.',
                     self._mpd_host, self._config.port, str(exc) or type(exc).__name__, MPD_RETRY_DELAY)
        self._mpd.disconnect()
        await asyncio.sleep(MPD_RETRY_DELAY)
      except asyncio.CancelledError:
        await self._stop_mpd()
        self._mpd.disconnect()
        self._stop_casting()
        raise

  async def _find_and_connect_device(self) -> None:
    cast_finder = CastFinder(self._config.device_name)
    logger.info('Waiting for cast device "%s" to appear on the network', self._config.device_name)
    try:
      cast_info = await cast_finder.find_device()
    except asyncio.CancelledError:
      cast_finder.cancel()
      raise
    if cast_info:
      logger.info('Found cast device "%s" at %s', self._config.device_name, cast_info.host)
      await self._device.connect(cast_info)

  async def _cast_until_connection_lost(self) -> None:
    """A casting cycle: processes the MPD changes until the connection to the cast device or MPD is lost."""
    if not self._mpd.connected:
      await self._mpd.connect(self._mpd_host, self._config.port)
    mpd_status = await self._mpd.status()
    playing = mpd_status['state'] == 'play'
    self._state = CastState.IGNORING if playing and not self._cast_running_playback else CastState.IDLE
    self._cast_running_playback = False
    self._mpd_state      = ''
    self._processed_song = None
    self.cycles += 1

    # Wait for MPD changes and for a connection loss of the cast device in parallel,
    # so that a lost cast device is rediscovered right away and not only on the next MPD change.
    mpd_task  = asyncio.create_task(self._process_mpd_changes(mpd_status))
    lost_task = asyncio.create_task(self._device.lost.wait())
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

  async def _process_mpd_changes(self, mpd_status: dict[str, Any]) -> None:
    try:
      # MPD reports changes only: process the current state first
      await self._handle_mpd_status(mpd_status)
      async for changes in self._mpd.idle():
        mpd_status = await self._mpd.status()
        await self._handle_mpd_status(mpd_status)
        if 'mixer' in changes:
          await self._mpd_volume_changed(mpd_status)
    except mpd.base.ConnectionError:
      # connection to MPD lost
      self._stop_casting()

  async def _handle_cast_lost(self) -> None:
    logger.warning('Connection to cast device lost')
    # A playback which was running when the cast device got lost is not cast again (eg after nightly reboot),
    # one which was started meanwhile is. Without status, the connection just gets re-established.
    self._cast_running_playback = (self._device.lost_reason == LostReason.NO_STATUS
                                   or self._mpd_state != 'play')
    self._state = CastState.IDLE
    self._stop_source()
    await self._device.disconnect()

  # MPD changes

  async def _handle_mpd_status(self, mpd_status: dict[str, Any]) -> None:
    mpd_state = mpd_status['state']   # play, pause or stop
    previous_state, self._mpd_state = self._mpd_state, mpd_state

    if self._state == CastState.IGNORING:
      if mpd_state == 'play':
        return
      self._state = CastState.IDLE

    if self._state == CastState.IDLE:
      if mpd_state == 'play':
        await self._load_stream(reload = False)
        self._processed_song = None
      elif mpd_state == 'stop':
        # the receiver app may run without casting: play_media started it, but loading the stream failed
        self._stop_casting()
    elif mpd_state == 'stop':
      self._stop_casting()
    elif mpd_state == 'play' and previous_state == 'pause':
      # resume after pause: reload the stream instead of playing the outdated buffer
      await self.reload_stream()
      # the reload created a new queue item, which needs the details again
      self._processed_song = None
    # pause: the cast receiver gets paused via the receiver state

    if self._state != CastState.CASTING:
      return
    self._update_receiver_state(mpd_status)
    current_song = await self.current_song()
    if mpd_state == 'play' and current_song and current_song.stream_type != self._device.stream_type:
      # switch between radio and song: reload with the matching stream type
      await self._load_stream(reload = True, if_stream_type_changed = True)
      self._processed_song = None
    if current_song and current_song != self._processed_song:
      logger.info('current song: %s', current_song)
      await self.show_song(current_song)
      self._processed_song = current_song
    elif current_song and self._song_position_jumped(mpd_status):
      logger.info('Song position changed to %s', mpd_status.get('elapsed'))
      await self.show_song(current_song)
    # Only after the song details: building the browse content reads the covers
    # of all albums in the MPD queue, which takes several seconds on a new queue.
    await self._browse.update(self._mpd, self._device.channel, mpd_status)

  def _song_position_jumped(self, mpd_status: dict[str, Any]) -> bool:
    """Detects a seek within the current song, eg by another MPD client."""
    if self._commands.seeking or not self._sent_position or mpd_status.get('state') != 'play':
      return False
    song_id, elapsed, sent_time = self._sent_position
    if mpd_status.get('songid') != song_id or 'elapsed' not in mpd_status:
      return False
    expected = elapsed + time.monotonic() - sent_time
    return abs(float(mpd_status['elapsed']) - expected) > SEEK_DETECTION_TOLERANCE

  def _update_receiver_state(self, mpd_status: dict[str, Any]) -> None:
    state = receiver_state(mpd_status)
    channel = self._device.channel
    if state == self._sent_receiver_state or not channel:
      return
    if channel.send_state(state):
      logger.info('Receiver state: %s', state)
      self._sent_receiver_state = state

  # the stream on the cast device

  def _stream_url(self) -> URL:
    if self._mpd_host in ('localhost', '127.0.0.1'):
      # the cast device cannot resolve localhost, so use our own IP address
      return self._device.receiver_url.origin().with_port(self._config.streaming_port)
    return URL.build(scheme = 'http', host = self._mpd_host, port = self._config.streaming_port)

  async def _load_stream(self, reload: bool, if_stream_type_changed: bool = False) -> bool:
    """
    Loads the MPD stream: starts the receiver app, or reloads the stream in the running app (eg to resume after
    a pause without playing the outdated stream buffer). With if_stream_type_changed, the stream is only
    reloaded if the current MPD entry requires another stream type (radio <-> song).
    """
    async with self._device.load_lock:
      if not self._device.connected:
        return False
      current_song = await self.current_song()
      stream_type = stream_type_of(current_song)
      if if_stream_type_changed and stream_type == self._device.stream_type:
        return True
      if not reload:
        # the receiver app gets (re-)started, so it does not know the MPD state yet
        self._sent_receiver_state = None
        self._browse.reset()
      # show the song details already while the cast device loads the stream (takes several seconds)
      cast_data = self._device.sent_cast_data if reload else await self._load_cast_data(current_song)
      loaded = await self._device.load(self._stream_url(), stream_type, cast_data, reload)
      if loaded:
        self._state = CastState.CASTING
        if not reload:
          await self._adopt_cast_volume()
      return loaded

  async def reload_stream(self) -> bool:
    return await self._load_stream(reload = True)

  async def _load_cast_data(self, song: Song | None) -> CastData | None:
    """Basic song details for the initial load of the stream: title, artist and cover / station logo."""
    if not song:
      return None
    cast_data = CastData(image_url = DEFAULT_IMAGE)
    try:
      if song.is_stream:
        await IcyStreamSource(song).fill(cast_data)
        cast_data.image_url = (await self._station_logos.logo(song.file)
                               or str(self._device.receiver_url.with_path(RADIO_IMAGE)))
      else:
        await LocalSongSource(song, self._mpd, self._image_cache).fill(cast_data)
    except mpd.base.CommandError as exc:
      logger.warning('Failed to read the song details: %s', str(exc))
      return None
    return cast_data

  def _stop_casting(self) -> None:
    # (set before quitting the app, so that its closing is not considered as closed on the cast device)
    self._state = CastState.IDLE
    self._sent_position = None
    self._stop_source()
    self._device.quit_app()

  async def _stop_mpd(self) -> None:
    try:
      await self._mpd.stop()
    except (mpd.base.CommandError, mpd.base.ConnectionError) as exc:
      logger.warning('Failed to stop MPD: %s', str(exc))

  def _on_app_closed(self) -> None:
    # The receiver app was closed on the cast device (eg stop casting via Google Home app,
    # another app was started or idle timeout after a long pause): stop MPD as well.
    if self._state != CastState.CASTING:
      return
    logger.info('Cast receiver app got closed on the cast device. Stopping MPD.')
    # the app must not get started again before MPD processed the stop
    self._state = CastState.IGNORING
    self._stop_source()
    self._start_command_task(self._stop_mpd())

  # volume

  async def _adopt_cast_volume(self) -> None:
    """At the start of casting, MPD takes over the volume of the cast device (the volume which is heard)."""
    self._mpd_volume = None
    try:
      mpd_volume = int((await self._mpd.status()).get('volume', -1))
      cast_volume = self._device.volume
      if mpd_volume < 0 or cast_volume is None:
        logger.info('Volume sync disabled: %s', 'MPD has no volume control (requires mixer_type "null" for '
                    'the httpd output)' if mpd_volume < 0 else 'the volume of the cast device is unknown or fixed')
        return
      if mpd_volume != cast_volume:
        logger.info('Setting the MPD volume to the volume of the cast device: %d', cast_volume)
        await self._mpd.setvol(cast_volume)
      self._mpd_volume = cast_volume
    except mpd.base.CommandError as exc:
      logger.warning('Failed to set the MPD volume: %s', str(exc))

  async def _mpd_volume_changed(self, mpd_status: dict[str, Any]) -> None:
    """The MPD volume changed (eg by an MPD client): forwards it to the cast device."""
    volume = int(mpd_status.get('volume', -1))
    if self._state != CastState.CASTING or self._mpd_volume is None or volume < 0 or volume == self._mpd_volume:
      # (equal: the volume was set by mpdcast)
      return
    self._mpd_volume = volume
    await self._device.set_volume(volume)

  def _on_cast_volume_changed(self, volume: int) -> None:
    """The volume was changed on the cast device (eg its buttons or the Google Home app): forwards it to MPD."""
    if (self._state != CastState.CASTING or self._mpd_volume is None or not self._mpd.connected
        or volume == self._mpd_volume):
      return
    logger.info('Volume changed on the cast device: %d', volume)
    self._mpd_volume = volume
    self._start_command_task(self._set_mpd_volume(volume))

  async def _set_mpd_volume(self, volume: int) -> None:
    try:
      await self._mpd.setvol(volume)
    except (mpd.base.CommandError, mpd.base.ConnectionError) as exc:
      logger.warning('Failed to set the MPD volume: %s', str(exc))

  # song details

  async def current_song(self) -> Song | None:
    return Song.from_mpd(await self._mpd.currentsong())

  async def show_song(self, song: Song) -> None:
    """Sends the details of the song and follows their changes (eg DAB labels, next TvHeadend show)."""
    self._stop_source()
    source = await detect_source(song, self._mpd, self._image_cache, self._station_logos)
    await self._send_source_details(source, song)
    self._source_task = asyncio.create_task(self._follow_source(source, song))

  def _stop_source(self) -> None:
    if self._source_task:
      self._source_task.cancel()
      self._source_task = None

  async def _follow_source(self, source: Source, song: Song) -> None:
    try:
      while True:
        await source.changed()
        await self._send_source_details(source, song)
    except SOURCE_ERRORS as exc:
      logger.warning('Failed to follow the details of %s: %s', song.file, str(exc) or type(exc).__name__)
    finally:
      source.close()

  async def _send_source_details(self, source: Source, song: Song) -> None:
    cast_data = CastData(image_url = DEFAULT_IMAGE)
    try:
      await source.fill(cast_data)
    except mpd.base.CommandError as exc:
      logger.warning('Failed to read the song details from MPD: %s', str(exc))
    if await self._device.ready() and self._device.send_cast_data(cast_data):
      if cast_data.progress and cast_data.progress.seekable:
        self._sent_position = (str(song.song_id), cast_data.progress.elapsed, time.monotonic())
      else:
        self._sent_position = None

  # commands of the cast receiver

  def _on_receiver_command(self, command: ReceiverCommand) -> None:
    # Called from the pychromecast thread, so only notify the event loop.
    if self._loop:
      self._loop.call_soon_threadsafe(self._start_command_task, self._execute_receiver_command(command))

  def _start_command_task(self, coro: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(coro)
    self._command_tasks.add(task)
    task.add_done_callback(self._command_tasks.discard)

  async def _execute_receiver_command(self, command: ReceiverCommand) -> None:
    if self._mpd.connected and self._state == CastState.CASTING:
      await self._commands.execute(command)
