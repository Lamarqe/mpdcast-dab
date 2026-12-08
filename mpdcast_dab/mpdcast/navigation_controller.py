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

"""Controller for the custom namespace used to navigate through the MPD playlist from the cast receiver."""

import logging
from typing import Any, Callable

from pychromecast.controllers import BaseController

from .local_media_player import APP_LOCAL

logger = logging.getLogger(__name__)

# must match MPDCAST_NAMESPACE in src/cast_receiver/js/receiver.js
NAMESPACE_MPDCAST = 'urn:x-cast:com.github.lamarqe.mpdcast'

NAVIGATE_NEXT     = 'next'
NAVIGATE_PREVIOUS = 'previous'


class NavigationController(BaseController):
  """
  Receives next / previous requests from the cast receiver
  and informs the cast receiver about the available navigation options.
  """

  def __init__(self, navigate_callback: Callable[[str], None]) -> None:
    super().__init__(NAMESPACE_MPDCAST, APP_LOCAL)
    # called from the pychromecast thread
    self._navigate_callback = navigate_callback

  def receive_message(self, _message: Any, data: dict) -> bool:
    if data.get('type') == 'NAVIGATE':
      direction = data.get('direction')
      if direction in (NAVIGATE_NEXT, NAVIGATE_PREVIOUS):
        self._navigate_callback(direction)
        return True
      logger.warning('Received invalid navigation direction: %s', direction)
    return False

  def send_navigation_state(self, has_next: bool, has_previous: bool) -> bool:
    # Only send if the receiver app is running. send_message would launch it otherwise.
    if not self.is_active:
      return False
    self.send_message_nocheck({'type': 'NAVIGATION_STATE', 'hasNext': has_next, 'hasPrevious': has_previous})
    return True
