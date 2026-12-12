"""Tests of the TvHeadend connector, against a local test server with the TvHeadend API."""

import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from mpdcast_dab.mpdcast import tvheadend_connector as tvh
from mpdcast_dab.mpdcast.cast_data import CastData

CHANNEL = {'uuid': 'c0ffee', 'name': 'BAYERN 3', 'number': 3, 'icon_public_url': 'imagecache/357'}
SHOW = {'eventId': 1, 'channelUuid': 'c0ffee', 'start': 1000, 'stop': 4600,
        'title': 'Bayern 3 am Wochenende', 'subtitle': 'Mit Jasmin Leuxner'}
NOW = 2000


class TvheadendServer:
  """Local test server with the used part of the TvHeadend API. Records the posted form data."""

  def __init__(self) -> None:
    self.channels = [CHANNEL]
    self.shows = [SHOW]
    self.channel_requests: list[dict] = []
    self.epg_requests: list[dict] = []
    self.server: TestServer | None = None

  async def channel_grid(self, request: web.Request) -> web.Response:
    form = dict(await request.post())
    self.channel_requests.append(form)
    [name_filter, _] = json.loads(form['filter'])
    entries = [channel for channel in self.channels
               if name_filter['value'] in str(channel.get(name_filter['field']))]
    return web.json_response({'entries': entries})

  async def epg_grid(self, request: web.Request) -> web.Response:
    self.epg_requests.append(dict(await request.post()))
    return web.json_response({'entries': self.shows} if self.shows is not None else {})

  def url(self, path: str) -> str:
    assert self.server
    return str(self.server.make_url(path))


@pytest.fixture(name='server')
async def fixture_server(monkeypatch):
  monkeypatch.setattr(tvh.time, 'time', lambda: NOW)
  tvheadend = TvheadendServer()
  app = web.Application()
  app.router.add_post('/api/channel/grid', tvheadend.channel_grid)
  app.router.add_post('/api/epg/events/grid', tvheadend.epg_grid)
  tvheadend.server = TestServer(app)
  await tvheadend.server.start_server()
  yield tvheadend
  await tvheadend.server.close()


@pytest.mark.parametrize('link, field, value', [
  ('channelname/BAYERN%203', 'name', 'BAYERN 3'),
  ('channelnumber/3', 'number', '3'),
  ('channel/c0ffee', 'uuid', 'c0ffee'),
])
async def test_finds_the_radio_channel(server, link, field, value):
  channel = tvh.TvheadendChannel(server.url('/stream/' + link))
  assert await channel.initialize()
  [request] = server.channel_requests
  assert json.loads(request['filter']) == [{'type': 'string', 'value': value, 'field': field},
                                           {'type': 'string', 'value': 'Radio', 'field': 'tags'}]
  assert (request['start'], request['limit'], request['sort'], request['dir']) == ('0', '1', 'name', 'ASC')
  assert channel.name() == 'BAYERN 3'


async def test_channel_name_must_match_exactly(server):
  # the server filters by substring: "BAYERN" also finds "BAYERN 3"
  assert not await tvh.TvheadendChannel(server.url('/stream/channelname/BAYERN')).initialize()


@pytest.mark.parametrize('path', ['/stream/channelname', '/stream/unknown/BAYERN%203', '/other/channelname/X',
                                  '/stream/channelname/BAYERN%203/x'])
async def test_other_urls_are_no_tvheadend_channels(server, path):
  assert not await tvh.TvheadendChannel(server.url(path)).initialize()
  assert server.channel_requests == []


async def test_cast_data_of_the_current_show(server):
  channel = tvh.TvheadendChannel(server.url('/stream/channelname/BAYERN%203'))
  assert await channel.initialize()
  cast_data = CastData()
  assert await channel.fill_cast_data(cast_data)
  assert cast_data.title == 'Bayern 3 am Wochenende'
  assert cast_data.artist == 'Mit Jasmin Leuxner'
  assert cast_data.image_url == server.url('/imagecache/357')
  [request] = server.epg_requests
  assert (request['mode'], request['channel'], request['limit']) == ('now', 'c0ffee', '1')
  assert channel.get_remaining_show_time() == 4600 - NOW
  assert channel.get_show_progress() == (NOW - 1000, 3600.0)


async def test_cast_data_without_epg(server):
  server.shows = []
  channel = tvh.TvheadendChannel(server.url('/stream/channelname/BAYERN%203'))
  assert await channel.initialize()
  cast_data = CastData()
  assert await channel.fill_cast_data(cast_data)
  assert cast_data.title == 'BAYERN 3'
  assert channel.get_remaining_show_time() is None
  assert channel.get_show_progress() is None


async def test_show_without_titles(server):
  server.shows = [{'eventId': 1, 'channelUuid': 'c0ffee', 'start': 1000, 'stop': 4600}]
  channel = tvh.TvheadendChannel(server.url('/stream/channelname/BAYERN%203'))
  assert await channel.initialize()
  cast_data = CastData(title='old', artist='old')
  assert await channel.fill_cast_data(cast_data)
  assert (cast_data.title, cast_data.artist) == ('old', 'old')


async def test_epg_response_without_entries(server):
  server.shows = None
  channel = tvh.TvheadendChannel(server.url('/stream/channelname/BAYERN%203'))
  assert await channel.current_show() is None


async def test_show_with_invalid_times_has_no_progress(server):
  server.shows = [dict(SHOW, stop=1000)]
  channel = tvh.TvheadendChannel(server.url('/stream/channelname/BAYERN%203'))
  assert await channel.fill_cast_data(CastData()) is False
  assert await channel.initialize()
  assert await channel.fill_cast_data(CastData())
  assert channel.get_show_progress() is None


async def test_default_images(server):
  server.channels = [dict(CHANNEL, icon_public_url=None)]
  del server.channels[0]['icon_public_url']
  channel = tvh.TvheadendChannel(server.url('/stream/channelname/BAYERN%203'))
  # image_url initializes the channel itself
  assert await channel.image_url() == server.url('/static/img/logobig.png')


async def test_unknown_channel(server):
  channel = tvh.TvheadendChannel(server.url('/stream/channelname/UNKNOWN'))
  assert await channel.image_url() is None
  assert await channel.current_show() is None
  cast_data = CastData()
  assert await channel.initialize() is False
  # initialized, but no channel: generic radio image (the name is not known)
  with pytest.raises(AssertionError):
    await channel.fill_cast_data(cast_data)
  assert cast_data.image_url == 'https://www.radio.de/assets/images/app-stores/square_512x512_playstore.png'
