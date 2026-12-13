"""Tests of casting the MPD playback: loading, reloading, pausing, stopping the stream on the cast device."""

import asyncio
import logging

import mpd.base
import pytest
import yarl
from aiohttp import web
from aiohttp.test_utils import TestServer

from mpdcast_dab.mpdcast.cast_data import DEFAULT_IMAGE
from mpdcast_dab.mpdcast import cast_device as device_module
from mpdcast_dab.mpdcast import mpd_caster, song
from mpdcast_dab.mpdcast.local_media_player import APP_LOCAL
from tests.conftest import (DAB_STATION, LOCAL_SONG, MY_IP, MY_PORT, WEB_RADIO, FakeCastFinder, set_playing,
                            settle, start_casting, start_playing, until)
from tests.fakes import FakeChromecast

# the fixture replaces it, keep the original for its own tests
ORIGINAL_WAIT_FOR_STREAM = device_module.wait_for_stream


def load_args(device, index=-1):
  return device.controller.loads()[index][2]


async def test_load_with_the_song_details(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  with caplog.at_level(logging.INFO):
    await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  assert cast_device.controller.calls[0] == ('update_local_receiver_path',)
  args = load_args(cast_device)
  assert args['content_type'] == 'audio/mpga'
  assert args['metadata']['title'] == 'Jingle Bells'
  assert args['metadata']['artist'] == 'Michael Buble'
  assert args['metadata']['images'] == [{'url': DEFAULT_IMAGE, 'height': None, 'width': None}]
  assert 'Stream loaded on the cast device: waited 0.0 s for the MPD stream' in caplog.text


async def test_load_with_cover(caster, fake_mpd, cast_device):
  fake_mpd.pictures[LOCAL_SONG['file']] = {'type': 'image/jpeg', 'binary': b'JPEG'}
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  cover = f'http://{MY_IP}:{MY_PORT}/mpd_image/Christmas/Michael%20Buble%20-%2002%20-%20Jingle%20Bells.m4a'
  assert load_args(cast_device)['metadata']['images'][0]['url'] == cover
  assert cast_device.controller.metadata_updates()[-1][3] == cover


async def test_load_of_a_radio_station(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, WEB_RADIO)
  args = load_args(cast_device)
  assert args['stream_type'] == song.STREAM_TYPE_LIVE
  assert (args['metadata']['title'], args['metadata']['artist']) == ('Artist - Track', 'Example Radio')
  radio_image = f'http://{MY_IP}:{MY_PORT}/cast_receiver/res/radio.png'
  assert args['metadata']['images'][0]['url'] == radio_image


async def test_load_without_current_song(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  fake_mpd.status_data['state'] = 'play'
  fake_mpd.notify()
  await until(lambda: cast_device.controller.loads())
  assert load_args(cast_device)['title'] == 'Streaming MPD'
  assert 'metadata' not in load_args(cast_device)


async def test_load_when_the_cover_cannot_be_read(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  fake_mpd.failures['readpicture'] = mpd.base.CommandError('No such file')
  with caplog.at_level(logging.WARNING):
    await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  assert 'Failed to read the song details: No such file' in caplog.text
  assert load_args(cast_device)['title'] == 'Streaming MPD'


async def test_stream_url_of_a_local_mpd(mpd_conf, fake_mpd, cast_device, monkeypatch):
  async def stream_available(url):
    return True
  monkeypatch.setattr(device_module, 'wait_for_stream', stream_available)
  caster = mpd_caster.MpdCaster(mpd_conf, MY_IP, MY_PORT, 'localhost')
  assert caster.initialize()
  try:
    await start_casting(caster, fake_mpd, cast_device)
    await start_playing(fake_mpd, cast_device, LOCAL_SONG)
    assert cast_device.controller.loads()[0][1] == f'http://{MY_IP}:8000'
    assert fake_mpd.commands('connect') == [('connect', 'localhost', 6600)]
  finally:
    await caster.stop()


async def test_load_timeout(caster, fake_mpd, cast_device, monkeypatch, caplog):
  monkeypatch.setattr(device_module, 'CAST_LOAD_TIMEOUT', 0.05)
  await start_casting(caster, fake_mpd, cast_device)
  cast_device.controller.auto_session = False
  set_playing(fake_mpd, LOCAL_SONG)
  with caplog.at_level(logging.WARNING):
    fake_mpd.notify()
    await until(lambda: 'Timeout while waiting for the cast device to load the stream' in caplog.text)
  await settle()
  assert cast_device.controller.metadata_updates() == []
  # the next MPD change tries again
  cast_device.controller.auto_session = True
  fake_mpd.notify()
  await until(lambda: cast_device.controller.metadata_updates())
  assert len(cast_device.controller.loads()) == 2


async def test_waits_for_a_new_media_session(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  cast_device.controller.auto_session = False
  fake_mpd.status_data['state'] = 'pause'
  fake_mpd.notify()
  await settle()
  fake_mpd.status_data['state'] = 'play'
  fake_mpd.notify()
  await until(lambda: len(cast_device.controller.loads()) == 2)
  # a status of the previous session does not end the waiting
  cast_device.controller.report_media_session(cast_device.controller.session_id)
  await settle()
  updates = len(cast_device.controller.metadata_updates())
  cast_device.controller.report_media_session()
  await until(lambda: len(cast_device.controller.metadata_updates()) > updates)


async def test_resume_after_pause_reloads_the_stream(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  fake_mpd.status_data['state'] = 'pause'
  fake_mpd.notify()
  await until(lambda: cast_device.channel.states and cast_device.channel.states[-1].paused)
  assert len(cast_device.controller.loads()) == 1
  with caplog.at_level(logging.INFO):
    await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  assert 'Reloading the stream on the cast device' in caplog.text
  assert len(cast_device.controller.loads()) == 2
  # the reload keeps the details of the current song, the receiver path is registered once
  assert load_args(cast_device)['metadata']['title'] == 'Jingle Bells'
  assert cast_device.controller.calls.count(('update_local_receiver_path',)) == 1


async def test_stop_quits_the_app(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  cast_device.chromecast.set_status(APP_LOCAL)
  fake_mpd.status_data['state'] = 'stop'
  fake_mpd.notify()
  await until(lambda: ('quit_app',) in cast_device.chromecast.calls)
  # the next playback starts the app again
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  assert len(cast_device.controller.loads()) == 2
  assert cast_device.controller.calls.count(('update_local_receiver_path',)) == 2


async def test_new_app_reuses_the_session_id_of_the_previous_app(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  cast_device.chromecast.set_status(APP_LOCAL)
  fake_mpd.status_data['state'] = 'stop'
  fake_mpd.notify()
  await until(lambda: ('quit_app',) in cast_device.chromecast.calls)
  cast_device.controller.report_app_closed()
  # the new app reports media session 1 again: the load is recognized nevertheless
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  assert cast_device.controller.session_id == 1
  assert len(cast_device.controller.loads()) == 2


async def test_stop_quits_the_app_after_a_failed_load(caster, fake_mpd, cast_device, monkeypatch, caplog):
  monkeypatch.setattr(device_module, 'CAST_LOAD_TIMEOUT', 0.05)
  await start_casting(caster, fake_mpd, cast_device)
  cast_device.controller.auto_session = False
  set_playing(fake_mpd, LOCAL_SONG)
  with caplog.at_level(logging.WARNING):
    fake_mpd.notify()
    await until(lambda: 'Timeout while waiting for the cast device to load the stream' in caplog.text)
  # play_media started the app
  cast_device.chromecast.set_status(APP_LOCAL)
  fake_mpd.status_data['state'] = 'stop'
  fake_mpd.notify()
  await until(lambda: ('quit_app',) in cast_device.chromecast.calls)


async def test_stop_without_running_app(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  cast_device.chromecast.set_status('OTHER_APP')
  fake_mpd.status_data['state'] = 'stop'
  fake_mpd.notify()
  await settle()
  assert ('quit_app',) not in cast_device.chromecast.calls


async def test_next_song_updates_the_details(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  next_song = dict(LOCAL_SONG, file='Christmas/03 - Last Christmas.m4a', title='Last Christmas', id='12', pos='2')
  await start_playing(fake_mpd, cast_device, next_song, elapsed='0.5')
  assert len(cast_device.controller.loads()) == 1
  [_, (_, title, _, _, custom_data)] = cast_device.controller.metadata_updates()
  assert title == 'Last Christmas'
  assert custom_data['progress']['elapsed'] == 0.5


async def test_same_song_is_not_sent_again(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  fake_mpd.notify(['mixer'])
  await settle()
  assert len(cast_device.controller.metadata_updates()) == 1


@pytest.mark.parametrize('first, second, second_type', [
  (LOCAL_SONG, WEB_RADIO, song.STREAM_TYPE_LIVE),
  (WEB_RADIO, LOCAL_SONG, song.STREAM_TYPE_BUFFERED),
])
async def test_switch_between_song_and_radio_reloads(caster, fake_mpd, cast_device, first, second, second_type):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, first)
  await start_playing(fake_mpd, cast_device, second)
  assert len(cast_device.controller.loads()) == 2
  assert load_args(cast_device)['stream_type'] == second_type


async def test_reload_only_if_the_stream_type_changed(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  assert await caster._load_stream(reload=True, if_stream_type_changed=True)
  assert len(cast_device.controller.loads()) == 1


async def test_seek_by_another_mpd_client_updates_the_progress(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG, elapsed='10.0')
  # small deviations are no seek
  fake_mpd.status_data['elapsed'] = '11.0'
  fake_mpd.notify(['mixer'])
  await settle()
  assert len(cast_device.controller.metadata_updates()) == 1
  fake_mpd.status_data['elapsed'] = '100.0'
  with caplog.at_level(logging.INFO):
    fake_mpd.notify()
    await until(lambda: len(cast_device.controller.metadata_updates()) == 2)
  assert 'Song position changed to 100.0' in caplog.text
  assert cast_device.controller.metadata_updates()[-1][4]['progress']['elapsed'] == 100.0


@pytest.mark.parametrize('change', [
  {'state': 'pause'},
  {'songid': '99'},
])
async def test_no_seek_detection(caster, fake_mpd, cast_device, change):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG, elapsed='10.0')
  fake_mpd.status_data.update(change, elapsed='100.0')
  fake_mpd.notify(['mixer'])
  await settle()
  assert len(cast_device.controller.metadata_updates()) == 1


async def test_no_seek_detection_without_elapsed_time(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG, elapsed='10.0')
  del fake_mpd.status_data['elapsed']
  fake_mpd.notify(['mixer'])
  await settle()
  assert len(cast_device.controller.metadata_updates()) == 1


@pytest.mark.parametrize('status', [
  {'duration': '0.000'},
  {'duration': 'unknown'},
])
async def test_song_without_duration_has_no_progress(caster, fake_mpd, cast_device, status):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG, **status)
  assert cast_device.controller.metadata_updates()[-1][4] is None
  # and therefore no seek detection
  fake_mpd.status_data['elapsed'] = '100.0'
  fake_mpd.notify(['mixer'])
  await settle()
  assert len(cast_device.controller.metadata_updates()) == 1


async def test_reconnects_if_the_cast_device_does_not_report_its_status(caster, fake_mpd, cast_device,
                                                                         monkeypatch, caplog):
  monkeypatch.setattr(device_module, 'CAST_READY_TIMEOUT', 0.01)
  await start_casting(caster, fake_mpd, cast_device)
  cast_device.chromecast.status_event.clear()
  with caplog.at_level(logging.WARNING):
    set_playing(fake_mpd, LOCAL_SONG)
    fake_mpd.notify()
    await until(lambda: len(cast_device.chromecasts) == 2)
  assert 'No status from the cast device within 0.01 seconds. Reconnecting.' in caplog.text
  # the running playback is cast right away after reconnecting (without further MPD change)
  await until(lambda: caster.cycles == 2)
  await until(lambda: cast_device.controller.loads())


async def test_cast_device_reports_its_status_while_waiting(caster, fake_mpd, cast_device, monkeypatch):
  await start_casting(caster, fake_mpd, cast_device)
  chromecast = cast_device.chromecast
  chromecast.status_event.clear()
  set_playing(fake_mpd, LOCAL_SONG)
  fake_mpd.notify()
  await until(lambda: ('wait', device_module.CAST_READY_TIMEOUT) in chromecast.calls)
  chromecast.status_event.set()
  await until(lambda: cast_device.controller.metadata_updates())


async def test_no_cast_without_cast_device(caster, fake_mpd, cast_device, monkeypatch):
  # the discovery ended without device (eg cancelled): casting continues without device
  async def no_device(self):
    return None
  monkeypatch.setattr(FakeCastFinder, 'find_device', no_device)
  await caster.start()
  await until(lambda: fake_mpd.commands('status'))
  set_playing(fake_mpd, LOCAL_SONG)
  fake_mpd.notify()
  await settle()
  assert cast_device.controller is None
  assert not await caster.device.ready()


@pytest.fixture(name='mpd_stream')
async def fixture_mpd_stream():
  """Local test server for the MPD http stream. delay: time until it delivers data."""
  server_state = {'delay': 0.0, 'status': 200, 'requests': 0}

  async def stream(request):
    server_state['requests'] += 1
    if server_state['status'] != 200:
      return web.Response(status=server_state['status'])
    await asyncio.sleep(server_state['delay'])
    response = web.StreamResponse()
    await response.prepare(request)
    await response.write(b'\xff\xfb' * 100)
    return response

  app = web.Application()
  app.router.add_get('/', stream)
  server = TestServer(app)
  await server.start_server()
  server_state['url'] = yarl.URL(str(server.make_url('/')))
  yield server_state
  await server.close()


async def test_wait_for_stream_data(mpd_stream):
  assert await ORIGINAL_WAIT_FOR_STREAM(mpd_stream['url'])


async def test_wait_for_stream_until_timeout(mpd_stream, monkeypatch, caplog):
  monkeypatch.setattr(device_module, 'STREAM_START_TIMEOUT', 0.3)
  mpd_stream['status'] = 404
  with caplog.at_level(logging.WARNING):
    assert not await ORIGINAL_WAIT_FOR_STREAM(mpd_stream['url'])
  assert mpd_stream['requests'] >= 1
  assert 'did not deliver data within' in caplog.text


async def test_wait_for_stream_retries_unreachable_stream(monkeypatch):
  monkeypatch.setattr(device_module, 'STREAM_START_TIMEOUT', 0.6)
  assert not await ORIGINAL_WAIT_FOR_STREAM(yarl.URL('http://127.0.0.1:1/'))
