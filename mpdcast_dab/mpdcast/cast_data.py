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

"""The details of the current song / show, as shown by the cast device."""

import dataclasses
from typing import Any

DEFAULT_IMAGE = 'https://www.musicpd.org/logo.png'


@dataclasses.dataclass(frozen=True)
class Progress:
  """Position within the current song or show, shown as progress bar by the cast receiver"""
  elapsed:  float
  duration: float
  # seeking is done by MPD (seekcur), so only songs of MPD (no radio streams) are seekable
  seekable: bool = False

  def custom_data(self) -> dict[str, Any]:
    return {'progress': {'elapsed': self.elapsed, 'duration': self.duration, 'seekable': self.seekable}}


@dataclasses.dataclass
class CastData:
  title:     str = ''
  artist:    str = ''
  image_url: str = ''
  # None: live stream without progress bar
  progress:  Progress | None = None
