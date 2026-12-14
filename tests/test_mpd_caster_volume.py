"""Tests of the volume sync between MPD (mixer_type "null") and the cast device."""

import logging

import mpd.base
import pytest

from mpdcast_dab.mpdcast import cast_device as device_module
from mpdcast_dab.mpdcast.local_media_player import APP_LOCAL
from tests.conftest import LOCAL_SONG, settle, start_casting, start_playing, until
from tests.fakes import FakeChromecast


def cast_volume(level: float | None, control_type: str = 'attenuation'):
  """Lets the cast device report the given volume level from its connection on."""
  def create() -> FakeChromecast:
    chromecast = FakeChromecast()
    chromecast.volume_control_type = control_type
    chromecast.set_volume_level(level, report=False)
    return chromecast
  return create


async def cast_with_volumes(caster, fake_mpd, cast_device, mpd_volume: str | None, level: float | None,
                            control_type: str = 'attenuation'):
  """Starts casting with the given MPD volume (None: no mixer) and volume level of the cast device."""
  cast_device.next_chromecast = cast_volume(level, control_type)
  if mpd_volume is not None:
    fake_mpd.status_data['volume'] = mpd_volume
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  # the receiver app runs (status changes with another app would close it)
  cast_device.chromecast.set_status(APP_LOCAL)
  await settle()


def cast_volume_calls(cast_device):
  return [call for call in cast_device.chromecast.calls if call[0] == 'set_volume']


@pytest.fixture(name='casting')
async def fixture_casting(caster, fake_mpd, cast_device):
  """Casting with MPD volume 80 and cast device volume 40."""
  await cast_with_volumes(caster, fake_mpd, cast_device, '80', 0.4)
  return caster


async def test_mpd_takes_over_the_cast_volume_at_start(casting, fake_mpd, cast_device):
  assert fake_mpd.commands('setvol') == [('setvol', 40)]
  assert cast_volume_calls(cast_device) == []


async def test_equal_volumes_are_not_set_at_start(caster, fake_mpd, cast_device):
  await cast_with_volumes(caster, fake_mpd, cast_device, '40', 0.4)
  assert fake_mpd.commands('setvol') == []
  assert cast_volume_calls(cast_device) == []


async def test_mpd_volume_is_forwarded_to_cast_device(casting, fake_mpd, cast_device):
  fake_mpd.status_data['volume'] = '60'
  fake_mpd.notify(['mixer'])
  await until(lambda: cast_volume_calls(cast_device))
  await settle()
  assert cast_volume_calls(cast_device) == [('set_volume', 0.6)]
  # the confirmation of the cast device is not sent back to MPD
  assert fake_mpd.commands('setvol') == [('setvol', 40)]


async def test_cast_volume_is_forwarded_to_mpd(casting, fake_mpd, cast_device, caplog):
  with caplog.at_level(logging.INFO):
    cast_device.chromecast.set_volume_level(0.25)
    await until(lambda: len(fake_mpd.commands('setvol')) == 2)
    await settle()
  assert fake_mpd.commands('setvol')[-1] == ('setvol', 25)
  assert 'Volume changed on the cast device: 25' in caplog.text
  # the resulting MPD change is not sent back to the cast device
  assert cast_volume_calls(cast_device) == []


async def test_other_status_changes_do_not_forward_the_volume(casting, fake_mpd, cast_device):
  chromecast = cast_device.chromecast
  chromecast.report_status(chromecast.status.app_id)
  await settle()
  assert fake_mpd.commands('setvol') == [('setvol', 40)]


async def test_late_confirmations_are_not_forwarded_to_mpd(casting, fake_mpd, cast_device):
  cast_device.chromecast.confirms_volume = False
  for volume in ('50', '60', '70'):
    fake_mpd.status_data['volume'] = volume
    fake_mpd.notify(['mixer'])
    await until(lambda volume=volume: ('set_volume', int(volume) / 100) in cast_volume_calls(cast_device))
  # the cast device reports the set volumes late and skips one
  cast_device.chromecast.set_volume_level(0.6)
  cast_device.chromecast.set_volume_level(0.7)
  await settle()
  assert fake_mpd.commands('setvol') == [('setvol', 40)]
  # a change on the cast device afterwards is forwarded again
  cast_device.chromecast.set_volume_level(0.5)
  await until(lambda: fake_mpd.commands('setvol')[-1] == ('setvol', 50))


async def test_unconfirmed_volume_expires(casting, fake_mpd, cast_device, monkeypatch):
  monkeypatch.setattr(device_module, 'VOLUME_ECHO_TIMEOUT', 0)
  cast_device.chromecast.confirms_volume = False
  for volume in ('60', '30'):
    fake_mpd.status_data['volume'] = volume
    fake_mpd.notify(['mixer'])
    await until(lambda volume=volume: ('set_volume', int(volume) / 100) in cast_volume_calls(cast_device))
  # 60 was never confirmed: reported after the timeout, it is a change on the cast device
  cast_device.chromecast.set_volume_level(0.6)
  await until(lambda: fake_mpd.commands('setvol')[-1] == ('setvol', 60))


async def test_no_sync_without_mpd_mixer(caster, fake_mpd, cast_device, caplog):
  with caplog.at_level(logging.INFO):
    await cast_with_volumes(caster, fake_mpd, cast_device, None, 0.4)
  assert 'MPD has no volume control (requires mixer_type "null"' in caplog.text
  cast_device.chromecast.set_volume_level(0.25)
  await settle()
  assert fake_mpd.commands('setvol') == []


async def test_no_sync_with_disabled_mpd_mixer(caster, fake_mpd, cast_device):
  await cast_with_volumes(caster, fake_mpd, cast_device, '-1', 0.4)
  cast_device.chromecast.set_volume_level(0.25)
  await settle()
  assert fake_mpd.commands('setvol') == []


async def test_no_sync_with_fixed_cast_volume(caster, fake_mpd, cast_device, caplog):
  with caplog.at_level(logging.INFO):
    await cast_with_volumes(caster, fake_mpd, cast_device, '80', 1.0, control_type='fixed')
  assert 'the volume of the cast device is unknown or fixed' in caplog.text
  fake_mpd.status_data['volume'] = '60'
  fake_mpd.notify(['mixer'])
  await settle()
  assert fake_mpd.commands('setvol') == []
  assert cast_volume_calls(cast_device) == []


async def test_no_sync_without_cast_volume(caster, fake_mpd, cast_device):
  await cast_with_volumes(caster, fake_mpd, cast_device, '80', None)
  fake_mpd.status_data['volume'] = '60'
  fake_mpd.notify(['mixer'])
  await settle()
  assert fake_mpd.commands('setvol') == []
  assert cast_volume_calls(cast_device) == []


async def test_no_sync_when_not_casting(casting, fake_mpd, cast_device):
  fake_mpd.status_data['state'] = 'stop'
  fake_mpd.notify()
  await until(lambda: ('quit_app',) in cast_device.chromecast.calls)
  fake_mpd.status_data['volume'] = '60'
  fake_mpd.notify(['mixer'])
  cast_device.chromecast.set_volume_level(0.25)
  await settle()
  assert fake_mpd.commands('setvol') == [('setvol', 40)]
  assert cast_volume_calls(cast_device) == []


async def test_failing_setvol_is_logged(casting, fake_mpd, cast_device, caplog):
  fake_mpd.failures['setvol'] = mpd.base.CommandError('problems setting volume')
  with caplog.at_level(logging.WARNING):
    cast_device.chromecast.set_volume_level(0.25)
    await until(lambda: 'Failed to set the MPD volume: problems setting volume' in caplog.text)
