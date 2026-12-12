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

"""Module to load a local cast receiver app via a public redirect service in order to avoid CORS violations."""

import inspect
import logging
from typing import Any
import requests

import yarl
from pychromecast.controllers.media import MediaController

from .web_sender_types import (Image, MusicTrackMediaMetadata, MediaInfo, QueueItem, QueueUpdateItemsRequest)

logger = logging.getLogger(__name__)

APP_LOCAL = "D29D8DD1"

class LocalMediaPlayerController(MediaController):
  """Controller to interact with local media player app."""

  def __init__(self, forward_url: yarl.URL, update_initial: bool = True) -> None:
    super().__init__()
    self.app_id = APP_LOCAL
    self.supporting_app_id = APP_LOCAL
    self.forward_url = forward_url
    # id of the queue item currently played by the receiver. Each load creates a new queue item.
    self.current_item_id: int = 1
    if update_initial:
      self.update_local_receiver_path()

  def update_local_receiver_path(self) -> None:
    with requests.post(
      'https://lamarqe.pythonanywhere.com/storeforwardurl',
      data={'localForwardURL': self.forward_url},
      headers={"Content-Type": "application/x-www-form-urlencoded"},
      timeout=30.0
    ) as sid_response:
      logger.info(sid_response.text)


  def receive_message(self, message: Any, data: dict) -> bool:
    # pychromecast does not provide the current queue item id, so extract it here.
    # While a load is in progress, currentItemId still refers to the previous item
    # and the new item is reported as loadingItemId.
    if data.get('type') == 'MEDIA_STATUS':
      for status in data.get('status') or []:
        item_id = status.get('loadingItemId', status.get('currentItemId'))
        if item_id is not None:
          self.current_item_id = item_id
    return super().receive_message(message, data)

  @staticmethod
  def build_music_track_media_metadata(title:     str | None = None,
                                       artist:    str | None = None,
                                       image_url: str | None = None) -> MusicTrackMediaMetadata:
    images = [] if image_url is None else [Image(image_url)]
    metadata = MusicTrackMediaMetadata()
    metadata[MusicTrackMediaMetadata.TITLE]  = title
    metadata[MusicTrackMediaMetadata.ARTIST] = artist
    metadata[MusicTrackMediaMetadata.IMAGES] = images
    return metadata

  def set_music_track_media_metadata(self, title:     str | None = None,
                                           artist:    str | None = None,
                                           image_url: str | None = None,
                                           custom_data: dict[str, Any] | None = None) -> None:
    metadata = self.build_music_track_media_metadata(title, artist, image_url)
    mediainfo = MediaInfo(self.status.content_id, self.status.content_type)
    mediainfo[MediaInfo.METADATA] = metadata
    queueitem = QueueItem(mediainfo)
    queueitem[QueueItem.ITEMID] = self.current_item_id
    # evaluated by the mpdcast receiver app (src/cast_receiver/js/receiver.js)
    queueitem[QueueItem.CUSTOMDATA] = custom_data
    queue_update_items_request = QueueUpdateItemsRequest([queueitem])
    
    if len(inspect.getfullargspec(self._send_command).args) == 2:
      self._send_command(queue_update_items_request)
    else:
      self._send_command(queue_update_items_request, None)
