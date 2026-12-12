"""Tests of the custom namespace between cast receiver and mpdcast."""

import logging

import pytest

from mpdcast_dab.mpdcast import receiver_channel as rc
from tests.fakes import FakeSocketClient


@pytest.fixture(name='channel')
def fixture_channel():
  commands = []
  channel = rc.ReceiverChannel(commands.append)
  channel.commands = commands
  return channel


@pytest.fixture(name='socket_client')
def fixture_socket_client(channel):
  socket_client = FakeSocketClient(app_namespaces=[rc.NAMESPACE_MPDCAST])
  channel.registered(socket_client)
  return socket_client


def command_message(command, **fields):
  return {'type': 'COMMAND', 'command': command, **fields}


@pytest.mark.parametrize('command', [rc.COMMAND_NEXT, rc.COMMAND_PREVIOUS, rc.COMMAND_PLAY,
                                     rc.COMMAND_PAUSE, rc.COMMAND_STOP, rc.COMMAND_SHUFFLE])
def test_simple_commands(channel, command):
  assert channel.receive_message(None, command_message(command))
  assert channel.commands == [rc.ReceiverCommand(command)]


def test_shuffle_with_state(channel):
  assert channel.receive_message(None, command_message(rc.COMMAND_SHUFFLE, shuffle=True))
  assert channel.commands == [rc.ReceiverCommand(rc.COMMAND_SHUFFLE, shuffle=True)]


def test_shuffle_state_must_be_bool(channel):
  assert channel.receive_message(None, command_message(rc.COMMAND_SHUFFLE, shuffle='yes'))
  assert channel.commands == [rc.ReceiverCommand(rc.COMMAND_SHUFFLE, shuffle=None)]


@pytest.mark.parametrize('repeat_mode', rc.REPEAT_MODES)
def test_repeat(channel, repeat_mode):
  assert channel.receive_message(None, command_message(rc.COMMAND_REPEAT, repeatMode=repeat_mode))
  assert channel.commands == [rc.ReceiverCommand(rc.COMMAND_REPEAT, repeat_mode=repeat_mode)]


def test_select(channel):
  entity = rc.ENTITY_QUEUE_PREFIX + '42'
  assert channel.receive_message(None, command_message(rc.COMMAND_SELECT, entity=entity, selectionId=7))
  assert channel.commands == [rc.ReceiverCommand(rc.COMMAND_SELECT, entity=entity, selection_id=7)]


def test_select_without_selection_id(channel):
  entity = rc.ENTITY_QUEUE_PREFIX + '42'
  assert channel.receive_message(None, command_message(rc.COMMAND_SELECT, entity=entity, selectionId='7'))
  assert channel.commands == [rc.ReceiverCommand(rc.COMMAND_SELECT, entity=entity, selection_id=None)]


def test_entity_only_for_select(channel):
  assert channel.receive_message(None, command_message(rc.COMMAND_NEXT, entity=rc.ENTITY_QUEUE_PREFIX + '1'))
  assert channel.commands == [rc.ReceiverCommand(rc.COMMAND_NEXT)]


@pytest.mark.parametrize('position', [0, 42, 12.5])
def test_seek(channel, position):
  assert channel.receive_message(None, command_message(rc.COMMAND_SEEK, position=position))
  assert channel.commands == [rc.ReceiverCommand(rc.COMMAND_SEEK, position=float(position))]


def test_position_only_for_seek(channel):
  assert channel.receive_message(None, command_message(rc.COMMAND_NEXT, position=5))
  assert channel.commands == [rc.ReceiverCommand(rc.COMMAND_NEXT)]


@pytest.mark.parametrize('message', [
  command_message('unknown'),
  command_message(42),
  {'type': 'COMMAND'},
  command_message(rc.COMMAND_REPEAT),
  command_message(rc.COMMAND_REPEAT, repeatMode='REPEAT_SOMETIMES'),
  command_message(rc.COMMAND_SELECT),
  command_message(rc.COMMAND_SELECT, entity=42),
  command_message(rc.COMMAND_SELECT, entity='other:1'),
  command_message(rc.COMMAND_SEEK),
  command_message(rc.COMMAND_SEEK, position=-1),
  command_message(rc.COMMAND_SEEK, position='5'),
  command_message(rc.COMMAND_SEEK, position=True),
])
def test_invalid_commands(channel, message, caplog):
  with caplog.at_level(logging.WARNING):
    assert not channel.receive_message(None, message)
  assert channel.commands == []
  assert 'Received invalid command' in caplog.text


def test_other_message_types_are_not_handled(channel):
  assert not channel.receive_message(None, {'type': 'STATE'})
  assert channel.commands == []


def test_errors_of_the_receiver_are_logged(channel, caplog):
  with caplog.at_level(logging.WARNING):
    assert channel.receive_message(None, {'type': 'ERROR', 'message': 'Detailed Error Code: 104'})
  assert 'Error in cast receiver: Detailed Error Code: 104' in caplog.text
  assert channel.commands == []


def test_send_state(channel, socket_client):
  state = rc.ReceiverState(has_next=True, has_previous=False, paused=True, shuffle=True,
                           repeat_mode=rc.REPEAT_SINGLE)
  assert channel.send_state(state)
  assert socket_client.app_messages == [(rc.NAMESPACE_MPDCAST, {
    'type': 'STATE', 'hasNext': True, 'hasPrevious': False, 'paused': True, 'shuffle': True,
    'repeatMode': rc.REPEAT_SINGLE})]


def test_send_selected(channel, socket_client):
  assert channel.send_selected(7)
  assert socket_client.app_messages == [(rc.NAMESPACE_MPDCAST, {'type': 'SELECTED', 'selectionId': 7})]


def test_send_browse_content(channel, socket_client):
  items = [rc.BrowseItem('mpdcast:queue:1', 'Song', 'Artist - Album', 'http://image', is_current=True,
                         duration=212.4),
           rc.BrowseItem('mpdcast:queue:2', 'Radio', '', 'http://logo', is_radio=True)]
  assert channel.send_browse_content('MPD', items)
  assert socket_client.app_messages == [(rc.NAMESPACE_MPDCAST, {
    'type': 'BROWSE', 'title': 'MPD', 'items': [
      {'entity': 'mpdcast:queue:1', 'title': 'Song', 'subtitle': 'Artist - Album', 'image': 'http://image',
       'isRadio': False, 'isCurrent': True, 'duration': 212.4},
      {'entity': 'mpdcast:queue:2', 'title': 'Radio', 'subtitle': '', 'image': 'http://logo',
       'isRadio': True, 'isCurrent': False, 'duration': None}]})]


@pytest.mark.parametrize('send', [
  lambda channel: channel.send_state(rc.ReceiverState()),
  lambda channel: channel.send_selected(1),
  lambda channel: channel.send_browse_content('MPD', []),
])
def test_nothing_is_sent_without_running_receiver_app(channel, send):
  # not registered at a socket client
  assert not send(channel)
  # registered, but another app is running
  socket_client = FakeSocketClient(app_namespaces=[])
  channel.registered(socket_client)
  assert not send(channel)
  assert socket_client.app_messages == []
