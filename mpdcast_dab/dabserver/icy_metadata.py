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

"""ICY (Shoutcast) metadata for the MPEG-TS streams with embedded DAB+ label."""

class IcyMetadataInserter():
  """Inserts ICY (Shoutcast) metadata blocks into a byte stream every `metaint` bytes."""

  def __init__(self, metaint: int = 16000) -> None:
    self.metaint            = metaint
    self._bytes_until_meta  = metaint
    self._pending_title: str | None = None

  def set_title(self, title: str) -> None:
    # sent with the next metadata block
    self._pending_title = title

  def _metadata_block(self) -> bytes:
    if self._pending_title is None:
      # empty block: no change
      return b'\x00'
    # ICY has no escaping. Avoid the end marker inside the title
    title = self._pending_title.replace("';", "' ;")
    self._pending_title = None
    payload = ("StreamTitle='" + title + "';").encode('utf-8')[:255 * 16]
    blocks = (len(payload) + 15) // 16
    return bytes([blocks]) + payload.ljust(blocks * 16, b'\x00')

  def process(self, data: bytes) -> bytes:
    out = []
    while len(data) >= self._bytes_until_meta:
      out.append(data[:self._bytes_until_meta])
      out.append(self._metadata_block())
      data = data[self._bytes_until_meta:]
      self._bytes_until_meta = self.metaint
    out.append(data)
    self._bytes_until_meta -= len(data)
    return b''.join(out)
