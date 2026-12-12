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
The commands of the cast receiver (touch UI, Google Home app, voice, ...), executed by MPD,
and the MPD state reported to the cast receiver.
"""

import logging
from typing import Any, Protocol

import mpd.base

from . import receiver_channel as rc
from .cast_device import CastDevice
from .receiver_channel import ReceiverCommand, ReceiverState
from .song import Song, stream_type_of

logger = logging.getLogger(__name__)


def receiver_state(mpd_status: dict[str, Any]) -> ReceiverState:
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


class Player(Protocol):
  """The part of MpdCaster used by the commands."""

  @property
  def device(self) -> CastDevice: ...

  async def current_song(self) -> Song | None: ...

  async def reload_stream(self) -> bool: ...

  async def show_song(self, song: Song) -> None: ...


class CommandHandler:  # pylint: disable=too-few-public-methods
  """
  Executes the commands in MPD. The resulting MPD changes are reported by MPD (idle) and processed by MpdCaster.
  Seeking and selecting a queue entry reload the stream themselves: the stream buffer would play the old
  position first.
  """

  def __init__(self, mpd_client: Any, player: Player) -> None:
    self._mpd    = mpd_client
    self._player = player
    # True while a seek is processed (MPD reports the position change, which is no seek of another client)
    self.seeking = False
    # latest seek position requested, not yet processed
    self._seek_target: float | None = None

  async def execute(self, command: ReceiverCommand) -> None:
    logger.info('Command from cast device: %s %s', command.command, command.repeat_mode or '')
    try:
      if command.command == rc.COMMAND_NEXT:
        await self._mpd.next()
      elif command.command == rc.COMMAND_PREVIOUS:
        await self._mpd.previous()
      elif command.command == rc.COMMAND_PAUSE:
        await self._mpd.pause(1)
      elif command.command == rc.COMMAND_STOP:
        await self._mpd.stop()
      elif command.command == rc.COMMAND_PLAY:
        await self._play()
      elif command.command == rc.COMMAND_SHUFFLE:
        await self._shuffle(command.shuffle)
      elif command.command == rc.COMMAND_REPEAT:
        await self._repeat(command.repeat_mode)
      elif command.command == rc.COMMAND_SELECT and command.entity:
        await self._select(command.entity, command.selection_id)
      elif command.command == rc.COMMAND_SEEK and command.position is not None:
        await self._seek(command.position)
    except (mpd.base.CommandError, mpd.base.ConnectionError, ValueError) as exc:
      logger.warning('Failed to execute command %s: %s', command.command, str(exc))

  async def _play(self) -> None:
    mpd_state = (await self._mpd.status())['state']
    if mpd_state == 'pause':
      # resuming reloads the stream (see MpdCaster)
      await self._mpd.pause(0)
    elif mpd_state == 'stop':
      await self._mpd.play()
    else:
      # MPD is already playing (eg it did not follow a pause request): just resume the receiver
      await self._player.reload_stream()
      current_song = await self._player.current_song()
      if current_song:
        await self._player.show_song(current_song)

  async def _shuffle(self, shuffle: bool | None) -> None:
    if shuffle is None:
      # toggle
      shuffle = (await self._mpd.status()).get('random') != '1'
    await self._mpd.random(1 if shuffle else 0)

  async def _repeat(self, repeat_mode: str | None) -> None:
    if repeat_mode == rc.REPEAT_OFF:
      await self._mpd.repeat(0)
      await self._mpd.single(0)
    elif repeat_mode == rc.REPEAT_ALL:
      await self._mpd.repeat(1)
      await self._mpd.single(0)
    elif repeat_mode == rc.REPEAT_SINGLE:
      await self._mpd.repeat(1)
      await self._mpd.single(1)
    elif repeat_mode == rc.REPEAT_ALL_AND_SHUFFLE:
      await self._mpd.repeat(1)
      await self._mpd.single(0)
      await self._mpd.random(1)

  async def _seek(self, position: float) -> None:
    """
    Seeks are processed one after another, only the latest requested position counts:
    reloading the stream takes several seconds, during which further seeks may arrive (eg dragging).
    """
    self._seek_target = position
    if self.seeking:
      # the running seek picks up the new position
      return
    self.seeking = True
    try:
      while self._seek_target is not None:
        target, self._seek_target = self._seek_target, None
        current_song = await self._player.current_song()
        if not current_song or current_song.is_stream:
          # radio streams are not seekable
          continue
        logger.info('Seeking to %.1f s', target)
        await self._mpd.seekcur(f'{target:.1f}')
        if self._newer_seek_requested():
          continue
        if (await self._mpd.status())['state'] == 'play':
          # reload the stream, otherwise the buffer of the old position would be played first
          await self._player.reload_stream()
        # (when paused, the stream gets reloaded on resume)
        if not self._newer_seek_requested():
          await self._player.show_song(await self._player.current_song() or current_song)
    finally:
      self.seeking      = False
      self._seek_target = None

  def _newer_seek_requested(self) -> bool:
    # (a method, as the position may be changed by another command while awaiting)
    return self._seek_target is not None

  async def _select(self, entity: str, selection_id: int | None) -> None:
    """
    A browse entry got selected on the cast device. The receiver waits with (re)loading the stream
    until MPD switched to the selected entry, so that the end of the previous song is not played.
    """
    device = self._player.device
    song_id = int(entity.removeprefix(rc.ENTITY_QUEUE_PREFIX))
    async with device.load_lock:
      previous_session_id = device.expect_new_media_session()
      try:
        await self._mpd.playid(song_id)
      finally:
        # let the receiver load the stream in any case, otherwise it waits until its timeout
        if device.channel and selection_id is not None:
          device.channel.send_selected(selection_id)
      if not await device.wait_for_new_media_session(previous_session_id):
        logger.warning('Timeout while waiting for the cast device to load the selected entry')
      # the receiver loads the selected entry with the matching stream type
      device.stream_type = stream_type_of(await self._player.current_song())
    # Send the full details to the new queue item, also if the selected song was already playing
    # (no song change reported by MPD then).
    current_song = await self._player.current_song()
    if current_song:
      await self._player.show_song(current_song)
