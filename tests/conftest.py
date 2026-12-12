"""Fixtures for the tests of the mpdcast package."""

import asyncio
import types
from typing import Any, Callable

import pytest
import mpd.asyncio
import pychromecast

from mpdcast_dab.mpdcast import cast_device as device_module
from mpdcast_dab.mpdcast import dabserver_connector, mpd_caster, tvheadend_connector
from tests.fakes import FakeChromecast, FakeMediaController, FakeMPDClient, FakeReceiverChannel

MPD_CONF = '''
port "6600"
audio_output {
  type      "httpd"
  name      "Nest Hub"
  encoder   "lame"
  port      "8000"
}
'''

MY_IP     = '192.168.2.48'
MY_PORT   = 8864
CAST_HOST = '192.168.2.38'


async def until(condition: Callable[[], Any], timeout: float = 2.0) -> None:
  """Lets the event loop run until the condition is true. Fails the test after the timeout."""
  async with asyncio.timeout(timeout):
    while not condition():
      await asyncio.sleep(0.001)


async def settle(cycles: int = 50) -> None:
  """Lets the event loop process the pending work (for checks that something does NOT happen)."""
  for _ in range(cycles):
    await asyncio.sleep(0)


@pytest.fixture(name='mpd_conf')
def fixture_mpd_conf(tmp_path: Any) -> str:
  path = tmp_path / 'mpd.conf'
  path.write_text(MPD_CONF, encoding='utf-8')
  return str(path)


@pytest.fixture(name='fake_mpd')
def fixture_fake_mpd(monkeypatch: pytest.MonkeyPatch) -> FakeMPDClient:
  client = FakeMPDClient()
  monkeypatch.setattr(mpd.asyncio, 'MPDClient', lambda: client)
  return client


class FakeCastFinder:
  """Replaces CastFinder: finds the cast device right away (or never, with found = False)."""
  found = True
  instances: list['FakeCastFinder'] = []

  def __init__(self, device_name: str) -> None:
    self.device_name = device_name
    self.cancelled = False
    FakeCastFinder.instances.append(self)

  async def find_device(self) -> Any:
    if not FakeCastFinder.found:
      await asyncio.Event().wait()
    return types.SimpleNamespace(host=CAST_HOST)

  def cancel(self) -> None:
    self.cancelled = True


@pytest.fixture(name='cast_device')
def fixture_cast_device(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
  """
  The fake cast device: chromecast, and the controller / channel which mpdcast creates for it.
  Each (re)connection creates a new chromecast; the latest one is device.chromecast.
  """
  device = types.SimpleNamespace(chromecast=None, chromecasts=[], controller=None, channel=None,
                                 next_chromecast=lambda: FakeChromecast())

  def get_chromecast(cast_info: Any, zconf: Any) -> FakeChromecast:
    chromecast = device.next_chromecast()
    device.chromecast = chromecast
    device.chromecasts.append(chromecast)
    return chromecast

  def create_controller(*args: Any) -> FakeMediaController:
    device.controller = FakeMediaController(*args)
    return device.controller

  def create_channel(*args: Any) -> FakeReceiverChannel:
    device.channel = FakeReceiverChannel(*args)
    return device.channel

  FakeCastFinder.found = True
  FakeCastFinder.instances = []
  monkeypatch.setattr(pychromecast, 'get_chromecast_from_cast_info', get_chromecast)
  monkeypatch.setattr(mpd_caster, 'CastFinder', FakeCastFinder)
  monkeypatch.setattr(device_module, 'LocalMediaPlayerController', create_controller)
  monkeypatch.setattr(device_module, 'ReceiverChannel', create_channel)
  monkeypatch.setattr(device_module.zeroconf, 'Zeroconf', types.SimpleNamespace)
  return device


class NoTvheadendChannel:
  """Replaces TvheadendChannel: no stream is a TvHeadend channel (unless a test replaces it)."""
  def __init__(self, song_url: str) -> None:
    self.song_url = song_url

  async def initialize(self) -> bool:
    return False

  async def image_url(self) -> str | None:
    return None


class NoDabserverStation:
  """Replaces DabserverStation: no stream is a DAB station (unless a test replaces it)."""
  def __init__(self, song_url: str, logo_url: str | None = None) -> None:
    self.song_url = song_url
    self._logo_url = logo_url

  async def initialize(self) -> bool:
    return False

  def logo_url(self, picons_dir: Any, receiver_url: Any) -> str | None:
    return None


def patch_sources(monkeypatch: pytest.MonkeyPatch, tvheadend_channel: Any, dabserver_station: Any) -> None:
  """Replaces the TvHeadend and DAB server connectors (everywhere they are used)."""
  for module in (mpd_caster, tvheadend_connector):
    if hasattr(module, 'TvheadendChannel'):
      monkeypatch.setattr(module, 'TvheadendChannel', tvheadend_channel)
  for module in (mpd_caster, dabserver_connector):
    if hasattr(module, 'DabserverStation'):
      monkeypatch.setattr(module, 'DabserverStation', dabserver_station)


@pytest.fixture(name='caster')
async def fixture_caster(mpd_conf: str, fake_mpd: FakeMPDClient, cast_device: types.SimpleNamespace,
                         monkeypatch: pytest.MonkeyPatch):
  """An initialized MpdCaster, not started yet. Stopped after the test."""
  patch_sources(monkeypatch, NoTvheadendChannel, NoDabserverStation)

  async def stream_available(url: Any) -> bool:
    return True
  monkeypatch.setattr(device_module, 'wait_for_stream', stream_available)

  caster = mpd_caster.MpdCaster(mpd_conf, MY_IP, MY_PORT, MY_IP)
  assert caster.initialize()
  yield caster
  await caster.stop()


async def start_casting(caster: mpd_caster.MpdCaster, fake_mpd: FakeMPDClient, device: types.SimpleNamespace) -> None:
  """Starts the caster and waits until it found the cast device and connected to MPD."""
  await caster.start()
  await until(lambda: device.channel is not None and fake_mpd.connected and fake_mpd.commands('status'))
  await settle()


LOCAL_SONG = {'file': 'Christmas/Michael Buble - 02 - Jingle Bells.m4a', 'title': 'Jingle Bells',
              'artist': 'Michael Buble', 'album': 'Christmas', 'id': '11', 'pos': '1', 'duration': '161.170'}
DAB_STATION = {'file': f'http://{MY_IP}:{MY_PORT}/stream/5C/Schwarzwaldradio', 'name': 'Schwarzwaldradio',
               'id': '21', 'pos': '2'}
WEB_RADIO = {'file': 'https://stream.example.com/radio', 'name': 'Example Radio', 'title': 'Artist - Track',
             'id': '31', 'pos': '3'}


def set_playing(fake_mpd: FakeMPDClient, song: dict[str, Any], /, state: str = 'play', **status: Any) -> None:
  """Sets the MPD state to play the given song (notify() reports it)."""
  fake_mpd.current_song = dict(song)
  # (given status values take precedence)
  fake_mpd.status_data.update({'state': state, 'song': song['pos'], 'songid': song['id'], **status})
  if not song['file'].startswith('http'):
    fake_mpd.status_data.setdefault('elapsed', '3.000')
    fake_mpd.status_data.setdefault('duration', song.get('duration', '200.000'))


async def start_playing(fake_mpd: FakeMPDClient, device: types.SimpleNamespace, song: dict[str, Any], /,
                        **status: Any) -> None:
  """MPD starts playing the song; waits until mpdcast sent the song details to the cast device."""
  updates = len(device.controller.metadata_updates()) if device.controller else 0
  set_playing(fake_mpd, song, **status)
  fake_mpd.notify()
  await until(lambda: len(device.controller.metadata_updates()) > updates)
