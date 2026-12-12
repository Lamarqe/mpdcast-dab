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

"""Custom namespace to control MPD from the cast receiver and to report the MPD state to it."""

import dataclasses
import logging
from typing import Any, Callable

from pychromecast.controllers import BaseController

from .local_media_player import APP_LOCAL

logger = logging.getLogger(__name__)

# must match MPDCAST_NAMESPACE in src/cast_receiver/js/receiver.js
NAMESPACE_MPDCAST = 'urn:x-cast:com.github.lamarqe.mpdcast'

COMMAND_NEXT     = 'next'
COMMAND_PREVIOUS = 'previous'
COMMAND_PLAY     = 'play'
COMMAND_PAUSE    = 'pause'
COMMAND_STOP     = 'stop'
COMMAND_SHUFFLE  = 'shuffle'
COMMAND_REPEAT   = 'repeat'
COMMAND_SELECT   = 'select'
COMMAND_SEEK     = 'seek'
COMMANDS = (COMMAND_NEXT, COMMAND_PREVIOUS, COMMAND_PLAY, COMMAND_PAUSE,
            COMMAND_STOP, COMMAND_SHUFFLE, COMMAND_REPEAT, COMMAND_SELECT, COMMAND_SEEK)

# Entities of the browse items (selectable on touch displays). Must match receiver.js
ENTITY_QUEUE_PREFIX = 'mpdcast:queue:'

# chrome.cast.media.RepeatMode
REPEAT_OFF             = 'REPEAT_OFF'
REPEAT_ALL             = 'REPEAT_ALL'
REPEAT_SINGLE          = 'REPEAT_SINGLE'
REPEAT_ALL_AND_SHUFFLE = 'REPEAT_ALL_AND_SHUFFLE'
REPEAT_MODES = (REPEAT_OFF, REPEAT_ALL, REPEAT_SINGLE, REPEAT_ALL_AND_SHUFFLE)


@dataclasses.dataclass(frozen=True)
class ReceiverCommand:
  command:     str
  repeat_mode: str  | None = None
  # requested random state, None to toggle
  shuffle:     bool | None = None
  # selected browse item
  entity:      str  | None = None
  # id of the select request, to be confirmed via send_selected.
  # (not named requestId in the messages: pychromecast overwrites that field in all sent messages)
  selection_id: int | None = None
  # seek target: position within the current song in seconds
  position:    float | None = None


@dataclasses.dataclass(frozen=True)
class ReceiverState:
  has_next:     bool = False
  has_previous: bool = False
  paused:       bool = False
  shuffle:      bool = False
  repeat_mode:  str  = REPEAT_OFF


@dataclasses.dataclass(frozen=True)
class BrowseItem:
  entity:     str
  title:      str
  subtitle:   str
  image_url:  str
  is_radio:   bool = False
  # the entry currently played by MPD
  is_current: bool = False
  # song duration in seconds, None if unknown (eg radio)
  duration:   float | None = None


class ReceiverChannel(BaseController):
  """
  Receives the commands (next, previous, play, pause, stop, shuffle, repeat, select, seek)
  and the errors of the cast receiver
  and informs the cast receiver about the MPD state.
  """

  def __init__(self, command_callback: Callable[[ReceiverCommand], None]) -> None:
    super().__init__(NAMESPACE_MPDCAST, APP_LOCAL)
    # called from the pychromecast thread
    self._command_callback = command_callback

  def receive_message(self, _message: Any, data: dict) -> bool:
    if data.get('type') == 'ERROR':
      logger.warning('Error in cast receiver: %s', data.get('message'))
      return True
    if data.get('type') != 'COMMAND':
      return False
    command     = data.get('command')
    repeat_mode = data.get('repeatMode')
    shuffle     = data.get('shuffle')
    entity      = data.get('entity')
    selection_id = data.get('selectionId')
    position    = data.get('position')
    seek_position = float(position) if isinstance(position, (int, float)) else None
    if not isinstance(command, str) or not self._is_valid_command(command, repeat_mode, entity, position):
      logger.warning('Received invalid command from cast receiver: %s', data)
      return False
    self._command_callback(ReceiverCommand(command, repeat_mode,
                                           shuffle if isinstance(shuffle, bool) else None,
                                           entity if command == COMMAND_SELECT else None,
                                           selection_id if isinstance(selection_id, int) else None,
                                           seek_position if command == COMMAND_SEEK else None))
    return True

  @staticmethod
  def _is_valid_command(command: str, repeat_mode: Any, entity: Any, position: Any) -> bool:
    if command not in COMMANDS:
      return False
    if command == COMMAND_REPEAT:
      return repeat_mode in REPEAT_MODES
    if command == COMMAND_SELECT:
      return isinstance(entity, str) and entity.startswith(ENTITY_QUEUE_PREFIX)
    if command == COMMAND_SEEK:
      return isinstance(position, (int, float)) and not isinstance(position, bool) and position >= 0
    return True

  def send_state(self, state: ReceiverState) -> bool:
    # Only send if the receiver app is running. send_message would launch it otherwise.
    if not self.is_active:
      return False
    self.send_message_nocheck({'type':        'STATE',
                               'hasNext':     state.has_next,
                               'hasPrevious': state.has_previous,
                               'paused':      state.paused,
                               'shuffle':     state.shuffle,
                               'repeatMode':  state.repeat_mode})
    return True

  def send_selected(self, selection_id: int) -> bool:
    """Confirms a select request: MPD switched to the selected entry, the receiver may load the stream."""
    if not self.is_active:
      return False
    self.send_message_nocheck({'type': 'SELECTED', 'selectionId': selection_id})
    return True

  def send_browse_content(self, title: str, items: list[BrowseItem]) -> bool:
    # Only send if the receiver app is running. send_message would launch it otherwise.
    if not self.is_active:
      return False
    self.send_message_nocheck({'type':  'BROWSE',
                               'title': title,
                               'items': [{'entity':   item.entity,
                                          'title':    item.title,
                                          'subtitle': item.subtitle,
                                          'image':    item.image_url,
                                          'isRadio':  item.is_radio,
                                          'isCurrent': item.is_current,
                                          'duration': item.duration} for item in items]})
    return True
