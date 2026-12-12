"""Tests of the lifecycle of MpdCaster: discovery, connections to cast device and MPD, stopping."""

import asyncio
import logging

import mpd.base
import pytest

from mpdcast_dab.mpdcast import cast_device as device_module
from mpdcast_dab.mpdcast import mpd_caster
from mpdcast_dab.mpdcast.local_media_player import APP_LOCAL
from tests.conftest import FakeCastFinder, LOCAL_SONG, set_playing, settle, start_casting, start_playing, until
from tests.fakes import FakeChromecast


async def test_stop_before_start_does_nothing(caster):
  await caster.stop()


async def test_stop_while_waiting_for_the_cast_device(caster, cast_device):
  FakeCastFinder.found = False
  await caster.start()
  await settle()
  await caster.stop()
  [finder] = FakeCastFinder.instances
  assert finder.cancelled
  assert cast_device.chromecast is None


async def test_stop_while_casting(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  cast_device.chromecast.set_status(APP_LOCAL)
  await caster.stop()
  assert ('quit_app',) in cast_device.chromecast.calls
  assert ('disconnect',) in fake_mpd.calls
  # mpdcast stops MPD when it gets stopped
  assert fake_mpd.commands('stop') == [('stop',)]


async def test_failing_mpd_stop_when_stopping(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  fake_mpd.failures['stop'] = mpd.base.ConnectionError('Connection lost')
  with caplog.at_level(logging.WARNING):
    await caster.stop()
  assert 'Failed to stop MPD: Connection lost' in caplog.text


async def test_retries_to_connect_to_mpd(caster, fake_mpd, cast_device, monkeypatch, caplog):
  monkeypatch.setattr(mpd_caster, 'MPD_RETRY_DELAY', 0.01)
  fake_mpd.failures['connect'] = ConnectionRefusedError(111, 'Connect call failed')
  with caplog.at_level(logging.ERROR):
    await caster.start()
    await until(lambda: len(fake_mpd.commands('connect')) >= 2)
  assert 'Connection to MPD at 192.168.2.48:6600 failed: [Errno 111] Connect call failed. Retrying' in caplog.text
  # the cast device is registered once only
  assert len(cast_device.chromecasts) == 1
  del fake_mpd.failures['connect']
  await until(lambda: fake_mpd.connected and fake_mpd.commands('status'))


async def test_mpd_error_without_message(caster, fake_mpd, cast_device, monkeypatch, caplog):
  monkeypatch.setattr(mpd_caster, 'MPD_RETRY_DELAY', 0.01)
  fake_mpd.failures['connect'] = mpd.base.ConnectionError()
  with caplog.at_level(logging.ERROR):
    await caster.start()
    await until(lambda: fake_mpd.commands('connect'))
    await settle()
  assert 'failed: ConnectionError. Retrying' in caplog.text


async def test_quits_a_running_app_when_registering(caster, fake_mpd, cast_device):
  cast_device.next_chromecast = lambda: FakeChromecast(app_id='OTHER_APP')
  await start_casting(caster, fake_mpd, cast_device)
  assert ('quit_app',) in cast_device.chromecast.calls


async def test_idle_cast_device_is_not_quit(caster, fake_mpd, cast_device):
  # (the fake cast device is idle by default)
  await start_casting(caster, fake_mpd, cast_device)
  assert ('quit_app',) not in cast_device.chromecast.calls


async def test_registers_without_status_of_the_cast_device(caster, fake_mpd, cast_device, monkeypatch):
  monkeypatch.setattr(device_module, 'CAST_READY_TIMEOUT', 0.01)
  cast_device.next_chromecast = lambda: FakeChromecast(ready=False)
  await start_casting(caster, fake_mpd, cast_device)
  assert ('wait', 0.01) in cast_device.chromecast.calls
  assert ('quit_app',) not in cast_device.chromecast.calls


async def test_ignores_a_playback_running_at_startup(caster, fake_mpd, cast_device):
  set_playing(fake_mpd, LOCAL_SONG)
  await start_casting(caster, fake_mpd, cast_device)
  fake_mpd.notify()
  await settle()
  assert cast_device.controller.loads() == []
  # a new playback after stopping is cast
  fake_mpd.status_data['state'] = 'stop'
  fake_mpd.notify()
  await settle()
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  assert len(cast_device.controller.loads()) == 1


async def test_new_playback_after_startup_is_cast_only_on_the_next_mpd_change(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  set_playing(fake_mpd, LOCAL_SONG)
  await settle()
  # MPD reports changes only (no initial event), see FakeMPDClient
  assert cast_device.controller.loads() == []
  fake_mpd.notify()
  await until(lambda: cast_device.controller.loads())


async def test_lost_cast_device_is_rediscovered(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  lost_chromecast = cast_device.chromecast
  with caplog.at_level(logging.WARNING):
    lost_chromecast.report_connection('LOST')
    await until(lambda: len(cast_device.chromecasts) == 2)
  assert 'Connection to cast device lost' in caplog.text
  assert ('disconnect', device_module.CAST_DISCONNECT_TIMEOUT) in lost_chromecast.calls
  # the new casting cycle started (it resets the state of the lost connection)
  await until(lambda: caster.cycles == 2)
  await settle()
  # the playback which was running when the cast device got lost is not cast again
  loads = len(cast_device.controller.loads())
  fake_mpd.notify()
  await settle()
  assert len(cast_device.controller.loads()) == loads


async def test_other_connection_states_are_ignored(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  cast_device.chromecast.report_connection('CONNECTED')
  await settle()
  assert len(cast_device.chromecasts) == 1


async def test_playback_started_while_the_cast_device_was_lost_is_cast(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  FakeCastFinder.found = False
  cast_device.chromecast.report_connection('LOST')
  await until(lambda: cast_device.chromecast.calls and cast_device.chromecast.calls[-1][0] == 'disconnect')
  await settle()
  set_playing(fake_mpd, LOCAL_SONG)
  FakeCastFinder.found = True
  # the finder waits forever: replace it by a new search
  for finder in FakeCastFinder.instances:
    finder.cancel()
  await caster.stop()
  await caster.start()
  await until(lambda: len(cast_device.chromecasts) == 2 and len(fake_mpd.commands('status')) >= 2)
  fake_mpd.notify()
  await until(lambda: cast_device.controller.loads())


async def test_disconnect_timeout_of_the_lost_device(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  cast_device.chromecast.disconnect_error = TimeoutError()
  with caplog.at_level(logging.WARNING):
    cast_device.chromecast.report_connection('LOST')
    await until(lambda: len(cast_device.chromecasts) == 2)
  assert 'Timeout while disconnecting from the cast device' in caplog.text


async def test_lost_mpd_connection_stops_casting(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  cast_device.chromecast.set_status(APP_LOCAL)
  status_queries = len(fake_mpd.commands('status'))
  fake_mpd.fail()
  await until(lambda: ('quit_app',) in cast_device.chromecast.calls)
  # the casting continues with the next MPD connection (the fake client stays connected)
  await until(lambda: len(fake_mpd.commands('status')) > status_queries)
  assert len(fake_mpd.commands('connect')) == 1


async def test_ended_idle_continues_casting(caster, fake_mpd, cast_device):
  # BEHAVIOR: if the idle iteration ends without error, the app keeps running and a new cycle starts
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  cast_device.chromecast.set_status(APP_LOCAL)
  status_queries = len(fake_mpd.commands('status'))
  fake_mpd.end_idle()
  await until(lambda: len(fake_mpd.commands('status')) > status_queries)
  await settle()
  assert ('quit_app',) not in cast_device.chromecast.calls


async def test_unexpected_errors_end_casting(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  fake_mpd.fail(RuntimeError('unexpected'))
  await until(lambda: caster._main_task.done())
  with pytest.raises(RuntimeError):
    caster._main_task.result()
  caster._main_task = None


async def test_app_closed_on_the_cast_device_stops_mpd(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  with caplog.at_level(logging.INFO):
    cast_device.chromecast.report_status('BACKDROP')
    await until(lambda: fake_mpd.commands('stop'))
  assert 'Cast receiver app got closed on the cast device. Stopping MPD.' in caplog.text
  # the playback is not cast again until MPD stopped
  fake_mpd.notify()
  await settle()
  assert len(cast_device.controller.loads()) == 1


async def test_app_closed_while_not_casting_is_ignored(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  cast_device.chromecast.report_status('BACKDROP')
  await settle()
  assert fake_mpd.commands('stop') == []


async def test_own_app_status_is_no_close(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  cast_device.chromecast.report_status(APP_LOCAL)
  await settle()
  assert fake_mpd.commands('stop') == []


async def test_failing_mpd_stop_is_logged(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  fake_mpd.failures['stop'] = mpd.base.CommandError('stop failed')
  with caplog.at_level(logging.WARNING):
    cast_device.chromecast.report_status('BACKDROP')
    await until(lambda: 'Failed to stop MPD: stop failed' in caplog.text)


def test_status_listener_callbacks_without_loop(caster):
  # callbacks of pychromecast before the caster got started (and connected) are ignored
  caster.device.new_cast_status(type('Status', (), {'app_id': 'OTHER'})())
  caster.device.new_connection_status(type('Status', (), {'status': 'LOST'})())
  caster.device.new_media_status(type('Status', (), {'media_session_id': 3})())
  caster._on_receiver_command(None)
  assert not caster.device.lost.is_set()


async def test_media_status_without_session(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  previous_session = caster.device.expect_new_media_session()
  caster.device.new_media_status(type('Status', (), {'media_session_id': None})())
  await settle()
  assert caster.device.expect_new_media_session() == previous_session
  caster.device.load_media_failed(1, 104)


def test_routes(caster, tmp_path):
  routes = caster.get_routes(str(tmp_path))
  paths = [getattr(route, 'prefix', None) or route.path for route in routes]
  assert paths == ['/mpd_image/{song_path:.+}', '/cast_receiver', '/picons']
  assert caster._station_logos.picons_dir == tmp_path / mpd_caster.PICONS_DIR
