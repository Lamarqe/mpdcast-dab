"""Tests of reading the MPD configuration (mpd.conf)."""

import pytest

from mpdcast_dab.mpdcast.mpd_config import MpdConfig


def config(tmp_path, text):
  path = tmp_path / 'mpd.conf'
  path.write_text(text, encoding='utf-8')
  return MpdConfig(str(path))


def test_reads_ports_and_device_name(tmp_path):
  mpd_config = config(tmp_path, '''
music_directory "/music"
port "6601"
audio_output {
  type "alsa"
  name "Speaker"
}
audio_output {
  type   "httpd"
  name   "Nest Hub"
  port   "8000"
}
''')
  assert mpd_config.initialize()
  assert (mpd_config.port, mpd_config.streaming_port, mpd_config.device_name) == (6601, 8000, 'Nest Hub')


def test_default_mpd_port(tmp_path):
  mpd_config = config(tmp_path, 'audio_output {\n type "httpd"\n name "Hub"\n port "8000"\n}\n')
  assert mpd_config.initialize()
  assert mpd_config.port == 6600


def test_curly_brace_group_at_the_beginning(tmp_path):
  mpd_config = config(tmp_path, 'audio_output {\n type "httpd"\n name "Hub"\n port "8000"\n}\n')
  assert mpd_config.initialize()
  assert mpd_config.streaming_port == 8000


def test_global_setting_after_a_group(tmp_path):
  mpd_config = config(tmp_path, 'audio_output {\n type "alsa"\n name "Speaker"\n}\nport "6602"\n'
                                'audio_output {\n type "httpd"\n name "Hub"\n port "8000"\n}\n')
  assert mpd_config.initialize()
  assert (mpd_config.port, mpd_config.streaming_port) == (6602, 8000)


def test_global_setting_after_a_group_with_the_same_key(tmp_path):
  mpd_config = config(tmp_path, 'audio_output {\n type "httpd"\n name "Hub"\n port "8000"\n}\nport "6602"\n')
  assert mpd_config.initialize()
  assert (mpd_config.port, mpd_config.streaming_port) == (6602, 8000)


def test_comments_and_unquoted_values(tmp_path):
  mpd_config = config(tmp_path, '# MPD configuration\nport 6601   # the MPD port\naudio_output {\n'
                                ' type httpd\n name "Nest Hub"   # cast device\n port 8000\n}\n')
  assert mpd_config.initialize()
  assert (mpd_config.port, mpd_config.streaming_port, mpd_config.device_name) == (6601, 8000, 'Nest Hub')


def test_missing_file(tmp_path):
  assert not MpdConfig(str(tmp_path / 'missing.conf')).initialize()


@pytest.mark.parametrize('text', [
  'port "6600"\n',
  'audio_output {\n type "alsa"\n name "Speaker"\n}\n',
  'audio_output {\n type "httpd"\n name "Hub"\n}\n',
  'audio_output {\n type "httpd"\n name "Hub"\n port "http"\n}\n',
  'audio_output {\n type "httpd"\n name ""\n port "8000"\n}\n',
  'audio_output {\n type "httpd"\n port "8000"\n}\n',
  'port "mpd"\naudio_output {\n type "httpd"\n name "Hub"\n port "8000"\n}\n',
  'audio_output {\n type "httpd"\n name "Hub"\n port "8000"\n',
  'audio_output {\n type "httpd"\n name "Hub" "Nest"\n}\n',
  'name "unterminated\n',
])
def test_invalid_configurations(tmp_path, text):
  assert not config(tmp_path, text).initialize()
