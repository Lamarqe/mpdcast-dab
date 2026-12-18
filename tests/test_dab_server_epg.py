"""Tests of the EPG routes of the DAB server: programmes, current programme, logos and grab state."""

import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

# the DAB server needs the DAB+ library (C++ extension)
pytest.importorskip('mpdcast_dab.dabserver.welle_io')

# pylint: disable=wrong-import-position,protected-access
from mpdcast_dab.dabserver.dab_server import DabServer
from mpdcast_dab.dabserver.epg_store import EpgStore

NOW = time.time()
HOUR = 3600
STATIONS = [{'channel': '8C', 'name': 'BAYERN 1 Main', 'ensemble': 'Mittelfranken', 'sid': 0xd711},
            {'channel': '10C', 'name': 'max neo', 'ensemble': 'Nuernberg', 'sid': 0x1d01},
            {'channel': '5D', 'name': 'ROCK ANTENNE', 'ensemble': 'Antenne DE', 'sid': 0x1258},
            # the same service in another ensemble
            {'channel': '6C', 'name': 'BAYERN 1 Main', 'ensemble': 'Oberpfalz', 'sid': 0xd711}]


class FakeScanner:
  spi_services = {'8C': [0xe0d00147]}

  def get_stations(self):
    return list(STATIONS)

  find_station_calls = 0

  def find_station(self, channel, name):
    FakeScanner.find_station_calls += 1
    return next((station for station in STATIONS if station['channel'] == channel and station['name'] == name), None)


class FakeGrabber:
  def __init__(self):
    self.requests = 0

  def state(self):
    return {'grabbing': None, 'pending': [], 'continue_at': None, 'next_grab': 1.0, 'complete': {'8C': None}}

  def request_grab(self, channels=None):
    self.requests += 1
    self.channels = channels


def programme(start, name):
  return {'short_id': 1, 'id': '', 'short_name': '', 'medium_name': name, 'long_name': '',
          'short_description': '', 'long_description': '', 'start': start, 'local_time_offset': 0,
          'duration': HOUR, 'on_air': True, 'recommended': False, 'multimedia': [], 'genres': []}


@pytest.fixture(name='server')
def fixture_server(tmp_path):
  server = DabServer(epg_time=None)
  server._scanner_obj = FakeScanner()
  server._epg_store = EpgStore(tmp_path / 'state')
  server._epg_grabber = FakeGrabber()
  server._epg_store.add_schedule({'version': 0, 'scope_start': 0, 'scope_end': 0,
                                  'service': {'ecc': 0xe0, 'eid': 0x1147, 'sid': 0xd711, 'scids': 0},
                                  'programmes': [programme(NOW - HOUR / 2, 'Now'), programme(NOW + HOUR / 2, 'Next'),
                                                 programme(NOW + 30 * HOUR, 'Tomorrow')]})
  return server


@pytest.fixture(name='client')
async def fixture_client(server, tmp_path):
  (tmp_path / 'picons').mkdir()
  (tmp_path / 'picons' / '10C_max neo.png').write_bytes(b'picon')
  app = web.Application()
  app.add_routes(server.get_routes(str(tmp_path)))
  client = TestClient(TestServer(app))
  await client.start_server()
  yield client
  await client.close()


def save_logos(server, *sizes):
  for width, height in sizes:
    path = server._epg_store._logo_dir / f'd711_{width}x{height}.png'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f'{width}x{height}'.encode())


async def test_epg_of_all_stations(client):
  response = await client.get('/epg', params={'from': str(NOW), 'to': str(NOW + 24 * HOUR)})
  assert response.status == 200
  data = await response.json()
  assert (data['from'], data['to']) == (NOW, NOW + 24 * HOUR)
  # one entry per service, played from its first channel
  assert [station['name'] for station in data['stations']] == ['BAYERN 1 Main', 'max neo', 'ROCK ANTENNE']
  bayern, max_neo, _ = data['stations']
  assert (bayern['channel'], bayern['channels']) == ('8C', ['8C', '6C'])
  # the programme running at "from" is included, the one after "to" is not
  assert [programme['medium_name'] for programme in bayern['programmes']] == ['Now', 'Next']
  assert bayern['sid'] == 0xd711
  assert max_neo['programmes'] == []
  assert max_neo['logo']


async def test_epg_default_range_is_the_next_day(client):
  data = await (await client.get('/epg')).json()
  assert data['to'] - data['from'] == 24 * HOUR


@pytest.mark.parametrize('params', [{'from': 'now'}, {'from': '100', 'to': '50'},
                                    {'from': '0', 'to': str(10 * 24 * HOUR)}])
async def test_epg_invalid_range(client, params):
  assert (await client.get('/epg', params=params)).status == 400


async def test_current_and_next_programme(client):
  data = await (await client.get('/epg/8C/BAYERN 1 Main')).json()
  assert data['current']['medium_name'] == 'Now'
  assert data['next']['medium_name'] == 'Next'
  data = await (await client.get('/epg/10C/max neo')).json()
  assert data == {'current': None, 'next': None}
  assert (await client.get('/epg/10C/unknown')).status == 404


async def test_grab_state_and_manual_grab(client, server):
  assert (await (await client.get('/epg/status')).json())['next_grab'] == 1.0
  assert (await client.post('/epg/grab')).status == 200
  assert server._epg_grabber.requests == 1
  assert server._epg_grabber.channels is None
  assert (await client.post('/epg/grab', params={'channel': '5C'})).status == 200
  assert server._epg_grabber.channels == ['5C']


async def test_epg_disabled(client, server):
  server._epg_store = server._epg_grabber = None
  for path in ('/epg', '/epg/status', '/epg/8C/BAYERN 1 Main'):
    assert (await client.get(path)).status == 404
  assert (await client.post('/epg/grab')).status == 404
  # the picons are still used
  assert await (await client.get('/logo/10C/max neo')).read() == b'picon'


async def test_logo_selection(client, server):
  save_logos(server, (32, 32), (128, 128), (112, 32), (320, 240))
  async def logo(size=None):
    params = {'size': str(size)} if size is not None else {}
    return (await (await client.get('/logo/8C/BAYERN 1 Main', params=params)).read()).decode()
  # without size: the largest square one
  assert await logo() == '128x128'
  assert await logo(20) == '32x32'
  assert await logo(64) == '128x128'
  assert await logo(500) == '128x128'
  assert (await client.get('/logo/8C/BAYERN 1 Main', params={'size': 'big'})).status == 400


async def test_logo_without_square_one(client, server):
  save_logos(server, (112, 32), (320, 240))
  assert await (await client.get('/logo/8C/BAYERN 1 Main')).read() == b'320x240'


async def test_epg_logo_takes_precedence_over_the_picon(client, server, tmp_path):
  (tmp_path / 'picons' / '8C_BAYERN 1 Main.png').write_bytes(b'picon')
  assert await (await client.get('/logo/8C/BAYERN 1 Main')).read() == b'picon'
  save_logos(server, (128, 128))
  assert await (await client.get('/logo/8C/BAYERN 1 Main')).read() == b'128x128'


async def test_stations_report_epg_logos(client, server):
  stations = await (await client.get('/get_stations')).json()
  assert [station['logo'] for station in stations] == [False, True, False, False]
  save_logos(server, (128, 128))
  stations = await (await client.get('/get_stations')).json()
  assert [station['logo'] for station in stations] == [True, True, False, True]
  assert (await client.get('/logo/5D/ROCK ANTENNE')).status == 404


async def test_station_list_does_not_look_up_each_station(client):
  # the station list is polled every second while scanning: the SId of each station is known already
  FakeScanner.find_station_calls = 0
  await (await client.get('/get_stations')).json()
  await (await client.get('/epg')).json()
  assert FakeScanner.find_station_calls == 0
