"""Tests of the sources of the song details, independent of MpdCaster."""

import asyncio
import logging

import aiohttp
import pytest

from mpdcast_dab.mpdcast import dabserver_connector, metadata, tvheadend_connector
from mpdcast_dab.mpdcast.browse import StationLogos
from mpdcast_dab.mpdcast.cast_data import CastData, Progress
from mpdcast_dab.mpdcast.song import Song


@pytest.mark.parametrize('status, progress', [
  ({'elapsed': '12.5', 'duration': '200.0'}, Progress(12.5, 200.0, seekable=True)),
  ({'elapsed': '0.000', 'duration': '200.0'}, Progress(0.0, 200.0, seekable=True)),
  ({'duration': '200.0'}, None),
  ({'elapsed': 'x', 'duration': '200.0'}, None),
  ({'elapsed': '12.5'}, None),
  ({'elapsed': '12.5', 'duration': '0.000'}, None),
])
def test_song_progress(status, progress):
  assert metadata.song_progress(status) == progress


class FailingConnector:
  def __init__(self, song_url, logo_url=None):
    self.song_url = song_url

  async def initialize(self):
    raise aiohttp.ClientConnectionError('Connection refused')

  async def logo_url(self):
    raise aiohttp.ClientConnectionError('Connection refused')


async def test_unreachable_servers_are_no_sources(monkeypatch, caplog):
  monkeypatch.setattr(tvheadend_connector, 'TvheadendChannel', FailingConnector)
  monkeypatch.setattr(dabserver_connector, 'DabserverStation', FailingConnector)
  song = Song('http://192.168.2.48:9981/stream/channelname/X', name='X')
  logos = StationLogos()
  with caplog.at_level(logging.DEBUG):
    source = await metadata.detect_source(song, None, None, logos)
  assert isinstance(source, metadata.IcyStreamSource)
  assert 'TvHeadend is no source of http://192.168.2.48:9981/stream/channelname/X' in caplog.text
  assert 'DAB server is no source of' in caplog.text


async def test_unreachable_dab_server_logo_is_not_cached(monkeypatch):
  class Station:
    reachable = False
    lookups = 0
    def __init__(self, song_url, logo_url=None):
      self.song_url = song_url
    async def logo_url(self):
      Station.lookups += 1
      if not Station.reachable:
        raise aiohttp.ClientConnectionError('Connection refused')
      return 'http://192.168.2.48:8864/logo/5C/Station'
  monkeypatch.setattr(dabserver_connector, 'DabserverStation', Station)
  logos = StationLogos()
  song_file = 'http://192.168.2.48:8864/stream/5C/Station'
  assert await logos.logo(song_file) is None
  Station.reachable = True
  assert await logos.logo(song_file) == 'http://192.168.2.48:8864/logo/5C/Station'
  # found logos are cached
  assert await logos.logo(song_file) == 'http://192.168.2.48:8864/logo/5C/Station'
  assert Station.lookups == 2


async def test_source_without_changes():
  source = metadata.IcyStreamSource(Song('http://radio', name='Radio'))
  with pytest.raises(TimeoutError):
    async with asyncio.timeout(0.01):
      await source.changed()
  source.close()


class Station:
  """DAB station whose label / image changes are triggered by the test."""
  def __init__(self):
    self.label_changed = asyncio.Event()
    self.image_changed = asyncio.Event()
    self.label_error: Exception | None = None

  async def new_label(self):
    await self.label_changed.wait()
    self.label_changed.clear()
    if self.label_error:
      raise self.label_error

  async def new_image(self):
    await self.image_changed.wait()
    self.image_changed.clear()


async def test_dab_source_reports_label_and_image_changes():
  station = Station()
  source = metadata.DabSource(station)
  waiting = asyncio.create_task(source.changed())
  await asyncio.sleep(0)
  station.image_changed.set()
  await waiting
  waiting = asyncio.create_task(source.changed())
  await asyncio.sleep(0)
  station.label_changed.set()
  await waiting
  source.close()


async def test_dab_source_errors_are_raised():
  station = Station()
  station.label_error = aiohttp.ClientPayloadError('connection closed')
  source = metadata.DabSource(station)
  station.label_changed.set()
  with pytest.raises(aiohttp.ClientPayloadError):
    await source.changed()
  source.close()


def test_closing_a_dab_source_without_changes():
  metadata.DabSource(Station()).close()


async def test_local_song_without_artist_has_no_cover():
  class Mpd:
    async def status(self):
      return {}
  cast_data = CastData()
  await metadata.LocalSongSource(Song('untagged.mp3'), Mpd(), None).fill(cast_data)
  assert (cast_data.title, cast_data.artist, cast_data.progress) == ('', '', None)
