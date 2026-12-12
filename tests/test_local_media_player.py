"""Tests of the controller of the cast receiver app (media namespace)."""

import logging

import pytest
import yarl
from aiohttp import web
from aiohttp.test_utils import TestServer

from mpdcast_dab.mpdcast import local_media_player as lmp
from mpdcast_dab.mpdcast.web_sender_types import MusicTrackMediaMetadata
from tests.fakes import FakeSocketClient

MEDIA_NAMESPACE = 'urn:x-cast:com.google.cast.media'
FORWARD_URL = yarl.URL('http://192.168.2.48:8864/cast_receiver/receiver.html')


@pytest.fixture(name='redirect_service')
async def fixture_redirect_service(monkeypatch):
  """Local test server for the redirect service. Records the posted forms, answers with status / text."""
  service = {'forms': [], 'status': 200, 'text': '87.148.32.143 will be forwarded to ' + str(FORWARD_URL)}

  async def store(request):
    service['forms'].append(dict(await request.post()))
    return web.Response(status=service['status'], text=service['text'])

  app = web.Application()
  app.router.add_post('/storeforwardurl', store)
  server = TestServer(app)
  await server.start_server()
  monkeypatch.setattr(lmp, 'REDIRECT_SERVICE_URL', str(server.make_url('/storeforwardurl')))
  yield service
  await server.close()


async def test_registers_the_receiver_url_at_the_redirect_service(redirect_service, caplog):
  controller = lmp.LocalMediaPlayerController(FORWARD_URL)
  assert controller.app_id == lmp.APP_LOCAL
  assert controller.supporting_app_id == lmp.APP_LOCAL
  with caplog.at_level(logging.INFO):
    assert await controller.update_local_receiver_path()
  assert redirect_service['forms'] == [{'localForwardURL': str(FORWARD_URL)}]
  assert redirect_service['text'] in caplog.text


async def test_failing_redirect_service(redirect_service, caplog):
  redirect_service.update(status=500, text='Internal Server Error')
  with caplog.at_level(logging.WARNING):
    assert not await lmp.LocalMediaPlayerController(FORWARD_URL).update_local_receiver_path()
  assert 'Redirect service failed: 500 Internal Server Error' in caplog.text


async def test_unreachable_redirect_service(monkeypatch, caplog):
  monkeypatch.setattr(lmp, 'REDIRECT_SERVICE_URL', 'http://127.0.0.1:1/storeforwardurl')
  with caplog.at_level(logging.WARNING):
    assert not await lmp.LocalMediaPlayerController(FORWARD_URL).update_local_receiver_path()
  assert 'Redirect service not reachable' in caplog.text


def media_status(**status):
  return {'type': 'MEDIA_STATUS', 'status': [status]}


def test_current_item_id_from_media_status():
  controller = lmp.LocalMediaPlayerController(FORWARD_URL)
  assert controller.current_item_id == 1
  assert controller.receive_message(None, media_status(mediaSessionId=1, currentItemId=3))
  assert controller.current_item_id == 3
  # while loading, the new item is reported as loadingItemId
  assert controller.receive_message(None, media_status(mediaSessionId=1, currentItemId=3, loadingItemId=4))
  assert controller.current_item_id == 4
  # status without item id
  assert controller.receive_message(None, media_status(mediaSessionId=1))
  assert controller.current_item_id == 4
  # status without entries
  assert controller.receive_message(None, {'type': 'MEDIA_STATUS', 'status': None})
  assert controller.current_item_id == 4


def test_other_messages_are_passed_to_the_media_controller():
  controller = lmp.LocalMediaPlayerController(FORWARD_URL)
  assert not controller.receive_message(None, {'type': 'LOAD_FAILED', 'itemId': 1})
  assert controller.current_item_id == 1


def test_build_music_track_metadata():
  metadata = lmp.LocalMediaPlayerController.build_music_track_media_metadata('Song', 'Artist', 'http://image')
  assert metadata[MusicTrackMediaMetadata.TITLE] == 'Song'
  assert metadata[MusicTrackMediaMetadata.ARTIST] == 'Artist'
  assert metadata[MusicTrackMediaMetadata.IMAGES] == [{'url': 'http://image', 'height': None, 'width': None}]
  assert metadata[MusicTrackMediaMetadata.METADATATYPE] == 3


def test_build_music_track_metadata_without_image():
  metadata = lmp.LocalMediaPlayerController.build_music_track_media_metadata('Song')
  assert metadata[MusicTrackMediaMetadata.ARTIST] is None
  assert metadata[MusicTrackMediaMetadata.IMAGES] == []


def registered_controller(controller_class=lmp.LocalMediaPlayerController):
  controller = controller_class(FORWARD_URL)
  socket_client = FakeSocketClient(app_namespaces=[MEDIA_NAMESPACE])
  controller.registered(socket_client)
  controller.receive_message(None, media_status(mediaSessionId=5, currentItemId=2,
                                                media={'contentId': 'http://192.168.2.48:8000',
                                                       'contentType': 'audio/mpga'}))
  return controller, socket_client


def test_metadata_update_of_the_current_queue_item():
  controller, socket_client = registered_controller()
  controller.set_music_track_media_metadata('Song', 'Artist', 'http://image', {'progress': {'elapsed': 1.0}})
  [(namespace, message)] = socket_client.app_messages
  assert namespace == MEDIA_NAMESPACE
  assert message['type'] == 'QUEUE_UPDATE'
  assert message['mediaSessionId'] == 5
  [item] = message['items']
  assert item['itemId'] == 2
  assert item['customData'] == {'progress': {'elapsed': 1.0}}
  assert item['media']['contentId'] == 'http://192.168.2.48:8000'
  assert item['media']['contentType'] == 'audio/mpga'
  assert item['media']['metadata'][MusicTrackMediaMetadata.TITLE] == 'Song'


class CallbackSendController(lmp.LocalMediaPlayerController):
  """_send_command with the signature of pychromecast >= 14 (Ubuntu 26.04)"""
  def _send_command(self, command, callback_function):   # pylint: disable=arguments-differ
    self.sent_commands = getattr(self, 'sent_commands', []) + [(command, callback_function)]


def test_metadata_update_with_pychromecast_14_signature():
  controller, _ = registered_controller(CallbackSendController)
  controller.set_music_track_media_metadata('Song', 'Artist')
  [(command, callback_function)] = controller.sent_commands
  assert command['type'] == 'QUEUE_UPDATE'
  assert callback_function is None
