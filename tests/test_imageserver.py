"""Tests of the cache and web server of the MPD cover images."""

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from mpdcast_dab.mpdcast.imageserver import ImageRequestHandler


async def test_stores_pictures_and_serves_them():
  handler = ImageRequestHandler('192.168.2.48', 8864)
  url = handler.store_song_picture('Album/Song 1 & 2.m4a', {'type': 'image/jpeg', 'binary': b'JPEG'})
  assert url == 'http://192.168.2.48:8864/mpd_image/Album/Song%201%20%26%202.m4a'

  app = web.Application()
  app.add_routes(handler.get_routes())
  async with TestClient(TestServer(app)) as client:
    response = await client.get('/mpd_image/Album/Song%201%20%26%202.m4a')
    assert response.status == 200
    assert response.content_type == 'image/jpeg'
    assert await response.read() == b'JPEG'

    # unknown songs are redirected to the MPD logo
    response = await client.get('/mpd_image/unknown.m4a', allow_redirects=False)
    assert response.status == 301
    assert response.headers['Location'] == 'https://www.musicpd.org/logo.png'
