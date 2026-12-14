"""
Test doubles for the external systems of the mpdcast package: MPD (python-mpd2) and the cast device (pychromecast).
They implement the parts used by mpdcast and record all calls, so that tests can check the interaction.
"""

import asyncio
import threading
import types
from typing import Any, Callable

import mpd.base
import pychromecast

from mpdcast_dab.mpdcast.local_media_player import LocalMediaPlayerController


class FakeMPDClient:
  """
  Replaces mpd.asyncio.MPDClient.
  Like the real client (checked against MPD with python-mpd2 3.1.0), idle() yields only on changes,
  not right after connecting. Tests trigger them with notify() and end the connection with fail().
  """

  def __init__(self) -> None:
    self.connected = False
    self.calls: list[tuple] = []
    self.status_data: dict[str, Any] = {'state': 'stop', 'playlist': '1', 'playlistlength': '0'}
    self.current_song: dict[str, Any] = {}
    self.queue: list[dict[str, Any]] = []
    self.pictures: dict[str, dict[str, Any]] = {}
    # commands which raise an exception instead of being executed: command name -> exception
    self.failures: dict[str, Exception] = {}
    self._changes: asyncio.Queue = asyncio.Queue()

  def _record(self, command: str, *args: Any) -> None:
    self.calls.append((command, *args))
    if command in self.failures:
      raise self.failures[command]

  def commands(self, name: str) -> list[tuple]:
    """The recorded calls of the given command."""
    return [call for call in self.calls if call[0] == name]

  # connection
  async def connect(self, host: str, port: int) -> None:
    self._record('connect', host, port)
    self.connected = True

  def disconnect(self) -> None:
    self.calls.append(('disconnect',))
    self.connected = False

  # idle
  def notify(self, changes: list[str] | None = None) -> None:
    """Simulates a change reported by MPD (ends the current idle cycle)."""
    self._changes.put_nowait(changes if changes is not None else ['player'])

  def fail(self, exception: Exception | None = None) -> None:
    """Simulates a lost connection: idle() raises the exception."""
    self._changes.put_nowait(exception or mpd.base.ConnectionError('Connection lost'))

  def end_idle(self) -> None:
    """Ends the idle iteration without error."""
    self._changes.put_nowait(None)

  async def idle(self, subsystems: tuple = ()):
    while True:
      item = await self._changes.get()
      if item is None:
        return
      if isinstance(item, Exception):
        raise item
      yield item

  # status queries
  async def status(self) -> dict[str, Any]:
    self._record('status')
    return dict(self.status_data)

  async def currentsong(self) -> dict[str, Any]:
    self._record('currentsong')
    return dict(self.current_song)

  async def playlistinfo(self, song_range: str) -> list[dict[str, Any]]:
    self._record('playlistinfo', song_range)
    start, end = (int(value) for value in song_range.split(':'))
    return [dict(song) for song in self.queue[start:end]]

  async def readpicture(self, uri: str) -> dict[str, Any]:
    self._record('readpicture', uri)
    return self.pictures.get(uri, {})

  # playback commands
  async def play(self) -> None:
    self._record('play')

  async def playid(self, song_id: int) -> None:
    self._record('playid', song_id)

  async def pause(self, state: int) -> None:
    self._record('pause', state)

  async def stop(self) -> None:
    self._record('stop')

  async def next(self) -> None:
    self._record('next')

  async def previous(self) -> None:
    self._record('previous')

  async def seekcur(self, position: str) -> None:
    self._record('seekcur', position)

  async def random(self, state: int) -> None:
    self._record('random', state)

  async def repeat(self, state: int) -> None:
    self._record('repeat', state)

  async def single(self, state: int) -> None:
    self._record('single', state)

  async def setvol(self, volume: int) -> None:
    """Like MPD with a mixer: stores the volume and reports the change (mixer)."""
    self._record('setvol', volume)
    self.status_data['volume'] = str(volume)
    self.notify(['mixer'])


class FakeChromecast:
  """Replaces pychromecast.Chromecast. Tests report status changes with report_status() / report_connection()."""

  def __init__(self, app_id: str | None = pychromecast.IDLE_APP_ID, ready: bool = True) -> None:
    self.status_event = threading.Event()
    self.status: types.SimpleNamespace | None = None
    self.calls: list[tuple] = []
    self.handlers: list[Any] = []
    self.status_listeners: list[Any] = []
    self.connection_listeners: list[Any] = []
    self.disconnect_error: Exception | None = None
    self.socket_client = types.SimpleNamespace(receiver_controller=FakeCastReceiverController(self))
    # volume of the cast device (None: not reported), and whether it reports a set volume (like a real device)
    self.volume_level: float | None = None
    self.volume_control_type = 'attenuation'
    self.confirms_volume = True
    if ready:
      self.set_status(app_id)

  def set_status(self, app_id: str | None) -> None:
    self.status = types.SimpleNamespace(app_id=app_id, volume_level=self.volume_level,
                                        volume_control_type=self.volume_control_type)
    self.status_event.set()

  def set_volume_level(self, level: float | None, report: bool = True) -> None:
    """The volume of the cast device changed (eg its buttons): updates the status and reports it."""
    self.volume_level = level
    assert self.status
    if report:
      self.report_status(self.status.app_id)
    else:
      self.set_status(self.status.app_id)

  @property
  def app_id(self) -> str | None:
    return self.status.app_id if self.status else None

  def wait(self, timeout: float | None = None) -> None:
    self.calls.append(('wait', timeout))
    self.status_event.wait(timeout)

  def quit_app(self) -> None:
    self.calls.append(('quit_app',))
    self.set_status(None)

  def disconnect(self, timeout: float | None = None) -> None:
    self.calls.append(('disconnect', timeout))
    if self.disconnect_error:
      raise self.disconnect_error

  def register_handler(self, handler: Any) -> None:
    self.handlers.append(handler)

  def register_status_listener(self, listener: Any) -> None:
    self.status_listeners.append(listener)

  def register_connection_listener(self, listener: Any) -> None:
    self.connection_listeners.append(listener)

  # status changes, called like pychromecast does (from its thread)
  def report_status(self, app_id: str | None) -> None:
    self.set_status(app_id)
    for listener in self.status_listeners:
      listener.new_cast_status(self.status)

  def report_connection(self, status: str) -> None:
    for listener in self.connection_listeners:
      listener.new_connection_status(types.SimpleNamespace(status=status))


class FakeCastReceiverController:
  """The receiver controller of FakeChromecast (pychromecast: chromecast.socket_client.receiver_controller)."""

  def __init__(self, chromecast: FakeChromecast) -> None:
    self._chromecast = chromecast

  def set_volume(self, level: float) -> float:
    self._chromecast.calls.append(('set_volume', level))
    if self._chromecast.confirms_volume:
      self._chromecast.set_volume_level(level)
    return level


class FakeReceiverController:
  """Replaces the receiver controller of the socket client: records app launches."""

  def __init__(self) -> None:
    self.launches: list[tuple] = []

  def launch_app(self, app_id: str, force_launch: bool = False, callback_function: Any = None) -> None:
    self.launches.append((app_id, force_launch))
    if callback_function:
      callback_function()


class FakeSocketClient:
  """
  Replaces pychromecast's socket client for tests of the real controllers (registered at it):
  app_namespaces are the namespaces of the running app, sent messages are recorded.
  """

  def __init__(self, app_namespaces: list[str] | None = None) -> None:
    self.app_namespaces = app_namespaces or []
    self.app_messages: list[tuple[str, Any]] = []
    self.receiver_controller = FakeReceiverController()

  def send_app_message(self, namespace: str, data: Any, inc_session_id: bool = False,
                       callback_function: Any = None, **kwargs: Any) -> None:
    self.app_messages.append((namespace, data))

  def send_platform_message(self, namespace: str, data: Any, inc_session_id: bool = False,
                            callback_function: Any = None, **kwargs: Any) -> None:
    self.app_messages.append((namespace, data))


class FakeMediaController:
  """
  Replaces LocalMediaPlayerController in tests of mpd_caster: records the loads and metadata updates.
  build_music_track_media_metadata is the real one (no communication).
  """

  build_music_track_media_metadata = staticmethod(LocalMediaPlayerController.build_music_track_media_metadata)

  def __init__(self, forward_url: Any) -> None:
    self.forward_url = forward_url
    self.calls: list[tuple] = []
    self.status_listeners: list[Any] = []
    self.session_id = 0
    # automatically report a new media session for each load (like a cast device which loads the stream)
    self.auto_session = True

  async def update_local_receiver_path(self) -> bool:
    self.calls.append(('update_local_receiver_path',))
    return True

  def register_status_listener(self, listener: Any) -> None:
    self.status_listeners.append(listener)

  def play_media(self, url: str, **kwargs: Any) -> None:
    self.calls.append(('play_media', url, kwargs))
    if self.auto_session:
      self.report_media_session()

  def set_music_track_media_metadata(self, *args: Any) -> None:
    self.calls.append(('set_music_track_media_metadata', *args))

  def report_app_closed(self) -> None:
    """pychromecast erases the media status when the receiver app is closed. A new app counts from 1 again."""
    self.session_id = 0
    status = types.SimpleNamespace(media_session_id=None)
    for listener in self.status_listeners:
      listener.new_media_status(status)

  def report_media_session(self, session_id: int | None = None) -> None:
    self.session_id = session_id if session_id is not None else self.session_id + 1
    status = types.SimpleNamespace(media_session_id=self.session_id)
    for listener in self.status_listeners:
      listener.new_media_status(status)

  def loads(self) -> list[tuple]:
    return [call for call in self.calls if call[0] == 'play_media']

  def metadata_updates(self) -> list[tuple]:
    return [call for call in self.calls if call[0] == 'set_music_track_media_metadata']


class FakeReceiverChannel:
  """Replaces ReceiverChannel in tests of mpd_caster. Tests send commands with command()."""

  def __init__(self, command_callback: Callable) -> None:
    self.command_callback = command_callback
    self.is_active = True
    self.states: list[Any] = []
    self.browse_contents: list[tuple[str, list]] = []
    self.selected: list[int] = []

  def send_state(self, state: Any) -> bool:
    if self.is_active:
      self.states.append(state)
    return self.is_active

  def send_browse_content(self, title: str, items: list) -> bool:
    if self.is_active:
      self.browse_contents.append((title, items))
    return self.is_active

  def send_selected(self, selection_id: int) -> bool:
    if self.is_active:
      self.selected.append(selection_id)
    return self.is_active

  def command(self, command: Any) -> None:
    self.command_callback(command)
