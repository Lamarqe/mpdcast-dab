# Copyright (C) 2026 Lamarqe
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
Reception of the EPG (SPI) over the air, like the over-the-air EPG grabber of Tvheadend:
- grab: tunes the ensembles with SPI services one after the other, nightly and after the start if outdated.
  Only while the device is idle; stream requests and channel scans preempt it.
- passive collection: while a station plays, the SPI service of its ensemble is received as well.
"""

import asyncio
import datetime
import logging
import time
import typing

from .dab_callbacks import ChannelEventPass, ServiceEventPass
from .epg_store import EpgStore
from .welle_io import DabDevice, ChannelEventHandler, ServiceEventHandler

logger = logging.getLogger(__name__)

# user application type of the SPI (TS 101 756, table 16)
UA_TYPE_SPI = 0x7

class EpgCollector(ServiceEventHandler, ServiceEventPass):
  """Receives the SPI data carousel of one service and puts its data into the store."""

  def __init__(self, store: EpgStore, channel: str) -> None:
    ServiceEventHandler.__init__(self)
    self._store = store
    self.channel = channel
    self.objects = 0
    self.received = 0
    self.failed = 0
    # ContentNames of the objects not received yet (empty if there are many)
    self.missing: list[str] = []
    self.carousel_period = 0
    # TransportIds of the MOT directories received: more than one if the broadcaster changed its carousel
    self.directories: set[int] = set()
    # set once the MOT directory is known, and once all of its objects were received
    self.directory_received = asyncio.Event()
    self.complete = asyncio.Event()

  async def on_epg_reception(self, directory: int, objects: int, received: int, failed: int, missing: list[str],
                             carousel_period: int) -> None:
    self.objects, self.received, self.failed, self.carousel_period = objects, received, failed, carousel_period
    self.missing = missing
    self.directories.add(directory)
    self.directory_received.set()
    # objects which were received, but did not match the directory, are not waited for
    if objects and received + failed >= objects and not self.complete.is_set():
      if failed:
        logger.warning('EPG of channel %s received: %d of %d objects, %d invalid',
                       self.channel, received, objects, failed)
      else:
        logger.info('EPG of channel %s completely received (%d objects)', self.channel, objects)
      self._store.mark_complete(self.channel)
      self.complete.set()

  async def on_spi_service_information(self, info: dict) -> None:
    self._store.add_service_information(self.channel, info)

  async def on_spi_schedule(self, schedule: dict) -> None:
    self._store.add_schedule(schedule)

  async def on_mot_object(self, data: bytes, content_type: int, content_sub_type: int,
                          content_name: str, transport_id: int, parameters: dict[int, bytes]) -> None:
    self._store.add_object(self.channel, content_name, content_type, content_sub_type, data)


class EpgGrabber(ChannelEventHandler, ChannelEventPass):
  # the first grab after the start, if the EPG is outdated
  START_DELAY = 60
  # an EPG older than this is outdated
  MAX_AGE = 24 * 3600
  # an ensemble whose EPG was received this recently (eg passively) is skipped by the nightly grab
  RECENT = 6 * 3600
  # after a preemption, the grab continues after this idle time
  RETRY_DELAY = 30 * 60
  # check interval of the grab loop (schedule, idle device)
  CHECK_INTERVAL = 60
  # time to wait for the SPI service (FIC) and for the MOT directory of an ensemble
  SERVICE_TIMEOUT = 30
  DIRECTORY_TIMEOUT = 180
  # time to receive the carousel: its period plus a margin, at most MAX_DWELL
  MIN_DWELL = 120
  MAX_DWELL = 20 * 60

  def __init__(self, device: DabDevice, store: EpgStore,
               spi_services: typing.Callable[[], dict[str, list[int]]],
               grab_time: datetime.time) -> None:
    ChannelEventHandler.__init__(self)
    self._device = device
    self._store = store
    # SPI services by channel (of the scan)
    self._spi_services = spi_services
    self._grab_time = grab_time
    self._loop_task: asyncio.Task | None = None
    self._grab_task: asyncio.Task | None = None
    self._passive_task: asyncio.Task | None = None
    # channels still to grab, and the earliest time to continue (after a preemption)
    self._pending: list[str] = []
    self._not_before = 0.0
    self._next_schedule = 0.0
    # channel which is grabbed at the moment, and its collector (progress)
    self._grabbing: str | None = None
    self._collector: EpgCollector | None = None
    # results of the grabs since the last start of grabbing (manual, nightly, after the start), by channel
    self._results: dict[str, dict[str, typing.Any]] = {}
    # wakes up the grab loop (manual grab request)
    self._wake_up = asyncio.Event()

  # --- life cycle ---

  def start(self) -> None:
    now = time.time()
    outdated = [channel for channel in self._spi_services()
                if (self._store.complete_since(channel) or 0) < now - self.MAX_AGE]
    if outdated:
      logger.info('EPG of %s is outdated. Grab in %d s', ', '.join(outdated), self.START_DELAY)
      self._pending = outdated
      self._results = {}
      self._not_before = now + self.START_DELAY
    self._loop_task = asyncio.get_running_loop().create_task(self._run())

  async def stop(self) -> None:
    for task in (self._loop_task, self._grab_task, self._passive_task):
      if task:
        task.cancel()
        try:
          await task
        except asyncio.CancelledError:
          pass
    self._store.save(force=True)

  # --- priority of other device users ---

  async def preempt(self) -> None:
    """Stops a running grab, so that the caller can use the device. The grab continues later."""
    if not self._grab_task:
      return
    logger.info('EPG grab interrupted, it continues after %d s idle time', self.RETRY_DELAY)
    # before the device is released: the grab loop must not take it again
    self._not_before = time.time() + self.RETRY_DELAY
    self._grab_task.cancel()
    try:
      await self._grab_task
    except asyncio.CancelledError:
      pass

  # --- grab ---

  def _next_grab_time(self, now: float) -> float:
    today = datetime.datetime.fromtimestamp(now).astimezone()
    scheduled = datetime.datetime.combine(today.date(), self._grab_time, today.tzinfo)
    if scheduled.timestamp() <= now:
      scheduled = datetime.datetime.combine(today.date() + datetime.timedelta(days=1), self._grab_time, today.tzinfo)
    return scheduled.timestamp()

  def state(self) -> dict[str, typing.Any]:
    """State of the EPG reception, times in seconds since 1970"""
    collector = self._collector
    return {'grabbing': self._grabbing,
            # objects of the carousel being grabbed, and of these the received ones
            'progress': {'objects': collector.objects, 'received': collector.received, 'failed': collector.failed}
                        if collector else None,
            'pending': list(self._pending),
            'continue_at': self._not_before if self._pending else None,
            'next_grab': self._next_schedule,
            'complete': {channel: self._store.complete_since(channel) for channel in self._spi_services()},
            # result by channel of the grabs since grabbing was started the last time. result is one of:
            # complete, invalid (complete, but some objects did not match the directory),
            # timeout (time limit reached; version_changed: the broadcaster changed its carousel meanwhile),
            # no_directory (no data received), no_service (no SPI service in the ensemble)
            'results': dict(self._results)}

  def request_grab(self, channels: list[str] | None = None) -> None:
    """Grab the ensembles (default: all) as soon as the device is idle"""
    self._pending = [channel for channel in self._spi_services() if channels is None or channel in channels]
    self._not_before = time.time()
    self._results = {}
    self._wake_up.set()

  async def _run(self) -> None:
    self._next_schedule = self._next_grab_time(time.time())
    while True:
      try:
        if await self._run_once():
          continue
      except Exception:  # pylint: disable=broad-exception-caught
        # an unexpected error must not stop all future grabs
        logger.exception('EPG grab loop failed')
      self._wake_up.clear()
      try:
        await asyncio.wait_for(self._wake_up.wait(), self.CHECK_INTERVAL)
      except TimeoutError:
        pass

  async def _run_once(self) -> bool:
    """One step of the grab loop. Returns True if a grab ran (the next one may follow at once)"""
    now = time.time()
    if now >= self._next_schedule:
      # nightly grab: all ensembles, except those received recently (eg passively)
      self._pending = [channel for channel in self._spi_services()
                       if (self._store.complete_since(channel) or 0) < now - self.RECENT]
      self._not_before = now
      self._results = {}
      self._next_schedule = self._next_grab_time(now)
    if self._pending and now >= self._not_before and not self._device.lock.locked():
      channel = self._pending[0]
      self._grab_task = asyncio.get_running_loop().create_task(self._grab(channel))
      try:
        done = await self._grab_task
      except asyncio.CancelledError:
        # preempted: the channel stays pending. Re-raise if the loop itself is cancelled
        if self._loop_task and self._loop_task.cancelling():
          raise
        return True
      except Exception:  # pylint: disable=broad-exception-caught
        logger.exception('EPG grab of channel %s failed', channel)
        done = True
      finally:
        self._grab_task = None
      # a grab request may have replaced the pending channels meanwhile
      if done and channel in self._pending:
        self._pending.remove(channel)
      return True
    self._store.save()
    return False

  async def _grab(self, channel: str) -> bool:
    """Receives the SPI carousel of the channel. Returns False if the device was busy."""
    if not self._device.lock.acquire(blocking=False):
      return False
    self._grabbing = channel
    logger.info('EPG grab of channel %s', channel)
    collector: EpgCollector | None = None
    try:
      self._device.set_channel(channel, self, False)
      collector = await self._subscribe(channel, self.SERVICE_TIMEOUT)
      if not collector:
        logger.warning('EPG grab of channel %s: no SPI service found', channel)
        self._results[channel] = {'result': 'no_service'}
        return True
      self._collector = collector
      await asyncio.wait_for(collector.directory_received.wait(), self.DIRECTORY_TIMEOUT)
      dwell = min(self.MAX_DWELL, max(self.MIN_DWELL, 2 * collector.carousel_period))
      await asyncio.wait_for(collector.complete.wait(), dwell)
      self._results[channel] = self._result(collector, 'invalid' if collector.failed else 'complete')
    except TimeoutError:
      if collector and collector.objects:
        logger.warning('EPG grab of channel %s incomplete: %d of %d objects received%s', channel, collector.received,
                       collector.objects, ', missing: ' + ', '.join(collector.missing) if collector.missing else '')
        self._results[channel] = self._result(collector, 'timeout')
      else:
        logger.warning('EPG grab of channel %s incomplete: no MOT directory received', channel)
        self._results[channel] = {'result': 'no_directory'}
    finally:
      self._grabbing = None
      self._collector = None
      self._device.reset_channel()
      self._device.lock.release()
      self._store.save(force=True)
    return True

  def _result(self, collector: EpgCollector, result: str) -> dict[str, typing.Any]:
    return {'result': result, 'objects': collector.objects, 'received': collector.received,
            'failed': collector.failed, 'version_changed': len(collector.directories) > 1,
            'time_limit': self.MAX_DWELL}

  async def _subscribe(self, channel: str, timeout: float) -> EpgCollector | None:
    """Subscribes the SPI service of the tuned channel, once it is known from the FIC"""
    services = self._spi_services().get(channel, [])
    collector = EpgCollector(self._store, channel)
    for _ in range(int(timeout)):
      for sid in services:
        # the SPI service is known from the FIC once its user application is signalled
        if UA_TYPE_SPI in self._device.get_user_applications(sid) and self._device.subscribe_service(collector, sid):
          return collector
      await asyncio.sleep(1)
    return None

  # --- passive collection ---

  def start_passive(self, channel: str) -> None:
    """The channel was tuned for playback: receive its SPI service as well"""
    self.stop_passive()
    if self._spi_services().get(channel):
      self._passive_task = asyncio.get_running_loop().create_task(self._collect_passive(channel))

  def stop_passive(self) -> None:
    """The channel is reset (the subscription ends with it)"""
    if self._passive_task:
      self._passive_task.cancel()
      self._passive_task = None

  async def _collect_passive(self, channel: str) -> None:
    collector = await self._subscribe(channel, self.SERVICE_TIMEOUT)
    if collector:
      logger.info('Receiving the EPG of channel %s during playback', channel)
      # keep the collector referenced while the channel is tuned
      await asyncio.Event().wait()
