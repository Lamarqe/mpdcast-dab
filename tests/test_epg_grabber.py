"""Tests of the EPG grabber: grab schedule, priority of other device users and passive collection."""

import asyncio
import datetime
import threading
import time

import pytest

# the grabber needs the DAB+ library (C++ extension)
pytest.importorskip('mpdcast_dab.dabserver.welle_io')

# pylint: disable=wrong-import-position
from mpdcast_dab.dabserver.epg_grabber import EpgGrabber
from mpdcast_dab.dabserver.epg_store import EpgStore
from mpdcast_dab.dabserver.radio_controller import RadioController

SPI_SERVICES = {'8C': [0xe0d00147], '5C': [0xe0d110bc]}
NOW = time.time()


def service_information(sid):
  return {'version': 0, 'ensemble': None, 'ensemble_names': {},
          'services': [{'bearers': [{'ecc': 0xe0, 'eid': 0x1147, 'sid': sid, 'scids': 0}],
                        'short_name': '', 'medium_name': f'Service {sid:x}', 'long_name': '',
                        'multimedia': [], 'genres': []}]}


def schedule(sid):
  return {'version': 0, 'scope_start': 0, 'scope_end': 0,
          'service': {'ecc': 0xe0, 'eid': 0x1147, 'sid': sid, 'scids': 0},
          'programmes': [{'short_id': 1, 'id': '', 'short_name': '', 'medium_name': 'News', 'long_name': '',
                          'short_description': '', 'long_description': '', 'start': NOW, 'duration': 300,
                          'local_time_offset': 0, 'on_air': True, 'recommended': False, 'multimedia': [],
                          'genres': []}]}


class FakeDevice:
  """
  DAB device with SPI carousels. A subscribed SPI service delivers its carousel: MOT directory (2 objects),
  service information and a schedule (in steps of carousel_step seconds, or never with None).
  """

  def __init__(self, audio=None):
    self.lock = threading.Lock()
    self.channel = ''
    self.tunes = []
    self.resets = 0
    self.subscriptions = []
    self.carousel_step = 0.01
    self.invalid_schedule = False
    # TransportId of the MOT directory. With directory_change, the broadcaster changes it during an incomplete carousel
    self.directory = 100
    self.directory_change = False
    # the SPI service sends no MOT directory
    self.no_directory = False
    # channel -> {SId: name} of the audio services (for the radio controller)
    self.audio = audio or {}
    self._tasks = set()

  def set_channel(self, channel, handler, is_scan=False):
    assert not is_scan
    self.channel = channel
    self.tunes.append(channel)
    task = asyncio.get_running_loop().create_task(self._report(handler))
    self._tasks.add(task)
    return True

  async def _report(self, handler):
    for service_id in self.audio.get(self.channel, {}):
      await handler.on_service_detected(service_id)

  def get_service_name(self, service_id):
    for services in self.audio.values():
      if service_id in services:
        return services[service_id]
    return ''

  def get_user_applications(self, sid):
    return [0x7] if sid in SPI_SERVICES.get(self.channel, []) else []

  def subscribe_service(self, handler, sid):
    if sid in SPI_SERVICES.get(self.channel, []):
      self.subscriptions.append((self.channel, sid))
      task = asyncio.get_running_loop().create_task(self._carousel(handler, sid))
      self._tasks.add(task)
      return True
    return any(sid in services for services in self.audio.values())

  async def _carousel(self, handler, sid):
    if self.no_directory:
      return
    if self.carousel_step is None:
      await handler.on_epg_reception(self.directory, 2, 0, 0, ['si', 'pi'], 30)
      if self.directory_change:
        await handler.on_epg_reception(self.directory + 1, 2, 0, 0, ['si', 'pi'], 30)
      return
    await asyncio.sleep(self.carousel_step)
    await handler.on_epg_reception(self.directory, 2, 0, 0, ['si', 'pi'], 30)
    await handler.on_spi_service_information(service_information(sid))
    await handler.on_epg_reception(self.directory, 2, 1, 0, ['pi'], 30)
    await asyncio.sleep(self.carousel_step)
    if self.invalid_schedule:
      # the schedule object does not match the directory
      await handler.on_epg_reception(self.directory, 2, 1, 1, ['pi'], 30)
      return
    await handler.on_spi_schedule(schedule(sid))
    await handler.on_epg_reception(self.directory, 2, 2, 0, [], 30)

  def unsubscribe_service(self, sid):
    pass

  def reset_channel(self):
    self.channel = ''
    self.resets += 1
    for task in self._tasks:
      task.cancel()
    self._tasks.clear()


@pytest.fixture(autouse=True)
def fast_grabber(monkeypatch):
  monkeypatch.setattr(EpgGrabber, 'START_DELAY', 0)
  monkeypatch.setattr(EpgGrabber, 'CHECK_INTERVAL', 0.01)
  monkeypatch.setattr(EpgGrabber, 'RETRY_DELAY', 0.2)
  monkeypatch.setattr(EpgGrabber, 'SERVICE_TIMEOUT', 2)
  monkeypatch.setattr(EpgGrabber, 'DIRECTORY_TIMEOUT', 0.2)
  monkeypatch.setattr(EpgGrabber, 'MIN_DWELL', 0.3)
  monkeypatch.setattr(EpgGrabber, 'MAX_DWELL', 0.3)


def create_grabber(tmp_path, device, spi_services=None):
  store = EpgStore(tmp_path)
  grabber = EpgGrabber(device, store, lambda: spi_services if spi_services is not None else SPI_SERVICES,
                       datetime.time(3, 0))
  return grabber, store


async def until(condition, timeout=3.0):
  async with asyncio.timeout(timeout):
    while not condition():
      await asyncio.sleep(0.005)


async def test_grab_after_start_if_outdated(tmp_path):
  device = FakeDevice()
  grabber, store = create_grabber(tmp_path, device)
  grabber.start()
  await until(lambda: store.complete_since('8C') and store.complete_since('5C'))
  await until(lambda: not device.lock.locked())
  await grabber.stop()
  assert device.tunes == ['8C', '5C']
  assert device.resets == 2
  assert store.programmes[0xe0d00147][0]['medium_name'] == 'News'
  assert store.services[0xe0d110bc]['medium_name'] == 'Service e0d110bc'
  # saved after each grab
  assert EpgStore(tmp_path).complete_since('5C')


async def test_progress_in_the_state(tmp_path):
  device = FakeDevice()
  # the carousel takes 2 steps: long enough to see the progress, shorter than the directory timeout and the dwell
  device.carousel_step = 0.1
  grabber, _ = create_grabber(tmp_path, device, {'8C': [0xe0d00147]})
  assert grabber.state()['progress'] is None
  grabber.start()
  await until(lambda: grabber.state()['progress'] == {'objects': 2, 'received': 1, 'failed': 0})
  assert grabber.state()['grabbing'] == '8C'
  await until(lambda: grabber.state()['grabbing'] is None)
  assert grabber.state()['progress'] is None
  await grabber.stop()


async def test_invalid_objects_end_the_grab(tmp_path, caplog):
  device = FakeDevice()
  device.invalid_schedule = True
  grabber, store = create_grabber(tmp_path, device, {'8C': [0xe0d00147]})
  grabber.start()
  await until(lambda: store.complete_since('8C'))
  await grabber.stop()
  assert 'EPG of channel 8C received: 1 of 2 objects, 1 invalid' in caplog.text


async def test_grab_request_starts_at_once(tmp_path, monkeypatch):
  monkeypatch.setattr(EpgGrabber, 'CHECK_INTERVAL', 60)
  device = FakeDevice()
  grabber, store = create_grabber(tmp_path, device, {'8C': [0xe0d00147]})
  store.mark_complete('8C')
  grabber.start()
  await asyncio.sleep(0.05)
  grabber.request_grab()
  await until(lambda: device.tunes == ['8C'], timeout=1)
  await grabber.stop()


async def test_grab_request_during_a_grab(tmp_path):
  # the request replaces the pending channels while 8C is grabbed: grabbing must go on
  device = FakeDevice()
  device.carousel_step = 0.1
  grabber, store = create_grabber(tmp_path, device)
  for channel in SPI_SERVICES:
    store.mark_complete(channel)
  grabber.start()
  grabber.request_grab(['8C'])
  await until(lambda: grabber.state()['grabbing'] == '8C')
  grabber.request_grab(['5C'])
  await until(lambda: device.tunes == ['8C', '5C'] and grabber.state()['grabbing'] is None)
  assert grabber.state()['pending'] == []
  # the loop still runs: a further request is grabbed
  grabber.request_grab(['8C'])
  await until(lambda: device.tunes == ['8C', '5C', '8C'] and grabber.state()['grabbing'] is None)
  await grabber.stop()


async def test_unexpected_error_does_not_stop_grabbing(tmp_path, caplog):
  device = FakeDevice()
  grabber, store = create_grabber(tmp_path, device, {'8C': [0xe0d00147]})
  store.mark_complete('8C')
  set_channel = device.set_channel
  def failing_set_channel(channel, handler, is_scan=False):
    device.set_channel = set_channel
    raise RuntimeError('tuner failure')
  device.set_channel = failing_set_channel
  grabber.start()
  grabber.request_grab()
  await until(lambda: 'EPG grab of channel 8C failed' in caplog.text)
  assert 'tuner failure' in caplog.text
  assert not device.lock.locked()
  # the next grab works
  grabber.request_grab()
  await until(lambda: device.tunes == ['8C'] and grabber.state()['grabbing'] is None)
  await grabber.stop()


async def test_grab_of_one_ensemble_on_request(tmp_path):
  device = FakeDevice()
  grabber, store = create_grabber(tmp_path, device)
  for channel in SPI_SERVICES:
    store.mark_complete(channel)
  grabber.start()
  grabber.request_grab(['5C'])
  await until(lambda: device.resets == 1)
  await grabber.stop()
  assert device.tunes == ['5C']


async def manual_grab(tmp_path, device, spi_services=None):
  """results of a manual grab (the EPG is up to date, so there is no grab after the start)"""
  grabber, store = create_grabber(tmp_path, device, spi_services or {'8C': [0xe0d00147]})
  for channel in SPI_SERVICES:
    store.mark_complete(channel)
  grabber.start()
  grabber.request_grab()
  assert grabber.state()['results'] == {}
  await until(lambda: grabber.state()['results'])
  await grabber.stop()
  return grabber.state()['results']


async def test_result_complete(tmp_path):
  assert await manual_grab(tmp_path, FakeDevice()) == {
    '8C': {'result': 'complete', 'objects': 2, 'received': 2, 'failed': 0, 'version_changed': False,
           'time_limit': EpgGrabber.MAX_DWELL}}


async def test_result_invalid_objects(tmp_path):
  device = FakeDevice()
  device.invalid_schedule = True
  result = (await manual_grab(tmp_path, device))['8C']
  assert (result['result'], result['received'], result['failed']) == ('invalid', 1, 1)


async def test_result_time_limit_with_changed_carousel(tmp_path):
  device = FakeDevice()
  device.carousel_step = None
  device.directory_change = True
  result = (await manual_grab(tmp_path, device))['8C']
  assert (result['result'], result['received'], result['objects'], result['version_changed']) == ('timeout', 0, 2, True)


async def test_result_no_directory(tmp_path):
  device = FakeDevice()
  device.no_directory = True
  assert await manual_grab(tmp_path, device) == {'8C': {'result': 'no_directory'}}


async def test_result_no_service(tmp_path, monkeypatch):
  monkeypatch.setattr(EpgGrabber, 'SERVICE_TIMEOUT', 1)
  # the scan knows a SPI service which is not in the ensemble (any more)
  assert await manual_grab(tmp_path, FakeDevice(), {'8C': [0xe0d00999]}) == {'8C': {'result': 'no_service'}}


async def test_no_grab_after_start_if_up_to_date(tmp_path):
  device = FakeDevice()
  grabber, store = create_grabber(tmp_path, device)
  store.mark_complete('8C')
  store.mark_complete('5C')
  grabber.start()
  await asyncio.sleep(0.1)
  await grabber.stop()
  assert device.tunes == []


async def test_incomplete_grab_is_not_retried(tmp_path, caplog):
  device = FakeDevice()
  device.carousel_step = None
  grabber, store = create_grabber(tmp_path, device, {'8C': [0xe0d00147]})
  grabber.start()
  await until(lambda: device.resets == 1)
  await asyncio.sleep(0.1)
  await grabber.stop()
  assert device.tunes == ['8C']
  assert store.complete_since('8C') is None
  assert 'EPG grab of channel 8C incomplete: 0 of 2 objects received, missing: si, pi' in caplog.text
  assert not device.lock.locked()


async def test_busy_device_delays_the_grab(tmp_path):
  device = FakeDevice()
  grabber, store = create_grabber(tmp_path, device, {'8C': [0xe0d00147]})
  device.lock.acquire()
  grabber.start()
  await asyncio.sleep(0.1)
  assert device.tunes == []
  device.lock.release()
  await until(lambda: store.complete_since('8C'))
  await grabber.stop()


async def test_playback_preempts_the_grab_which_continues_later(tmp_path):
  device = FakeDevice(audio={'5D': {0x1258: 'AIDAradio'}})
  device.carousel_step = 0.1
  grabber, store = create_grabber(tmp_path, device, {'8C': [0xe0d00147]})
  controller = RadioController(device, grabber)
  grabber.start()
  await until(lambda: device.channel == '8C')
  # a stream request for another channel takes the device at once
  service_controller = await controller.subscribe_service('5D', 'AIDAradio')
  assert service_controller
  assert device.channel == '5D'
  assert store.complete_since('8C') is None
  # the grab continues after the retry delay, once the device is free again
  controller.unsubscribe_service('AIDAradio')
  controller.stop()
  await until(lambda: store.complete_since('8C'))
  assert device.tunes == ['8C', '5D', '8C']
  await grabber.stop()
  assert not device.lock.locked()


async def test_passive_collection_during_playback(tmp_path):
  device = FakeDevice(audio={'8C': {0xd711: 'BAYERN 1 Main'}})
  grabber, store = create_grabber(tmp_path, device, {'8C': [0xe0d00147]})
  store.mark_complete('8C')
  store.complete['8C'] = 0  # outdated, but the device is used for playback
  controller = RadioController(device, grabber)
  assert await controller.subscribe_service('8C', 'BAYERN 1 Main')
  await until(lambda: store.complete_since('8C'))
  assert device.subscriptions == [('8C', 0xe0d00147)]
  assert store.programmes[0xe0d00147]
  controller.unsubscribe_service('BAYERN 1 Main')
  controller.stop()
  await grabber.stop()


async def test_no_passive_collection_without_spi_service(tmp_path):
  device = FakeDevice(audio={'10C': {0x1d01: 'max neo'}})
  grabber, _ = create_grabber(tmp_path, device)
  controller = RadioController(device, grabber)
  assert await controller.subscribe_service('10C', 'max neo')
  await asyncio.sleep(0.05)
  assert device.subscriptions == []
  controller.unsubscribe_service('max neo')
  controller.stop()


async def test_next_grab_time(tmp_path):
  grabber, _ = create_grabber(tmp_path, FakeDevice())
  local = datetime.datetime.now().astimezone().tzinfo
  before = datetime.datetime(2026, 12, 16, 2, 59, tzinfo=local).timestamp()
  after = datetime.datetime(2026, 12, 16, 3, 0, tzinfo=local).timestamp()
  assert datetime.datetime.fromtimestamp(grabber._next_grab_time(before)) == datetime.datetime(2026, 12, 16, 3, 0)  # pylint: disable=protected-access
  assert datetime.datetime.fromtimestamp(grabber._next_grab_time(after)) == datetime.datetime(2026, 12, 17, 3, 0)  # pylint: disable=protected-access
