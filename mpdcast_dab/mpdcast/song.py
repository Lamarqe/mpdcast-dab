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

"""An entry of the MPD queue (a song or a radio stream), as reported by currentsong / playlistinfo."""

from __future__ import annotations
import dataclasses
import urllib.parse
from typing import Any

# cast stream types: radio streams are live, songs are seekable (via MPD).
# The touch UI of the cast device (Nest Hub) does not offer seeking within live streams.
STREAM_TYPE_LIVE     = 'LIVE'
STREAM_TYPE_BUFFERED = 'BUFFERED'


def first_tag(value: Any) -> str | None:
  """A tag value of MPD. Tags which occur multiple times are reported as list: use the first one."""
  if isinstance(value, list):
    value = value[0] if value else None
  return str(value) if value else None


def parse_seconds(value: Any) -> float | None:
  """A positive time in seconds reported by MPD (eg duration, elapsed), None if unknown."""
  try:
    seconds = float(value)
  except (TypeError, ValueError):
    return None
  return seconds if seconds > 0 else None


@dataclasses.dataclass(frozen=True)
class Song:  # pylint: disable=too-many-instance-attributes
  file:     str
  song_id:  str | None = None
  # position in the queue (as reported by MPD, comparable with the 'song' of the MPD status)
  position: str | None = None
  title:    str | None = None
  # name of a radio stream (ICY name, name of the playlist entry)
  name:     str | None = None
  artist:   str | None = None
  album:    str | None = None
  # None if unknown (MPD reports 0 for radio streams and songs without known duration)
  duration: float | None = None

  @staticmethod
  def from_mpd(info: dict[str, Any] | None) -> Song | None:
    """The song of an MPD response, None if there is none (eg empty currentsong)."""
    if not info or not info.get('file'):
      return None
    return Song(file     = info['file'],
                song_id  = first_tag(info.get('id')),
                position = first_tag(info.get('pos')),
                title    = first_tag(info.get('title')),
                name     = first_tag(info.get('name')),
                artist   = first_tag(info.get('artist')),
                album    = first_tag(info.get('album')),
                duration = parse_seconds(first_tag(info.get('duration'))))

  @property
  def is_stream(self) -> bool:
    return self.file.startswith('http')

  @property
  def stream_type(self) -> str:
    return STREAM_TYPE_LIVE if self.is_stream else STREAM_TYPE_BUFFERED

  @property
  def directory(self) -> str:
    return self.file.rsplit('/', 1)[0] if '/' in self.file else ''

  @property
  def file_name(self) -> str:
    """The last part of the file name / URL. URLs of streams are decoded (eg %20 -> space)."""
    file_name = self.file.rsplit('/', 1)[-1]
    return urllib.parse.unquote(file_name) if self.is_stream else file_name


def stream_type_of(song: Song | None) -> str:
  """Stream type to load for the song (live without current song)"""
  return song.stream_type if song else STREAM_TYPE_LIVE
