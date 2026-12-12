"""Tests of CastDevice, which are not covered by the tests of MpdCaster."""

import yarl

from mpdcast_dab.mpdcast import cast_device as device_module
from mpdcast_dab.mpdcast.song import STREAM_TYPE_BUFFERED
from tests.conftest import FakeCastFinder, settle, start_casting, until

RECEIVER_URL = yarl.URL('http://192.168.2.48:8864/cast_receiver/receiver.html')


async def test_load_without_connection():
  device = device_module.CastDevice(RECEIVER_URL, print, print)
  assert not await device.load(yarl.URL('http://192.168.2.48:8000'), STREAM_TYPE_BUFFERED, None, False)


async def test_first_lost_reason_is_kept(caster, fake_mpd, cast_device, monkeypatch):
  monkeypatch.setattr(device_module, 'CAST_READY_TIMEOUT', 0.01)
  await start_casting(caster, fake_mpd, cast_device)
  # the device gets lost, and is not found again
  FakeCastFinder.found = False
  device = caster.device
  device._set_lost(device_module.LostReason.DEVICE_LOST)
  device._set_lost(device_module.LostReason.NO_STATUS)
  assert device.lost_reason == device_module.LostReason.DEVICE_LOST


async def test_zeroconf_is_reused_when_reconnecting(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  zconf = caster.device._zconf
  cast_device.chromecast.report_connection('LOST')
  await until(lambda: caster.cycles == 2)
  await settle()
  assert caster.device._zconf is zconf
