"""Tests of the MPD queue entries."""

import pytest

from mpdcast_dab.mpdcast.song import STREAM_TYPE_BUFFERED, STREAM_TYPE_LIVE, Song, first_tag, parse_seconds


def test_song_of_mpd():
  song = Song.from_mpd({'file': 'Music/Album/01 - Song.m4a', 'id': '11', 'pos': '1', 'title': 'Song',
                        'artist': ['First', 'Second'], 'album': 'Album', 'duration': '212.393', 'time': '212',
                        'last-modified': '2024-12-23T14:43:46Z'})
  assert song == Song(file='Music/Album/01 - Song.m4a', song_id='11', position='1', title='Song', artist='First',
                      album='Album', duration=212.393)
  assert not song.is_stream
  assert song.stream_type == STREAM_TYPE_BUFFERED
  assert (song.directory, song.file_name) == ('Music/Album', '01 - Song.m4a')


def test_radio_stream():
  song = Song.from_mpd({'file': 'http://192.168.2.48:8864/stream/5C/SWR1%20RP', 'id': '2', 'pos': '0',
                        'duration': '0.000'})
  assert song.is_stream
  assert song.stream_type == STREAM_TYPE_LIVE
  assert song.duration is None
  assert song.file_name == 'SWR1 RP'


def test_song_without_directory():
  assert Song('song%20.mp3').directory == ''
  assert Song('song%20.mp3').file_name == 'song%20.mp3'


@pytest.mark.parametrize('info', [None, {}, {'id': '1'}, {'file': ''}])
def test_no_song(info):
  assert Song.from_mpd(info) is None


@pytest.mark.parametrize('value, tag', [('A', 'A'), (['A', 'B'], 'A'), ([], None), ('', None), (None, None), (3, '3')])
def test_first_tag(value, tag):
  assert first_tag(value) == tag


@pytest.mark.parametrize('value, seconds', [('12.5', 12.5), ('0.000', None), ('-1', None), ('x', None), (None, None)])
def test_parse_seconds(value, seconds):
  assert parse_seconds(value) == seconds
