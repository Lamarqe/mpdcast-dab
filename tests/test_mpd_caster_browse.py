"""Tests of the MPD state and the browse content (selectable queue entries) sent to the cast receiver."""

import logging

import mpd.base
import pytest

from mpdcast_dab.mpdcast.cast_data import DEFAULT_IMAGE
from mpdcast_dab.mpdcast import browse, mpd_caster
from mpdcast_dab.mpdcast.song import Song
from mpdcast_dab.mpdcast import receiver_channel as rc
from mpdcast_dab.mpdcast.receiver_channel import ReceiverCommand, ReceiverState
from mpdcast_dab.mpdcast.receiver_commands import receiver_state
from tests.conftest import (DAB_STATION, patch_sources, LOCAL_SONG, MY_IP, MY_PORT, WEB_RADIO, set_playing, settle,
                            start_casting, start_playing, until)


def queue_song(position, album='Christmas', artist='Michael Buble', **tags):
  return {'file': f'Music/{album}/{position:02d} - Song {position}.m4a', 'title': f'Song {position}',
          'artist': artist, 'album': album, 'id': str(100 + position), 'pos': str(position),
          'duration': '200.400', **tags}


async def cast_song_of_queue(caster, fake_mpd, cast_device, queue, position, **status):
  fake_mpd.queue = queue
  fake_mpd.status_data.update(playlistlength=str(len(queue)), **status)
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, queue[position])
  await until(lambda: cast_device.channel.browse_contents)


# MPD state

@pytest.mark.parametrize('status, state', [
  ({}, ReceiverState(has_previous=True)),
  ({'nextsong': '2'}, ReceiverState(has_next=True, has_previous=True)),
  ({'song': '0'}, ReceiverState()),
  ({'song': '0', 'repeat': '1'}, ReceiverState(has_previous=True, repeat_mode=rc.REPEAT_ALL)),
  ({'song': '0', 'random': '1'}, ReceiverState(has_previous=True, shuffle=True)),
  ({'repeat': '1', 'single': '1'}, ReceiverState(has_previous=True, repeat_mode=rc.REPEAT_SINGLE)),
])
async def test_mpd_state(caster, fake_mpd, cast_device, status, state, caplog):
  await start_casting(caster, fake_mpd, cast_device)
  with caplog.at_level(logging.INFO):
    await start_playing(fake_mpd, cast_device, LOCAL_SONG, **status)
  assert cast_device.channel.states == [state]
  assert f'Receiver state: {state}' in caplog.text


async def test_mpd_state_without_current_song(caster):
  assert receiver_state({'state': 'stop'}) == ReceiverState()


async def test_paused_state(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  fake_mpd.status_data['state'] = 'pause'
  fake_mpd.notify()
  await until(lambda: len(cast_device.channel.states) == 2)
  assert cast_device.channel.states[-1].paused


async def test_unchanged_state_is_not_sent_again(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  fake_mpd.notify(['mixer'])
  await settle()
  assert len(cast_device.channel.states) == 1


async def test_state_is_sent_again_when_the_receiver_app_runs(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  cast_device.channel.is_active = False
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  assert cast_device.channel.states == []
  cast_device.channel.is_active = True
  fake_mpd.notify(['mixer'])
  await until(lambda: cast_device.channel.states)


# browse content

async def test_queue_entries(caster, fake_mpd, cast_device, caplog):
  queue = [queue_song(0), queue_song(1, duration='0.000'), dict(WEB_RADIO, pos='2')]
  with caplog.at_level(logging.INFO):
    await cast_song_of_queue(caster, fake_mpd, cast_device, queue, 0)
  [(title, items)] = cast_device.channel.browse_contents
  assert title == 'MPD'
  assert items[0] == rc.BrowseItem(entity='mpdcast:queue:100', title='Song 0', subtitle='Michael Buble - Christmas',
                                   image_url=DEFAULT_IMAGE, is_radio=False, is_current=True,
                                   duration=200.4)
  assert (items[1].is_current, items[1].duration) == (False, None)
  assert items[2] == rc.BrowseItem(entity='mpdcast:queue:31', title='Artist - Track', subtitle='Example Radio',
                                   image_url=f'http://{MY_IP}:{MY_PORT}/cast_receiver/res/radio.png',
                                   is_radio=True, is_current=False, duration=None)
  assert 'Browse content: 3 entries of the MPD queue, starting at position 0' in caplog.text


@pytest.mark.parametrize('song, title, subtitle', [
  ({'file': 'Music/untagged.mp3', 'id': '1', 'pos': '0'}, 'untagged.mp3', ''),
  ({'file': 'untagged.mp3', 'id': '1', 'pos': '0'}, 'untagged.mp3', ''),
  ({'file': 'Music/Song%20100.mp3', 'id': '1', 'pos': '0', 'artist': 'Artist'}, 'Song%20100.mp3', 'Artist'),
  ({'file': 'Music/x.mp3', 'id': '1', 'pos': '0', 'album': 'Album'}, 'x.mp3', 'Album'),
  ({'file': 'http://h:9981/stream/channelname/SWR1%20RP', 'id': '1', 'pos': '0'}, 'SWR1 RP', ''),
  ({'file': 'http://radio/stream', 'id': '1', 'pos': '0', 'name': 'Radio'}, 'Radio', ''),
  ({'file': 'http://radio/stream', 'id': '1', 'pos': '0', 'name': 'Radio', 'title': 'Track'}, 'Track', 'Radio'),
])
def test_titles_of_queue_entries(song, title, subtitle):
  item = browse.create_browse_item(Song.from_mpd(song), 'image')
  assert (item.title, item.subtitle) == (title, subtitle)


@pytest.mark.parametrize('current, length, start', [
  (None, 100, 0), (0, 100, 0), (3, 100, 0), (50, 100, 45), (98, 100, 70), (10, 20, 0), (2, 8, 0),
])
def test_window_around_the_current_entry(current, length, start):
  assert browse.window_start(current, length) == start


async def test_window_of_a_long_queue(caster, fake_mpd, cast_device):
  queue = [queue_song(position) for position in range(100)]
  await cast_song_of_queue(caster, fake_mpd, cast_device, queue, 50)
  [(_, items)] = cast_device.channel.browse_contents
  assert fake_mpd.commands('playlistinfo') == [('playlistinfo', '45:75')]
  assert [item.title for item in items][:6] == [f'Song {position}' for position in range(45, 51)]
  assert [item.is_current for item in items].index(True) == 5


async def test_browse_content_follows_the_current_entry(caster, fake_mpd, cast_device):
  queue = [queue_song(position) for position in range(100)]
  await cast_song_of_queue(caster, fake_mpd, cast_device, queue, 50)
  await start_playing(fake_mpd, cast_device, queue[51])
  await until(lambda: len(cast_device.channel.browse_contents) == 2)
  assert fake_mpd.commands('playlistinfo')[-1] == ('playlistinfo', '46:76')
  # unchanged queue and position: not sent again
  fake_mpd.notify(['mixer'])
  await settle()
  assert len(cast_device.channel.browse_contents) == 2


async def test_modified_queue_is_sent_again(caster, fake_mpd, cast_device):
  queue = [queue_song(position) for position in range(3)]
  await cast_song_of_queue(caster, fake_mpd, cast_device, queue, 0, playlist='5')
  fake_mpd.queue.append(queue_song(3))
  fake_mpd.status_data.update(playlist='6', playlistlength='4')
  fake_mpd.notify(['playlist'])
  await until(lambda: len(cast_device.channel.browse_contents) == 2)
  assert len(cast_device.channel.browse_contents[-1][1]) == 4


async def test_covers_are_read_once_per_album(caster, fake_mpd, cast_device):
  queue = [queue_song(0), queue_song(1), queue_song(2, album='Other'), queue_song(3, album=None, artist='X')]
  queue[3].pop('album')
  for song in queue:
    fake_mpd.pictures[song['file']] = {'type': 'image/jpeg', 'binary': song['file'].encode()}
  await cast_song_of_queue(caster, fake_mpd, cast_device, queue, 0)
  [(_, items)] = cast_device.channel.browse_contents
  read = [call[1] for call in fake_mpd.commands('readpicture')]
  # (the current song is also read for its details)
  assert read.count(queue[0]['file']) == 3
  assert queue[1]['file'] not in read
  assert items[1].image_url == items[0].image_url
  assert items[2].image_url.endswith('Song%202.m4a')
  assert items[3].image_url.endswith('Song%203.m4a')


async def test_cover_of_a_song_with_multiple_album_tags(caster, fake_mpd, cast_device):
  song = queue_song(0, album=['Multi', 'Album'])
  fake_mpd.pictures[song['file']] = {'type': 'image/jpeg', 'binary': b'JPEG'}
  assert (await caster._browse.cover(fake_mpd, Song.from_mpd(song))).endswith('Song%200.m4a')
  # the cover is cached by the first album tag
  [(_, album)] = caster._browse._covers.keys()
  assert album == 'Multi'


def test_song_with_multiple_tags():
  # MPD reports multiple tags as list: the first one is used
  song = Song.from_mpd(queue_song(0, artist=['First', 'Second'], album=['Multi', 'Album']))
  assert browse.create_browse_item(song, 'image').subtitle == 'First - Multi'


async def test_queue_entries_without_file_are_skipped(caster, fake_mpd, cast_device):
  queue = [queue_song(0), {'id': '5', 'pos': '1'}]
  await cast_song_of_queue(caster, fake_mpd, cast_device, queue, 0)
  [(_, items)] = cast_device.channel.browse_contents
  assert len(items) == 1


async def test_entries_without_cover(caster, fake_mpd, cast_device, caplog):
  queue = [queue_song(0), queue_song(1, album='Other')]
  original_readpicture = fake_mpd.readpicture
  async def readpicture(uri):
    if uri == queue[1]['file']:
      raise mpd.base.CommandError('No such file')
    return await original_readpicture(uri)
  fake_mpd.readpicture = readpicture
  with caplog.at_level(logging.DEBUG):
    await cast_song_of_queue(caster, fake_mpd, cast_device, queue, 0)
  [(_, items)] = cast_device.channel.browse_contents
  assert [item.image_url for item in items] == [DEFAULT_IMAGE] * 2
  assert 'No cover for Music/Other/01 - Song 1.m4a: No such file' in caplog.text


async def test_station_logos(caster, fake_mpd, cast_device, monkeypatch):
  dab_logo = f'http://{MY_IP}:{MY_PORT}/picons/5C_Schwarzwaldradio.png'
  tvh_url = 'http://192.168.2.48:9981/stream/channelname/BAYERN%203'

  class Station:
    def __init__(self, song_url, logo_url=None):
      self.song_url = song_url
    async def initialize(self):
      return False
    def logo_url(self, picons_dir, receiver_url):
      return dab_logo if self.song_url == DAB_STATION['file'] else None

  class Channel:
    calls = []
    def __init__(self, song_url):
      self.song_url = song_url
    async def initialize(self):
      Channel.calls.append(self.song_url)
      return self.song_url == tvh_url or 'failing' in self.song_url
    async def image_url(self):
      if 'failing' in self.song_url:
        raise ValueError('invalid response')
      return 'http://192.168.2.48:9981/imagecache/357'

  patch_sources(monkeypatch, Channel, Station)
  queue = [dict(DAB_STATION, pos='0'), {'file': tvh_url, 'id': '2', 'pos': '1'},
           {'file': 'http://tvh/stream/channelname/failing', 'id': '3', 'pos': '2'}, dict(WEB_RADIO, pos='3')]
  await cast_song_of_queue(caster, fake_mpd, cast_device, queue, 0)
  [(_, items)] = cast_device.channel.browse_contents
  radio_image = f'http://{MY_IP}:{MY_PORT}/cast_receiver/res/radio.png'
  assert [item.image_url for item in items] == [dab_logo, 'http://192.168.2.48:9981/imagecache/357',
                                                radio_image, radio_image]
  assert all(item.is_radio for item in items)
  # the logos are looked up once per stream
  tvh_lookups = len(Channel.calls)
  fake_mpd.status_data['playlist'] = '7'
  fake_mpd.notify(['playlist'])
  await until(lambda: len(cast_device.channel.browse_contents) == 2)
  assert len(Channel.calls) == tvh_lookups


async def test_failing_queue_query(caster, fake_mpd, cast_device, caplog):
  fake_mpd.failures['playlistinfo'] = mpd.base.CommandError('Bad song index')
  with caplog.at_level(logging.WARNING):
    await cast_song_of_queue_without_wait(caster, fake_mpd, cast_device)
    await until(lambda: 'Failed to read the MPD queue: Bad song index' in caplog.text)
  assert cast_device.channel.browse_contents == []


async def cast_song_of_queue_without_wait(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)


async def test_browse_content_is_sent_again_when_the_receiver_app_runs(caster, fake_mpd, cast_device):
  fake_mpd.queue = [queue_song(0)]
  fake_mpd.status_data['playlistlength'] = '1'
  await start_casting(caster, fake_mpd, cast_device)
  cast_device.channel.is_active = False
  await start_playing(fake_mpd, cast_device, fake_mpd.queue[0])
  await settle()
  assert cast_device.channel.browse_contents == []
  cast_device.channel.is_active = True
  fake_mpd.notify(['mixer'])
  await until(lambda: cast_device.channel.browse_contents)


async def test_browse_content_without_channel(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  caster.device.channel = None
  await caster._browse.update(fake_mpd, caster.device.channel, {'playlist': '1', 'song': '0'})
  caster._update_receiver_state({'state': 'play'})
  assert fake_mpd.commands('playlistinfo') == []


async def test_commands_without_effect(caster, fake_mpd, cast_device):
  await start_casting(caster, fake_mpd, cast_device)
  await start_playing(fake_mpd, cast_device, LOCAL_SONG)
  calls = len(fake_mpd.calls)
  # a select without entity / a seek without position (rejected by the channel anyway)
  await caster._commands.execute(ReceiverCommand(rc.COMMAND_SELECT))
  await caster._commands.execute(ReceiverCommand(rc.COMMAND_SEEK))
  assert fake_mpd.calls[calls:] == []
