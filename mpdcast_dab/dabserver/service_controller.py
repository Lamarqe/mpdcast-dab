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

"""Class that receives data of one service and forwards it to the subscribers"""

import asyncio
import logging
import dataclasses
import typing

from .dab_callbacks import ServiceEventPass
from .welle_io import ServiceEventHandler

# only available if welle_io was built with FFmpeg >= 6 (libavformat, libswscale)
TS_ENCODER_AVAILABLE = hasattr(ServiceEventHandler, 'start_ts_stream')

logger = logging.getLogger(__name__)

Picture = typing.TypedDict('Picture', {'type': str, 'data': bytes, 'name': str})

class UnsubscribedError(Exception):
  pass

class TsEncoderError(Exception):
  pass

class StreamBuffer():
  """Ring buffer for stream data chunks. Each subscriber reads all chunks since its last read."""
  BUFFER_SIZE = 10
  def __init__(self) -> None:
    self.next_frame = 0
    self.data       = [b''] * StreamBuffer.BUFFER_SIZE
    self.event      = asyncio.Event()

  def put(self, data: bytes, notify: bool) -> None:
    self.data[self.next_frame] = data
    self.next_frame = (self.next_frame + 1) % StreamBuffer.BUFFER_SIZE
    if notify:
      self.event.set()
      self.event.clear()

  def read_since(self, start_frame: int) -> typing.Tuple[int, bytes]:
    if start_frame < self.next_frame:
      ret_list = self.data[start_frame:self.next_frame]
    else:
      ret_list = self.data[start_frame:] + self.data[:self.next_frame]
    return self.next_frame, b''.join(ret_list)

@dataclasses.dataclass
class ServiceData():
  def __init__(self) -> None:
    # properties for most recent data.
    # Can be used directly by user applications to get the most recent data
    self.picture:     Picture = {'type': '', 'data': b'', 'name': ''}
    self.label:       str     = ''
    self.sample_rate: int     = 0
    self.mode:        str     = ''

class ServiceController(ServiceEventHandler, ServiceEventPass):
  @dataclasses.dataclass
  class ServiceEvents():
    def __init__(self) -> None:
      # internal update notification events
      self.picture    = asyncio.Event()
      self.label      = asyncio.Event()

  @dataclasses.dataclass
  class TsStream():
    """MPEG-TS stream (audio and slideshow), multiplexed once in C++ and shared by all TS subscribers"""
    def __init__(self) -> None:
      self.subscribers = 0
      # identifies the data of the running C++ encoder. Late data of a stopped encoder is dropped
      self.generation  = 0
      self.failed      = False
      self.buffer      = StreamBuffer()

  def __init__(self) -> None:
    ServiceEventHandler.__init__(self)
    self.subscribers         = 0
    self.data                = ServiceData()
    self._audio_buffer       = StreamBuffer()
    self._ts                 = self.TsStream()
    self._events             = self.ServiceEvents()
    self._delete_in_progress = False

  async def _new_data(self, buffer: StreamBuffer, start_frame: int) -> typing.Tuple[int, bytes]:
    if start_frame == buffer.next_frame:
      await buffer.event.wait()
      if self._delete_in_progress:
        raise UnsubscribedError
    return buffer.read_since(start_frame)

  # notification routines for user applications
  async def new_audio(self, start_frame: int =0) -> typing.Tuple[int, bytes]:
    return await self._new_data(self._audio_buffer, start_frame)

  def subscribe_ts(self, service_name: str) -> None:
    """Start (or join) the MPEG-TS stream. Data is retrieved with new_ts_data()"""
    if not TS_ENCODER_AVAILABLE:
      raise TsEncoderError('DAB+ library was built without MPEG-TS encoder')
    if self._ts.subscribers == 0:
      try:
        self._ts.generation = self.start_ts_stream(service_name)
      except RuntimeError as error:
        logger.error('Failed to start the MPEG-TS stream: %s', error)
        raise TsEncoderError from error
    self._ts.subscribers += 1

  def unsubscribe_ts(self) -> None:
    self._ts.subscribers -= 1
    if self._ts.subscribers <= 0:
      self.stop_ts_stream()
      self._ts = self.TsStream()

  async def new_ts_data(self, start_frame: int =0) -> typing.Tuple[int, bytes]:
    if self._ts.failed:
      raise TsEncoderError
    start_frame, data = await self._new_data(self._ts.buffer, start_frame)
    if self._ts.failed:
      raise TsEncoderError
    return start_frame, data

  async def new_picture(self) -> Picture:
    logger.debug('waiting for new picture')
    await self._events.picture.wait()
    if self._delete_in_progress:
      raise UnsubscribedError
    logger.debug('forwarding new picture of type %s', self.data.picture['type'])
    return self.data.picture

  async def new_label(self) -> str:
    logger.debug('waiting for new label')
    await self._events.label.wait()
    if self._delete_in_progress:
      raise UnsubscribedError
    logger.debug('forwarding new label')
    return self.data.label

  def release_waiters(self) -> None:
    self._delete_in_progress = True
    self._audio_buffer.event.set()
    self._ts.buffer.event.set()
    self._events.picture.set()
    self._events.label.set()

  async def on_new_audio(self, audio_data: bytes, sample_rate: int, mode: str) -> None:
    self.data.sample_rate = sample_rate
    self.data.mode = mode
    self._audio_buffer.put(audio_data, not self._delete_in_progress)

  async def on_new_ts(self, ts_data: bytes, generation: int) -> None:
    if self._ts.subscribers > 0 and generation == self._ts.generation:
      self._ts.buffer.put(ts_data, not self._delete_in_progress)

  async def on_ts_error(self, error: str, generation: int) -> None:
    if self._ts.subscribers > 0 and generation == self._ts.generation and not self._ts.failed:
      logger.error('MPEG-TS multiplexing failed: %s', error)
      self._ts.failed = True
      # wake up the subscribers, so they can end their streams
      self._ts.buffer.put(b'', True)

  async def on_new_dynamic_label(self, label: str) -> None:
    self.data.label = label
    if not self._delete_in_progress:
      self._events.label.set()
      self._events.label.clear()

  async def on_mot(self, data: bytes, mime_type: str, name: str) -> None:
    self.data.picture = {'type': mime_type, 'data': data, 'name': name}
    if not self._delete_in_progress:
      self._events.picture.set()
      self._events.picture.clear()
