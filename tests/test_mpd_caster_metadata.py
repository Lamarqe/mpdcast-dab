"""Tests of the song details (metadata) sent to the cast device, for the different sources."""

import asyncio

import aiohttp
import logging
import types

import mpd.base
import pytest

from mpdcast_dab.mpdcast import cast_device as device_module
from mpdcast_dab.mpdcast import metadata, mpd_caster
from mpdcast_dab.mpdcast.cast_data import DEFAULT_IMAGE, CastData
from mpdcast_dab.mpdcast.song import Song
from tests.conftest import (DAB_STATION, patch_sources, LOCAL_SONG, WEB_RADIO, set_playing, settle, start_casting,
                            start_playing, until)

TVH_CHANNEL = {'file': 'http://192.168.2.48:9981/stream/channelname/BAYERN%203', 'id': '41', 'pos': '4'}


class FakeTvheadendChannel:
  """Replaces TvheadendChannel: channels maps stream URLs to the details of their current show."""
  channels: dict = {}

  def __init__(self, song_url):
    self.song_url = song_url
    self.details = FakeTvheadendChannel.channels.get(song_url)

  async def initialize(self):
    return self.details is not None

  async def fill_cast_data(self, cast_data):
    cast_data.title, cast_data.artist, cast_data.image_url = self.details['show']
    return True

  def get_show_progress(self):
    return self.details.get('progress')

  def get_remaining_show_time(self):
    return self.details.get('remaining')

  async def image_url(self):
    if isinstance(self.details, Exception):
      raise self.details
    return self.details.get('logo') if self.details else None


class FakeDabserverStation:
  """Replaces DabserverStation: stations maps stream URLs to station details; label / image changes on events."""
  stations: dict = {}

  def __init__(self, song_url, logo_url=None):
    self.song_url = song_url
    self.details = FakeDabserverStation.stations.get(song_url)

  async def initialize(self):
    return self.details is not None

  def fill_cast_data(self, cast_data):
    cast_data.title = self.details['name']
    cast_data.artist = self.details['label']
    cast_data.image_url = self.details['image']
    return True

  async def new_label(self):
    await self.details['label_changed'].wait()
    self.details['label_changed'].clear()

  async def new_image(self):
    await self.details['image_changed'].wait()
    self.details['image_changed'].clear()

  async def logo_url(self):
    return self.details.get('logo') if self.details else None


@pytest.fixture(autouse=True)
def fake_sources(caster, monkeypatch):
  # (after the caster fixture, which replaces the sources by ones without any station)
  FakeTvheadendChannel.channels = {}
  FakeDabserverStation.stations = {}
  patch_sources(monkeypatch, FakeTvheadendChannel, FakeDabserverStation)


def sent_details(device, index=-1):
  _, title, artist, image_url, custom_data = device.controller.metadata_updates()[index]
  return title, artist, image_url, custom_data


async def test_local_song(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG, elapsed='12.5', duration='161.17')
  assert sent_details(cast_device) == ('Jingle Bells', 'Michael Buble', DEFAULT_IMAGE,
                                       {'progress': {'elapsed': 12.5, 'duration': 161.17, 'seekable': True}})


@pytest.mark.parametrize('tags, title', [
  ({'name': 'Name from playlist'}, 'Name from playlist'),
  ({}, ''),
])
async def test_local_song_without_title(caster, fake_mpd, cast_device, tags, title):
  song = {'file': 'Music/untagged.mp3', 'id': '7', 'pos': '0', **tags}
  fake_mpd.pictures[song['file']] = {'type': 'image/jpeg', 'binary': b'JPEG'}
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, song)
  assert sent_details(cast_device)[:3] == (title, '', DEFAULT_IMAGE)
  # the cover is only read for songs with artist
  assert fake_mpd.commands('readpicture') == []


async def test_failing_mpd_command_while_reading_the_details(caster, fake_mpd, cast_device, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  # the initial load reads the cover successfully, reading the details of the song fails
  original_readpicture = fake_mpd.readpicture
  async def readpicture(uri):
    if fake_mpd.commands('readpicture'):
      raise mpd.base.CommandError('No such file')
    return await original_readpicture(uri)
  fake_mpd.readpicture = readpicture
  with caplog.at_level(logging.WARNING):
    await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  assert 'Failed to read the song details from MPD: No such file' in caplog.text
  # the details are sent anyway (without progress)
  assert sent_details(cast_device) == ('Jingle Bells', 'Michael Buble', DEFAULT_IMAGE, None)


@pytest.mark.parametrize('tags, title, artist', [
  ({'name': 'Example Radio', 'title': 'Artist - Track'}, 'Artist - Track', 'Example Radio'),
  ({'name': 'Example Radio', 'title': 'Example Radio'}, 'Example Radio', ''),
  ({'name': 'Example Radio'}, 'Example Radio', ''),
  ({'title': 'Artist - Track'}, 'Artist - Track', ''),
])
async def test_web_radio_with_icy_tags(caster, fake_mpd, cast_device, tags, title, artist):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, {'file': 'https://stream.example.com/radio', 'id': '31', 'pos': '3',
                                              **tags})
  assert sent_details(cast_device) == (title, artist, DEFAULT_IMAGE, None)


async def test_tvheadend_show(caster, fake_mpd, cast_device):
  FakeTvheadendChannel.channels[TVH_CHANNEL['file']] = {
    'show': ('Bayern 3 am Wochenende', 'Mit Jasmin Leuxner', 'http://tvh/imagecache/357'),
    'progress': (8817.0, 14400.0), 'remaining': 5583}
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, TVH_CHANNEL)
  assert sent_details(cast_device) == ('Bayern 3 am Wochenende', 'Mit Jasmin Leuxner', 'http://tvh/imagecache/357',
                                       {'progress': {'elapsed': 8817.0, 'duration': 14400.0, 'seekable': False}})
  # shows are not seekable: no seek detection
  assert caster._sent_position is None


async def test_tvheadend_next_show_is_sent_after_the_end_of_the_current_one(caster, fake_mpd, cast_device):
  details = {'show': ('First show', '', 'http://tvh/logo'), 'remaining': -10}
  FakeTvheadendChannel.channels[TVH_CHANNEL['file']] = details
  await start_casting(caster, fake_mpd, cast_device)
  set_playing(fake_mpd, TVH_CHANNEL)
  # the update is scheduled 10 s after the end of the show (here: right away)
  fake_mpd.notify()
  await until(lambda: cast_device.controller.metadata_updates())
  details.update(show=('Second show', '', 'http://tvh/logo'), remaining=None)
  await until(lambda: sent_details(cast_device)[0] == 'Second show')


async def test_tvheadend_channel_without_epg(caster, fake_mpd, cast_device):
  FakeTvheadendChannel.channels[TVH_CHANNEL['file']] = {'show': ('BAYERN 3', '', 'http://tvh/logo')}
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, TVH_CHANNEL)
  assert sent_details(cast_device) == ('BAYERN 3', '', 'http://tvh/logo', None)
  # no further update without EPG
  await settle()
  assert len(cast_device.controller.metadata_updates()) == 1


def dab_station(**details):
  return {'name': 'Schwarzwaldradio', 'label': '', 'image': 'http://192.168.2.48:8864/logo/5C/Schwarzwaldradio',
          'label_changed': asyncio.Event(), 'image_changed': asyncio.Event(), **details}


async def test_dab_station_with_label_and_image_updates(caster, fake_mpd, cast_device, caplog):
  station = dab_station()
  FakeDabserverStation.stations[DAB_STATION['file']] = station
  await start_casting(caster, fake_mpd, cast_device)
  with caplog.at_level(logging.INFO):
    await start_playing(fake_mpd, cast_device, DAB_STATION)
  assert 'new DAB station' in caplog.text
  assert sent_details(cast_device) == ('Schwarzwaldradio', '', 'http://192.168.2.48:8864/logo/5C/Schwarzwaldradio', None)

  station['label'] = 'Patrick Hernandez - Born To Be Alive'
  station['label_changed'].set()
  await until(lambda: sent_details(cast_device)[1] == 'Patrick Hernandez - Born To Be Alive')

  station['image'] = 'http://dab/image/current/5C/Schwarzwaldradio?1797080730'
  station['image_changed'].set()
  await until(lambda: sent_details(cast_device)[2] == 'http://dab/image/current/5C/Schwarzwaldradio?1797080730')
  assert len(cast_device.controller.loads()) == 1


async def test_dab_updates_end_with_the_next_song(caster, fake_mpd, cast_device):
  station = dab_station()
  FakeDabserverStation.stations[DAB_STATION['file']] = station
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, DAB_STATION)
  source_task = caster._source_task
  await start_playing(fake_mpd, cast_device, WEB_RADIO)
  await settle()
  assert source_task.cancelled()
  updates = len(cast_device.controller.metadata_updates())
  station['label_changed'].set()
  await settle()
  assert len(cast_device.controller.metadata_updates()) == updates


async def test_tvheadend_update_ends_with_the_next_song(caster, fake_mpd, cast_device):
  FakeTvheadendChannel.channels[TVH_CHANNEL['file']] = {'show': ('Show', '', 'http://tvh/logo'), 'remaining': 3600}
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, TVH_CHANNEL)
  show_task = caster._source_task
  await start_playing(fake_mpd, cast_device, WEB_RADIO)
  await settle()
  assert show_task.cancelled()


async def test_details_are_not_sent_without_status_of_the_cast_device(caster, fake_mpd, cast_device,
                                                                       monkeypatch):
  monkeypatch.setattr(device_module, 'CAST_READY_TIMEOUT', 0.01)
  station = dab_station()
  FakeDabserverStation.stations[DAB_STATION['file']] = station
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, DAB_STATION)
  controller = cast_device.controller
  updates = len(controller.metadata_updates())
  cast_device.chromecast.status_event.clear()
  station['label_changed'].set()
  # instead of sending the new label, the connection gets re-established
  await until(lambda: len(cast_device.chromecasts) == 2)
  assert len(controller.metadata_updates()) == updates


def test_send_without_cast_device(caster):
  assert not caster.device.send_cast_data(CastData(title='Song'))
  assert caster.device.sent_cast_data is None


async def test_details_without_cast_device_are_not_sent(caster):
  source = metadata.IcyStreamSource(Song('http://radio', name='Radio'))
  await caster._send_source_details(source, Song('http://radio', name='Radio'))
  assert caster.device.sent_cast_data is None


async def test_disconnect_without_cast_device(caster):
  await caster.device.disconnect()
  assert caster.device.chromecast is None


async def test_failing_source_ends_following_its_changes(caster, fake_mpd, cast_device, caplog, monkeypatch):
  station = dab_station()
  FakeDabserverStation.stations[DAB_STATION['file']] = station
  async def failing_label(self):
    raise aiohttp.ServerDisconnectedError()
  monkeypatch.setattr(FakeDabserverStation, 'new_label', failing_label)
  await start_casting(caster, fake_mpd, cast_device)
  with caplog.at_level(logging.WARNING):
    await start_playing(fake_mpd, cast_device, DAB_STATION)
    await until(lambda: caster._source_task.done())
  assert f"Failed to follow the details of {DAB_STATION['file']}: Server disconnected" in caplog.text
