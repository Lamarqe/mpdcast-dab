"""Tests of the DAB server connector, against a local test server with the DAB server API."""

import asyncio

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from mpdcast_dab.mpdcast import dabserver_connector as dab
from mpdcast_dab.mpdcast.cast_data import CastData

NOW = 1797080730


class DabServer:
  """
  Local test server with the label / image routes of the DAB server.
  responses: path -> list of (status, text), the last one is repeated.
  """

  def __init__(self) -> None:
    self.responses: dict[str, list[tuple[int, str]]] = {}
    self.requests: list[str] = []
    self.disconnect = False
    self.delay = 0.0
    self.server: TestServer | None = None

  async def handle(self, request: web.Request) -> web.StreamResponse:
    path = request.path
    self.requests.append(path)
    if self.delay:
      await asyncio.sleep(self.delay)
    if self.disconnect:
      assert request.transport
      request.transport.close()
      return web.Response()
    responses = self.responses.get(path, [(404, '')])
    status, text = responses.pop(0) if len(responses) > 1 else responses[0]
    return web.Response(status=status, text=text)

  def url(self, path: str) -> str:
    assert self.server
    return str(self.server.make_url(path))


@pytest.fixture(name='server')
async def fixture_server(monkeypatch):
  monkeypatch.setattr(dab.time, 'time', lambda: NOW)
  dab_server = DabServer()
  app = web.Application()
  app.router.add_get('/{path:.*}', dab_server.handle)
  dab_server.server = TestServer(app)
  await dab_server.server.start_server()
  yield dab_server
  await dab_server.server.close()


async def test_station_with_label(server):
  server.responses['/label/current/5C/Schwarzwaldradio'] = [(200, 'Born To Be Alive')]
  station = dab.DabserverStation(server.url('/stream/5C/Schwarzwaldradio'), 'http://logo')
  assert await station.initialize()
  assert (station.channel_name, station.station_name) == ('5C', 'Schwarzwaldradio')
  cast_data = CastData()
  assert station.fill_cast_data(cast_data)
  assert (cast_data.title, cast_data.artist, cast_data.image_url) == ('Schwarzwaldradio', 'Born To Be Alive',
                                                                      'http://logo')


async def test_station_without_label_yet(server):
  station = dab.DabserverStation(server.url('/stream/5C/Schwarzwaldradio'))
  assert await station.initialize()
  assert station.label == ''
  assert station.image_url == dab.DAB_IMAGE


@pytest.mark.parametrize('path, channel, station', [
  ('/stream/11D/BAYERN%203', '11D', 'BAYERN 3'),
  ('/stream/11D/BAYERN%203.ts', '11D', 'BAYERN 3'),
  ('/stream/11D/BAYERN%201%20Nby/Opf', '11D', 'BAYERN 1 Nby/Opf'),
  ('/stream/11D/BAYERN%201%20Nby%2FOpf', '11D', 'BAYERN 1 Nby/Opf'),
])
async def test_stream_urls(server, path, channel, station):
  dab_station = dab.DabserverStation(server.url(path))
  assert await dab_station.initialize()
  assert (dab_station.channel_name, dab_station.station_name) == (channel, station)


@pytest.mark.parametrize('path', ['/stream/5C', '/other/5C/Station', '/stream/channel/Station', '/stream/100C/S'])
async def test_other_urls_are_no_dab_stations(server, path):
  station = dab.DabserverStation(server.url(path))
  assert not await station.initialize()
  assert server.requests == []


async def test_cast_data_requires_initialization(server):
  assert not dab.DabserverStation(server.url('/stream/5C/Station')).fill_cast_data(CastData())


async def test_server_disconnect_is_no_dab_station(server):
  server.disconnect = True
  assert not await dab.DabserverStation(server.url('/stream/5C/Station')).initialize()


class TimingOutRequest:
  async def __aenter__(self):
    raise TimeoutError()

  async def __aexit__(self, *args):
    return False


async def test_timeout_is_no_dab_station(server, monkeypatch):
  # (the initial label request has a timeout of 300 s, so simulate the timeout)
  monkeypatch.setattr(aiohttp.ClientSession, 'get', lambda *args, **kwargs: TimingOutRequest())
  assert not await dab.DabserverStation(server.url('/stream/5C/Station')).initialize()


async def test_unreachable_server_is_no_dab_station(server):
  station = dab.DabserverStation('http://127.0.0.1:1/stream/5C/Station')
  assert not await station.initialize()
  assert not station.fill_cast_data(CastData())


async def test_new_label(server):
  server.responses['/label/current/5C/Station'] = [(200, 'first')]
  server.responses['/label/next/5C/Station'] = [(404, ''), (200, 'second')]
  station = dab.DabserverStation(server.url('/stream/5C/Station'))
  assert await station.initialize()
  await station.new_label()
  assert station.label == 'second'
  assert server.requests.count('/label/next/5C/Station') == 2


async def test_new_image(server):
  server.responses['/image/next/5C/Station'] = [(404, ''), (200, 'image')]
  station = dab.DabserverStation(server.url('/stream/5C/Station'))
  assert await station.initialize()
  await station.new_image()
  assert station.image_url == server.url(f'/image/current/5C/Station?{NOW}')
  assert server.requests.count('/image/next/5C/Station') == 2


@pytest.mark.parametrize('path, requested, logo_path', [
  ('/stream/5C/Schwarzwaldradio', '/logo/5C/Schwarzwaldradio', '/logo/5C/Schwarzwaldradio'),
  ('/stream/11D/BAYERN%203.ts', '/logo/11D/BAYERN 3', '/logo/11D/BAYERN%203'),
  ('/stream/11D/BAYERN%201%20Nby/Opf', '/logo/11D/BAYERN 1 Nby/Opf', '/logo/11D/BAYERN%201%20Nby/Opf'),
])
async def test_logo_url(server, path, requested, logo_path):
  server.responses[requested] = [(200, 'PNG')]
  station = dab.DabserverStation(server.url(path))
  assert await station.logo_url() == server.url(logo_path)
  assert server.requests == [requested]


async def test_no_logo_url(server):
  # the DAB server has no logo for the station
  assert await dab.DabserverStation(server.url('/stream/5C/Station')).logo_url() is None
  # no DAB stream: no request
  assert await dab.DabserverStation(server.url('/other/5C/Station')).logo_url() is None
  assert server.requests == ['/logo/5C/Station']


async def test_logo_url_unreachable(server):
  server.disconnect = True
  with pytest.raises(aiohttp.ClientError):
    await dab.DabserverStation(server.url('/stream/5C/Station')).logo_url()
