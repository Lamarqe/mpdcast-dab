# Copyright (C) 2024 Lamarqe
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License
# as published by the Free Software Foundation, version 3.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty
# of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
# See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""DAB Web request processing module."""

import asyncio
import json
import logging
import pathlib
import typing
from aiohttp import web


from .radio_controller import RadioController
from .dab_scanner import DabScanner
from .service_controller import UnsubscribedError, TsEncoderError, ServiceController, TS_ENCODER_AVAILABLE
from .welle_io import DabDevice
from .icy_metadata import IcyMetadataInserter

logger = logging.getLogger(__name__)

# directory of the DAB station logos (picons), relative to the installation prefix
PICONS_DIR = 'picons'

def picon_file_name(channel_name: str, station_name: str) -> str:
  """The logo files are named <channel>_<station>.png, a '/' in the station name is stored as '%2F'."""
  return channel_name + '_' + station_name.replace('/', '%2F') + '.png'

class DabServer():

  def __init__(self, decode: bool = True) -> None:
    self._radio_controller_obj: RadioController | None = None
    self._scanner_obj:          DabScanner      | None = None
    self._shutdown_in_progress: bool                   = False
    self._dab_device:           DabDevice              = DabDevice(decode_audio = decode)
    self._audio_mimetype:       str                    = 'wav' if decode else 'aac'
    self._picons_dir:           pathlib.Path           = pathlib.Path('/usr/share/mpdcast-dab') / PICONS_DIR

  def _radio_controller(self) -> RadioController:
    if not self._radio_controller_obj:
      raise web.HTTPServiceUnavailable()
    return self._radio_controller_obj

  def _scanner(self) -> DabScanner:
    if not self._scanner_obj:
      raise web.HTTPServiceUnavailable()
    return self._scanner_obj

  def initialize(self) -> bool:
    if not self._dab_device.initialize():
      logger.warning('No DAB device available. DAB server will be disabled.')
      return False

    self._radio_controller_obj = RadioController(self._dab_device)
    self._scanner_obj          = DabScanner(self._dab_device)
    if not TS_ENCODER_AVAILABLE:
      logger.warning('DAB+ library was built without MPEG-TS encoder. Streams with embedded metadata are disabled.')
    return True

  def get_routes(self, prefix: str) -> typing.List[web.AbstractRouteDef]:
    self._picons_dir = pathlib.Path(prefix) / PICONS_DIR
    return [web.get(r'', self.webui(prefix)),
            web.get('/favicon.ico', self.webui_favicon(prefix)),
            web.get('/DAB.m3u8', self.get_scanner_playlist),
            web.get('/get_scanner_details', self.get_scanner_details),
            web.get('/get_stations', self.get_stations),
            web.post('/start_scan', self.start_scan),
            web.post('/stop_scan', self.stop_scan),
            web.post('/save_scan', self.save_scan),
            web.get(r'/logo/{channel:[0-9]{1,2}[A-Z]}/{service:.+}', self.get_logo),
            web.get(r'/stream/{channel:[0-9]{1,2}[A-Z]}/{service:.+}.ts', self.get_ts_stream),
            web.get(r'/stream/{channel:[0-9]{1,2}[A-Z]}/{service:.+}', self.get_audio),
            web.get(r'/image/current/{channel:[0-9]{1,2}[A-Z]}/{service:.+}', self.get_current_image),
            web.get(r'/label/current/{channel:[0-9]{1,2}[A-Z]}/{service:.+}', self.get_current_label),
            web.get(r'/image/next/{channel:[0-9]{1,2}[A-Z]}/{service:.+}', self.get_next_image),
            web.get(r'/label/next/{channel:[0-9]{1,2}[A-Z]}/{service:.+}', self.get_next_label)]

  async def get_scanner_playlist(self, request: web.Request) -> web.Response:
    # DAB.m3u8?format=ts returns links to the MPEG-TS streams with embedded label and pictures
    suffix = '.ts' if request.query.get('format') == 'ts' else ''
    resp = self._scanner().get_playlist(request.url.with_path('/stream/').with_name(''), suffix)
    return web.Response(body = resp, content_type = 'audio/x-mpegurl')

  async def start_scan(self, request: web.Request) -> web.Response:
    resp = await self._scanner().start_scan()
    return web.Response(body = json.dumps(resp), content_type = 'application/json')

  async def stop_scan(self, request: web.Request) -> web.Response:
    resp = self._scanner().stop_scan()
    return web.Response(body = json.dumps(resp), content_type = 'application/json')

  async def save_scan(self, request: web.Request) -> web.Response:
    resp = self._scanner().save()
    return web.Response(body = json.dumps(resp), content_type = 'application/json')

  async def get_scanner_details(self, request: web.Request) -> web.Response:
    resp = self._scanner().status()
    return web.Response(body = json.dumps(resp), content_type = 'application/json')

  def _logo_file(self, channel: str, service: str) -> pathlib.Path:
    return self._picons_dir / picon_file_name(channel, service)

  async def get_stations(self, request: web.Request) -> web.Response:
    resp = [{**station, 'logo': self._logo_file(station['channel'], station['name']).is_file()}
            for station in self._scanner().get_stations()]
    return web.Response(body = json.dumps(resp), content_type = 'application/json')

  async def get_logo(self, request: web.Request) -> web.FileResponse:
    logo = self._logo_file(request.match_info['channel'], request.match_info['service'])
    if not logo.is_file():
      raise web.HTTPNotFound()
    return web.FileResponse(logo)

  async def stop(self) -> None:
    self._shutdown_in_progress = True
    self._radio_controller().stop()
    await self._scanner().stop()
    self._dab_device.reset_channel()
    self._dab_device.close_device()

  # is_float should only be true if the audio data is in 32-bit floating-point format.
  def _wav_header(self, is_float: bool, channels: int, bit_rate: int, sample_rate: int) -> bytes:
    bo: typing.Literal['little', 'big'] = 'little'
    enc = 'ascii'
    # The stream has no end, so its size is unknown. 0xFFFFFFFF is the common value for this.
    # Zero would be read as "no audio data" (eg Firefox fails with NS_ERROR_DOM_MEDIA_METADATA_ERR)
    stream_size = 0xFFFFFFFF
    # RIFF header
    return (bytes('RIFF', enc)                                         # Chunk ID
          + stream_size.to_bytes(4, bo)                                # Chunk size: unknown (stream)
          + bytes('WAVE', enc)                                         # Format

          # Sub-chunk 1
          + bytes('fmt ', enc)                                         # Sub-chunk 1 ID
          + (16).to_bytes(4, bo)                                       # Sub-chunk 1 size
          + (3 if is_float else 1).to_bytes(2, bo)                     # Audio format (floating point (3) or PCM (1))
          + channels.to_bytes(2, bo)                                   # Channels
          + sample_rate.to_bytes(4, bo)                                # Sample rate
          + (sample_rate * channels * (bit_rate // 8)).to_bytes(4, bo) # Bytes rate
          + (channels * (bit_rate // 8)).to_bytes(2, bo)               # Block align
          + bit_rate.to_bytes(2, bo)                                   # Bits per sample

          # Sub-chunk 2
          + bytes('data', enc)                                         # Sub-chunk 2 ID
          + stream_size.to_bytes(4, bo))                               # Sub-chunk 2 size: unknown (stream)

  async def get_next_image(self, request: web.Request) -> web.Response:
    channel = request.match_info['channel']
    service = request.match_info['service']
    logger.debug('get_next_image: channel: %s service: %s', channel, service)
    controller = self._radio_controller().get_service_controller(service)
    if controller:
      try:
        image = await controller.new_picture()
        return web.Response(body = image['data'],
                            content_type = image['type'],
                            headers={'Cache-Control': 'no-cache', 'Connection': 'Close'})
      except UnsubscribedError as exc:
        raise web.HTTPBadRequest() from exc
    else:
      raise web.HTTPNotFound()


  async def get_next_label(self, request: web.Request) -> web.Response:
    channel = request.match_info['channel']
    service = request.match_info['service']
    logger.debug('get_next_label: channel: %s service: %s', channel, service)
    controller = self._radio_controller().get_service_controller(service)
    if controller:
      try:
        label = await controller.new_label()
        return web.Response(text=label,
                            headers={'Cache-Control': 'no-cache', 'Connection': 'Close'})
      except UnsubscribedError as exc:
        raise web.HTTPBadRequest() from exc
    else:
      raise web.HTTPNotFound()


  async def get_current_image(self, request: web.Request) -> web.Response:
    channel = request.match_info['channel']
    service = request.match_info['service']
    logger.debug('get_current_image: channel: %s service: %s', channel, service)
    controller = self._radio_controller().get_service_controller(service)
    if (controller and len(controller.data.picture['data']) > 0):
      return web.Response(body = controller.data.picture['data'],
                          content_type = controller.data.picture['type'],
                          headers={'Cache-Control': 'no-cache', 'Connection': 'Close'})
    # no data found
    raise web.HTTPNotFound()


  async def get_current_label(self, request: web.Request) -> web.Response:
    channel = request.match_info['channel']
    service = request.match_info['service']
    logger.debug('get_current_label: channel: %s service: %s', channel, service)
    controller = self._radio_controller().get_service_controller(service)
    if controller:
      return web.Response(text=controller.data.label,
                          headers={'Cache-Control': 'no-cache', 'Connection': 'Close'})
    # no data found
    raise web.HTTPNotFound()


  async def _subscribe(self, request: web.Request) -> ServiceController:
    if self._shutdown_in_progress:
      raise web.HTTPServiceUnavailable()

    channel = request.match_info['channel']
    service = request.match_info['service']
    if service.startswith('cover.'):
      raise web.HTTPNotFound()
    logger.info('new audio request for %s', service)

    # Check if the device is busy with streaming another channel
    if not self._radio_controller().can_subscribe(channel):
      # This might be a service switch with the new subscription request coming faster then the unsubscribe.
      # So we wait for half a second and continue with the request processing
      # In case of a switch, the unsubscribe will have been processed until then
      await asyncio.sleep(0.5)

    service_controller = await self._radio_controller().subscribe_service(channel, service)
    if not service_controller:
      raise web.HTTPServiceUnavailable()
    return service_controller

  async def get_audio(self, request: web.Request) -> web.StreamResponse:
    service_controller = await self._subscribe(request)
    service = request.match_info['service']

    # from here on, the device sends us the audio stream
    # send it via stream response until the user cancels it
    try:
      response = web.StreamResponse(
        status=200,
        reason='OK',
        headers={'Content-Type': 'audio/' + self._audio_mimetype,'Cache-Control': 'no-cache', 'Connection': 'Close'})
      await response.prepare(request)

      # prepend the wav header to the initial response
      next_audio_frame, audio = await service_controller.new_audio()
      if self._audio_mimetype == 'wav':
        header = self._wav_header(False, 2, 16, service_controller.data.sample_rate)
      else:
        header = b''

      await response.write(header + audio)

      while True:
        next_audio_frame, audio = await service_controller.new_audio(next_audio_frame)
        await response.write(audio)
    except (asyncio.exceptions.CancelledError,
            asyncio.exceptions.TimeoutError,
            ConnectionResetError):
      # user cancelled the stream, so unsubscribe
      self._radio_controller().unsubscribe_service(service)
      return response
    except UnsubscribedError:
      return response

    # Make sure above that this line remains unreachable
    raise web.HTTPInternalServerError()

  async def get_ts_stream(self, request: web.Request) -> web.StreamResponse:
    """MPEG-TS stream: original DAB+ audio (HE-AAC), slideshow as video track, dynamic label as ICY StreamTitle."""
    if not TS_ENCODER_AVAILABLE:
      raise web.HTTPNotImplemented()

    service_controller = await self._subscribe(request)
    service = request.match_info['service']

    # VLC only evaluates ICY metadata if the server sends icy-name (and only via plain http)
    headers = {'Content-Type': 'video/mp2t', 'Cache-Control': 'no-cache', 'Connection': 'Close',
               'icy-name': service}
    icy = None
    if request.headers.get('Icy-MetaData') == '1':
      icy = IcyMetadataInserter()
      headers['icy-metaint'] = str(icy.metaint)

    unsubscribe = True
    response = web.StreamResponse(status=200, reason='OK', headers=headers)
    try:
      # the TS stream is encoded once per service and shared by all clients
      service_controller.subscribe_ts(service)
      await response.prepare(request)

      next_ts_frame, data = await service_controller.new_ts_data()
      sent_label: str | None = None
      while True:
        label = service_controller.data.label or service
        if icy and label != sent_label:
          sent_label = label
          icy.set_title(label)

        if icy:
          data = icy.process(data)
        if data:
          await response.write(data)
        next_ts_frame, data = await service_controller.new_ts_data(next_ts_frame)
    except (asyncio.exceptions.CancelledError,
            asyncio.exceptions.TimeoutError,
            ConnectionResetError,
            TsEncoderError):
      # user cancelled the stream or encoding failed
      return response
    except UnsubscribedError:
      unsubscribe = False
      return response
    finally:
      if unsubscribe:
        service_controller.unsubscribe_ts()
        self._radio_controller().unsubscribe_service(service)

    # Make sure above that this line remains unreachable
    raise web.HTTPInternalServerError()

  def webui(self, prefix: str) -> typing.Callable:
    async def get_webui(request: web.Request) -> web.FileResponse:
      return web.FileResponse(prefix + '/webui/index.htm')
    return get_webui

  def webui_favicon(self, prefix: str) -> typing.Callable:
    async def get_webui_favicon(request: web.Request) -> web.FileResponse:
      return web.FileResponse(prefix + '/webui/favicon.ico')
    return get_webui_favicon
