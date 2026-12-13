"""Tests of the radio controller: subscriptions and the delayed channel reset."""

import asyncio
import threading

import pytest

# the radio controller needs the DAB+ library (C++ extension)
pytest.importorskip('mpdcast_dab.dabserver.welle_io')

# pylint: disable=wrong-import-position
from mpdcast_dab.dabserver.radio_controller import RadioController

SERVICES = {'5D': {1: '90s90s', 2: 'AIDAradio'}, '11D': {3: 'ANTENNE BAYERN'}}


class FakeDevice:
  """DAB device: tuning to a channel reports its services."""

  def __init__(self):
    self.lock = threading.Lock()
    self.channel = ''
    self.resets = 0
    self._tasks = set()

  def set_channel(self, channel, handler):
    self.channel = channel
    task = asyncio.get_running_loop().create_task(self._report(channel, handler))
    self._tasks.add(task)
    task.add_done_callback(self._tasks.discard)
    return True

  async def _report(self, channel, handler):
    for service_id in SERVICES.get(channel, {}):
      await handler.on_service_detected(service_id)

  def get_service_name(self, service_id):
    for services in SERVICES.values():
      if service_id in services:
        return services[service_id].ljust(16)
    return ''

  def subscribe_service(self, controller, service_id):
    return True

  def unsubscribe_service(self, service_id):
    pass

  def reset_channel(self):
    self.channel = ''
    self.resets += 1


@pytest.fixture(name='device')
def fixture_device(monkeypatch):
  # waiting for a missing service takes 1 s, the delayed reset 0.6 s
  monkeypatch.setattr(RadioController, 'SERVICE_DISCOVERY_TIMEOUT', 1)
  monkeypatch.setattr(RadioController, 'CHANNEL_RESET_DELAY', 0.6)
  return FakeDevice()


async def test_unsubscribe_resets_the_channel_later(device):
  controller = RadioController(device)
  assert await controller.subscribe_service('5D', '90s90s')
  assert device.lock.locked()
  controller.unsubscribe_service('90s90s')
  await asyncio.sleep(0.8)
  assert device.resets == 1
  assert not device.lock.locked()


async def test_switch_channel(device):
  controller = RadioController(device)
  assert await controller.subscribe_service('5D', '90s90s')
  controller.unsubscribe_service('90s90s')
  # the pending reset is done at once to tune the other channel
  assert await controller.subscribe_service('11D', 'ANTENNE BAYERN')
  assert device.channel == '11D'
  await asyncio.sleep(0.8)
  assert device.resets == 1
  assert device.lock.locked()


async def test_missing_service_while_the_last_service_is_unsubscribed(device):
  """
  As in the log of a real case: a request for a missing service waits, meanwhile the last service gets
  unsubscribed (delayed reset). The failing request must not replace the pending reset: the replaced one
  could not be cancelled any more and would reset the channel while the next request uses it.
  Afterwards, every request failed with 'RuntimeError: release unlocked lock'.
  """
  controller = RadioController(device)
  assert await controller.subscribe_service('5D', '90s90s')
  missing = asyncio.create_task(controller.subscribe_service('5D', 'AIDARadio'))
  await asyncio.sleep(0.5)
  # delayed reset at 1.1 s
  controller.unsubscribe_service('90s90s')
  # the request fails after 1 s
  assert await missing is None
  # the next request (again for the missing service) takes over the channel and cancels the pending reset
  assert await controller.subscribe_service('5D', 'AIDARadio') is None
  assert device.resets == 0
  assert device.channel == '5D'

  # further requests work
  assert await controller.subscribe_service('5D', 'AIDAradio')
  controller.unsubscribe_service('AIDAradio')
  assert await controller.subscribe_service('11D', 'ANTENNE BAYERN')
  assert device.resets == 1
  assert device.lock.locked()
