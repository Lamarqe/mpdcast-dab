"""Tests of the commands of the cast receiver (touch UI, Google Home app, ...), executed by MPD."""

import asyncio
import logging

import mpd.base
import pytest

from mpdcast_dab.mpdcast import cast_device as device_module
from mpdcast_dab.mpdcast import mpd_caster, song
from mpdcast_dab.mpdcast import receiver_channel as rc
from mpdcast_dab.mpdcast.receiver_channel import ReceiverCommand
from tests.conftest import (LOCAL_SONG, WEB_RADIO, set_playing, settle, start_casting, start_playing, until)


@pytest.fixture(name='casting')
async def fixture_casting(caster, fake_mpd, cast_device):
  """Casting a local song."""
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG, elapsed='10.0')
  return caster


async def command(device, fake_mpd, receiver_command, expected_calls=1):
  """Sends the command of the receiver and waits until MPD got the given number of new calls."""
  calls = len(fake_mpd.calls)
  device.channel.command(receiver_command)
  await until(lambda: len(fake_mpd.calls) >= calls + expected_calls)
  await settle()
  return fake_mpd.calls[calls:]


@pytest.mark.parametrize('command_name, mpd_call', [
  (rc.COMMAND_NEXT, ('next',)),
  (rc.COMMAND_PREVIOUS, ('previous',)),
  (rc.COMMAND_PAUSE, ('pause', 1)),
  (rc.COMMAND_STOP, ('stop',)),
])
async def test_simple_commands(casting, fake_mpd, cast_device, command_name, mpd_call, caplog):
  with caplog.at_level(logging.INFO):
    calls = await command(cast_device, fake_mpd, ReceiverCommand(command_name))
  assert calls == [mpd_call]
  assert f'Command from cast device: {command_name}' in caplog.text


async def test_commands_are_ignored_when_not_casting(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  cast_device.channel.command(ReceiverCommand(rc.COMMAND_NEXT))
  await settle()
  assert fake_mpd.commands('next') == []


async def test_commands_are_ignored_without_mpd_connection(casting, fake_mpd, cast_device):
  fake_mpd.connected = False
  cast_device.channel.command(ReceiverCommand(rc.COMMAND_NEXT))
  await settle()
  assert fake_mpd.commands('next') == []


async def test_failing_command_is_logged(casting, fake_mpd, cast_device, caplog):
  fake_mpd.failures['next'] = mpd.base.CommandError('Not playing')
  with caplog.at_level(logging.WARNING):
    await command(cast_device, fake_mpd, ReceiverCommand(rc.COMMAND_NEXT))
  assert 'Failed to execute command next: Not playing' in caplog.text


@pytest.mark.parametrize('shuffle, random_before, expected', [
  (True, '0', 1),
  (False, '1', 0),
  (None, '0', 1),
  (None, '1', 0),
])
async def test_shuffle(casting, fake_mpd, cast_device, shuffle, random_before, expected):
  fake_mpd.status_data['random'] = random_before
  calls = await command(cast_device, fake_mpd, ReceiverCommand(rc.COMMAND_SHUFFLE, shuffle=shuffle),
                        expected_calls=1 if shuffle is not None else 2)
  assert calls[-1] == ('random', expected)


@pytest.mark.parametrize('repeat_mode, mpd_calls', [
  (rc.REPEAT_OFF, [('repeat', 0), ('single', 0)]),
  (rc.REPEAT_ALL, [('repeat', 1), ('single', 0)]),
  (rc.REPEAT_SINGLE, [('repeat', 1), ('single', 1)]),
  (rc.REPEAT_ALL_AND_SHUFFLE, [('repeat', 1), ('single', 0), ('random', 1)]),
])
async def test_repeat(casting, fake_mpd, cast_device, repeat_mode, mpd_calls):
  calls = await command(cast_device, fake_mpd, ReceiverCommand(rc.COMMAND_REPEAT, repeat_mode=repeat_mode),
                        expected_calls=len(mpd_calls))
  assert calls == mpd_calls


async def test_repeat_with_unknown_mode(casting, fake_mpd, cast_device):
  calls = len(fake_mpd.calls)
  await casting._commands._repeat(None)
  assert fake_mpd.calls[calls:] == []


async def test_play_resumes_paused_mpd(casting, fake_mpd, cast_device):
  fake_mpd.status_data['state'] = 'pause'
  calls = await command(cast_device, fake_mpd, ReceiverCommand(rc.COMMAND_PLAY), expected_calls=2)
  assert calls == [('status',), ('pause', 0)]


async def test_play_starts_stopped_mpd(casting, fake_mpd, cast_device):
  fake_mpd.status_data['state'] = 'stop'
  calls = await command(cast_device, fake_mpd, ReceiverCommand(rc.COMMAND_PLAY), expected_calls=2)
  assert calls == [('status',), ('play',)]


async def test_play_while_mpd_plays_reloads_the_stream(casting, fake_mpd, cast_device):
  updates = len(cast_device.controller.metadata_updates())
  cast_device.channel.command(ReceiverCommand(rc.COMMAND_PLAY))
  await until(lambda: len(cast_device.controller.metadata_updates()) > updates)
  assert len(cast_device.controller.loads()) == 2


async def test_play_while_mpd_plays_without_song(casting, fake_mpd, cast_device):
  fake_mpd.current_song = {}
  updates = len(cast_device.controller.metadata_updates())
  cast_device.channel.command(ReceiverCommand(rc.COMMAND_PLAY))
  await until(lambda: len(cast_device.controller.loads()) == 2)
  await settle()
  assert len(cast_device.controller.metadata_updates()) == updates


async def test_seek_reloads_the_stream(casting, fake_mpd, cast_device, caplog):
  updates = len(cast_device.controller.metadata_updates())
  fake_mpd.status_data['elapsed'] = '87.2'
  with caplog.at_level(logging.INFO):
    cast_device.channel.command(ReceiverCommand(rc.COMMAND_SEEK, position=87.2))
    await until(lambda: len(cast_device.controller.metadata_updates()) > updates)
  assert fake_mpd.commands('seekcur') == [('seekcur', '87.2')]
  assert 'Seeking to 87.2 s' in caplog.text
  assert len(cast_device.controller.loads()) == 2
  assert cast_device.controller.metadata_updates()[-1][4]['progress']['elapsed'] == 87.2
  assert not casting._commands.seeking


async def test_seek_while_paused_does_not_reload(casting, fake_mpd, cast_device):
  fake_mpd.status_data['state'] = 'pause'
  updates = len(cast_device.controller.metadata_updates())
  cast_device.channel.command(ReceiverCommand(rc.COMMAND_SEEK, position=50))
  await until(lambda: len(cast_device.controller.metadata_updates()) > updates)
  assert len(cast_device.controller.loads()) == 1


async def test_seek_of_a_radio_stream_is_ignored(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, WEB_RADIO)
  await command(cast_device, fake_mpd, ReceiverCommand(rc.COMMAND_SEEK, position=50))
  assert fake_mpd.commands('seekcur') == []
  assert not caster._commands.seeking


async def test_seek_without_current_song_is_ignored(casting, fake_mpd, cast_device):
  fake_mpd.current_song = {}
  await command(cast_device, fake_mpd, ReceiverCommand(rc.COMMAND_SEEK, position=50))
  assert fake_mpd.commands('seekcur') == []


async def test_seeks_during_a_seek_are_combined(casting, fake_mpd, cast_device):
  # seekcur takes some time, meanwhile further seeks arrive (eg dragging the progress bar)
  original_seekcur = fake_mpd.seekcur
  async def slow_seekcur(position):
    await original_seekcur(position)
    await asyncio.sleep(0.02)
  fake_mpd.seekcur = slow_seekcur
  loads = len(cast_device.controller.loads())
  for position in (10, 20, 30):
    cast_device.channel.command(ReceiverCommand(rc.COMMAND_SEEK, position=position))
  await until(lambda: len(fake_mpd.commands('seekcur')) == 2 and not casting._commands.seeking)
  await settle()
  # the first seek, then the latest requested position, with one reload
  assert fake_mpd.commands('seekcur') == [('seekcur', '10.0'), ('seekcur', '30.0')]
  assert len(cast_device.controller.loads()) == loads + 1


async def test_seek_during_the_reload_seeks_again(casting, fake_mpd, cast_device):
  cast_device.controller.auto_session = False
  loads = len(cast_device.controller.loads())
  cast_device.channel.command(ReceiverCommand(rc.COMMAND_SEEK, position=10))
  await until(lambda: len(cast_device.controller.loads()) == loads + 1)
  # a further seek while the stream gets reloaded
  cast_device.channel.command(ReceiverCommand(rc.COMMAND_SEEK, position=20))
  await settle()
  cast_device.controller.report_media_session()
  await until(lambda: len(cast_device.controller.loads()) == loads + 2)
  cast_device.controller.report_media_session()
  await until(lambda: not casting._commands.seeking)
  assert fake_mpd.commands('seekcur') == [('seekcur', '10.0'), ('seekcur', '20.0')]


async def test_select_an_entry_of_the_queue(casting, fake_mpd, cast_device):
  selected = dict(LOCAL_SONG, file='Christmas/05 - Winter Wonderland.m4a', title='Winter Wonderland',
                  id='15', pos='5')
  original_playid = fake_mpd.playid
  async def playid(song_id):
    await original_playid(song_id)
    set_playing(fake_mpd, selected)
  fake_mpd.playid = playid
  updates = len(cast_device.controller.metadata_updates())
  cast_device.controller.auto_session = False
  cast_device.channel.command(ReceiverCommand(rc.COMMAND_SELECT, entity=rc.ENTITY_QUEUE_PREFIX + '15',
                                              selection_id=7))
  # MPD switched: the receiver gets the confirmation and loads the stream
  await until(lambda: cast_device.channel.selected == [7])
  assert fake_mpd.commands('playid') == [('playid', 15)]
  cast_device.controller.report_media_session()
  await until(lambda: len(cast_device.controller.metadata_updates()) > updates)
  assert cast_device.controller.metadata_updates()[-1][1] == 'Winter Wonderland'
  assert casting.device.stream_type == song.STREAM_TYPE_BUFFERED


async def test_select_without_selection_id(casting, fake_mpd, cast_device):
  updates = len(cast_device.controller.metadata_updates())
  cast_device.channel.command(ReceiverCommand(rc.COMMAND_SELECT, entity=rc.ENTITY_QUEUE_PREFIX + '11'))
  await until(lambda: fake_mpd.commands('playid'))
  cast_device.controller.report_media_session()
  await until(lambda: len(cast_device.controller.metadata_updates()) > updates)
  assert cast_device.channel.selected == []


async def test_select_timeout(casting, fake_mpd, cast_device, monkeypatch, caplog):
  monkeypatch.setattr(device_module, 'CAST_LOAD_TIMEOUT', 0.05)
  updates = len(cast_device.controller.metadata_updates())
  with caplog.at_level(logging.WARNING):
    cast_device.channel.command(ReceiverCommand(rc.COMMAND_SELECT, entity=rc.ENTITY_QUEUE_PREFIX + '11',
                                                selection_id=3))
    await until(lambda: len(cast_device.controller.metadata_updates()) > updates)
  assert 'Timeout while waiting for the cast device to load the selected entry' in caplog.text


async def test_failing_select_confirms_anyway(casting, fake_mpd, cast_device, caplog):
  fake_mpd.failures['playid'] = mpd.base.CommandError('No such song')
  with caplog.at_level(logging.WARNING):
    cast_device.channel.command(ReceiverCommand(rc.COMMAND_SELECT, entity=rc.ENTITY_QUEUE_PREFIX + '99',
                                                selection_id=4))
    await until(lambda: 'Failed to execute command select: No such song' in caplog.text)
  assert cast_device.channel.selected == [4]


async def test_select_with_lost_channel_and_without_current_song(casting, fake_mpd, cast_device, monkeypatch):
  monkeypatch.setattr(device_module, 'CAST_LOAD_TIMEOUT', 0.05)
  fake_mpd.current_song = {}
  casting.device.channel = None
  updates = len(cast_device.controller.metadata_updates())
  await casting._commands._select(rc.ENTITY_QUEUE_PREFIX + '11', 5)
  assert cast_device.channel.selected == []
  assert len(cast_device.controller.metadata_updates()) == updates
