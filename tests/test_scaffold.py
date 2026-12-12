"""Checks of the test scaffold: the fakes work together with MpdCaster."""

from mpdcast_dab.mpdcast import mpd_caster, song
from tests.conftest import MY_IP, settle, start_casting, until


async def test_registers_at_the_cast_device_and_connects_to_mpd(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  chromecast = cast_device.chromecast
  assert chromecast.handlers == [cast_device.controller, cast_device.channel]
  assert chromecast.status_listeners == [caster.device]
  assert chromecast.connection_listeners == [caster.device]
  assert cast_device.controller.status_listeners == [caster.device]
  assert fake_mpd.commands('connect') == [('connect', MY_IP, 6600)]


async def test_casts_a_song_when_mpd_starts_playing(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  fake_mpd.status_data.update(state='play', song='0', songid='1', elapsed='3.0', duration='200.0')
  fake_mpd.current_song = {'file': 'album/song.m4a', 'title': 'Song', 'artist': 'Artist', 'id': '1', 'pos': '0'}
  fake_mpd.notify()
  await until(lambda: cast_device.controller.metadata_updates())

  [(_, url, args)] = cast_device.controller.loads()
  assert url == f'http://{MY_IP}:8000'
  assert args['stream_type'] == song.STREAM_TYPE_BUFFERED
  [(_, title, artist, _, custom_data)] = cast_device.controller.metadata_updates()
  assert (title, artist) == ('Song', 'Artist')
  assert custom_data == {'progress': {'elapsed': 3.0, 'duration': 200.0, 'seekable': True}}


async def test_does_not_cast_without_playback(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  fake_mpd.notify(['mixer'])
  await settle()
  assert cast_device.controller.loads() == []
