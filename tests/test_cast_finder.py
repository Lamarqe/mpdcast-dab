"""Tests of the discovery of the cast device."""

import asyncio
import types
import uuid

import pytest

from mpdcast_dab.mpdcast import cast_finder


class FakeCastBrowser:
  """Replaces pychromecast's CastBrowser: reports the devices given to the test on start_discovery."""
  devices = {}
  instances = []

  def __init__(self, listener, zeroconf_instance, known_hosts):
    self.listener = listener
    self.services = {}
    self.stopped = False
    FakeCastBrowser.instances.append(self)

  def start_discovery(self):
    for device_uuid, name in FakeCastBrowser.devices.items():
      self.services[device_uuid] = types.SimpleNamespace(friendly_name=name)
      self.listener.add_cast(device_uuid, 'service')

  def stop_discovery(self):
    self.stopped = True


class FakeZeroconf:
  instances = []

  def __init__(self):
    self.closed = False
    FakeZeroconf.instances.append(self)

  def close(self):
    self.closed = True


@pytest.fixture(autouse=True)
def fake_discovery(monkeypatch):
  FakeCastBrowser.devices = {}
  FakeCastBrowser.instances = []
  monkeypatch.setattr(cast_finder.pychromecast.discovery, 'CastBrowser', FakeCastBrowser)
  monkeypatch.setattr(cast_finder.zeroconf, 'Zeroconf', FakeZeroconf)


async def test_finds_the_device_by_name():
  other, hub = uuid.uuid4(), uuid.uuid4()
  FakeCastBrowser.devices = {other: 'Living Room', hub: 'Nest Hub'}
  device = await cast_finder.CastFinder('Nest Hub').find_device()
  [browser] = FakeCastBrowser.instances
  assert device is browser.services[hub]
  assert browser.stopped
  # the zeroconf instance of the discovery is closed
  assert FakeZeroconf.instances[-1].closed


async def test_waits_until_the_device_appears_and_can_be_cancelled():
  FakeCastBrowser.devices = {uuid.uuid4(): 'Living Room'}
  finder = cast_finder.CastFinder('Nest Hub')
  task = asyncio.create_task(finder.find_device())
  await asyncio.sleep(0.01)
  assert not task.done()
  finder.cancel()
  assert await task is None
  assert FakeCastBrowser.instances[0].stopped


def test_removed_and_updated_devices_are_ignored():
  finder = cast_finder.CastFinder('Nest Hub')
  finder.remove_cast(uuid.uuid4(), 'service', None)
  finder.update_cast(uuid.uuid4(), 'service')
