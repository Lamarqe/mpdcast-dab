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

"""Reading the parts of the MPD configuration (mpd.conf) which are relevant for casting."""

import logging
import shlex

logger = logging.getLogger(__name__)

DEFAULT_MPD_PORT = 6600

# settings: key -> value, groups (like audio_output { ... }): name -> list of their settings
Settings = dict[str, str]


def parse_mpd_conf(text: str) -> tuple[Settings, dict[str, list[Settings]]]:
  """
  Parses the MPD configuration format: lines 'key "value"' (quotes optional, # starts a comment)
  and groups 'name {' ... '}' of such lines. Groups may occur multiple times.
  """
  settings: Settings = {}
  groups: dict[str, list[Settings]] = {}
  group: Settings | None = None
  for line_number, line in enumerate(text.splitlines(), 1):
    try:
      tokens = shlex.split(line, comments=True)
    except ValueError as exc:
      raise SyntaxError(f'line {line_number}: {exc}') from exc
    if not tokens:
      continue
    if tokens == ['}'] and group is not None:
      group = None
    elif len(tokens) == 2 and tokens[1] == '{' and group is None:
      group = {}
      groups.setdefault(tokens[0], []).append(group)
    elif len(tokens) == 2:
      (group if group is not None else settings)[tokens[0]] = tokens[1]
    else:
      raise SyntaxError(f'line {line_number}: invalid setting: {line.strip()}')
  if group is not None:
    raise SyntaxError('missing } at the end of a group')
  return settings, groups


class MpdConfig():
  """The MPD port, and port / name of the httpd output (the stream which gets cast)."""

  def __init__(self, filename: str) -> None:
    self._filename:      str = filename
    self.port:           int = DEFAULT_MPD_PORT
    self.streaming_port: int = 0
    self.device_name:    str = ''

  def initialize(self) -> bool:
    try:
      self.load()
      return True
    except (OSError, SyntaxError) as error:
      logger.warning('Failed to read MPD Cast configuration. Disabling.')
      logger.warning(str(error))
      return False

  def load(self) -> None:
    logger.info('Loading config from %s', self._filename)
    with open(self._filename, 'r', encoding='utf-8') as cfg_file:
      settings, groups = parse_mpd_conf(cfg_file.read())

    port = settings.get('port', str(DEFAULT_MPD_PORT))
    if not port.isdigit():
      raise SyntaxError('Invalid MPD port defined: ' + port + '.')
    self.port = int(port)

    httpd_outputs = [output for output in groups.get('audio_output', []) if output.get('type') == 'httpd']
    if not httpd_outputs:
      raise SyntaxError('No httpd audio output defined.')
    # (with multiple httpd outputs, the last one is used)
    httpd_output = httpd_outputs[-1]
    streaming_port = httpd_output.get('port')
    if streaming_port is None:
      raise SyntaxError('No httpd streaming port defined.')
    if not streaming_port.isdigit():
      raise SyntaxError('Invalid http streaming port defined: ' + streaming_port + '.')
    self.streaming_port = int(streaming_port)
    self.device_name = httpd_output.get('name', '')
    if not self.device_name:
      raise SyntaxError('No cast device name defined')
