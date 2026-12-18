"""Tests of the EPG store: merging of the received data, logos and the EPG file."""

import gzip
import json

from mpdcast_dab.dabserver import epg_store
from mpdcast_dab.dabserver.epg_store import EpgStore, image_size

NOW = 1_800_000_000.0
HOUR = 3600

PNG_32 = b'\x89PNG\r\n\x1a\n' + b'\x00\x00\x00\x0dIHDR' + (32).to_bytes(4, 'big') + (32).to_bytes(4, 'big') + b'png data'


class Clock:
  def __init__(self, now=NOW):
    self.now = now

  def __call__(self):
    return self.now


def service_information(sid=0xd711, logo='d711.png', width=128, height=128):
  return {'version': 0, 'ensemble': {'ecc': 0xe0, 'eid': 0x1147, 'sid': 0, 'scids': 0}, 'ensemble_names': {},
          'services': [{'bearers': [{'ecc': 0xe0, 'eid': 0x1147, 'sid': sid, 'scids': 0}],
                        'short_name': 'B1 Main', 'medium_name': 'BAYERN 1 Main ', 'long_name': '',
                        'short_description': '', 'long_description': '',
                        'multimedia': [{'url': logo, 'mime_value': '', 'type': 'logo_unrestricted',
                                        'width': width, 'height': height}],
                        'genres': []}]}


def programme(start, duration, name):
  return {'short_id': 1, 'id': '', 'short_name': '', 'medium_name': name, 'long_name': '',
          'short_description': '', 'long_description': '', 'start': start, 'local_time_offset': 3600,
          'duration': duration, 'on_air': True, 'recommended': False, 'multimedia': [],
          'genres': [{'href': 'urn:tva:metadata:cs:ContentCS:2002:3.6', 'type': 'main'}]}


def schedule(programmes, sid=0xd711, scope=None):
  return {'version': 0, 'scope_start': scope[0] if scope else 0, 'scope_end': scope[1] if scope else 0,
          'service': {'ecc': 0xe0, 'eid': 0x1147, 'sid': sid, 'scids': 0}, 'programmes': programmes}


def names(store, sid=0xd711):
  return [programme['medium_name'] for programme in store.programmes[sid]]


def test_schedule_replaces_the_programmes_of_its_scope(tmp_path):
  store = EpgStore(tmp_path, Clock())
  store.add_schedule(schedule([programme(NOW, HOUR, 'A'), programme(NOW + HOUR, HOUR, 'B')], scope=(NOW, NOW + 2 * HOUR)))
  store.add_schedule(schedule([programme(NOW + 2 * HOUR, HOUR, 'C')], scope=(NOW + 2 * HOUR, NOW + 3 * HOUR)))
  # an update of the first scope replaces A and B, C stays
  store.add_schedule(schedule([programme(NOW, 2 * HOUR, 'A2')], scope=(NOW, NOW + 2 * HOUR)))
  assert names(store) == ['A2', 'C']
  assert store.current_programme(0xd711, NOW + HOUR)['medium_name'] == 'A2'
  assert store.current_programme(0xd711, NOW + 2 * HOUR)['medium_name'] == 'C'
  assert store.current_programme(0xd711, NOW + 5 * HOUR) is None
  # compact storage: empty fields are dropped, genres as hrefs
  assert store.programmes[0xd711][0] == {'start': NOW, 'duration': 2 * HOUR, 'short_id': 1, 'medium_name': 'A2',
                                         'local_time_offset': 3600,
                                         'genres': ['urn:tva:metadata:cs:ContentCS:2002:3.6']}


def test_schedule_without_scope_replaces_its_time_range(tmp_path):
  store = EpgStore(tmp_path, Clock())
  store.add_schedule(schedule([programme(NOW, HOUR, 'A'), programme(NOW + 5 * HOUR, HOUR, 'X')]))
  store.add_schedule(schedule([programme(NOW, HOUR, 'A2')]))
  assert names(store) == ['A2', 'X']


def test_schedule_without_service_is_ignored(tmp_path):
  store = EpgStore(tmp_path, Clock())
  store.add_schedule({**schedule([programme(NOW, HOUR, 'A')]), 'service': None})
  assert store.programmes == {}


def test_logo_after_the_service_information(tmp_path):
  store = EpgStore(tmp_path, Clock())
  store.add_service_information(service_information())
  assert store.services[0xd711]['medium_name'] == 'BAYERN 1 Main'
  store.add_object('d711.png', 2, 3, PNG_32)
  assert (tmp_path / 'logos' / 'd711_128x128.png').read_bytes() == PNG_32
  assert store.logo_files(0xd711) == [tmp_path / 'logos' / 'd711_128x128.png']


def test_logo_before_the_service_information_and_size_of_the_image(tmp_path):
  store = EpgStore(tmp_path, Clock())
  store.add_object('d711.png', 2, 3, PNG_32)
  # unreferenced images are not saved
  assert not (tmp_path / 'logos').exists()
  # without width and height in the service information, the size is taken from the image
  store.add_service_information(service_information(width=0, height=0))
  assert (tmp_path / 'logos' / 'd711_32x32.png').read_bytes() == PNG_32


def test_unchanged_logo_is_not_written_again(tmp_path):
  store = EpgStore(tmp_path, Clock())
  store.add_service_information(service_information())
  store.add_object('d711.png', 2, 3, PNG_32)
  logo = tmp_path / 'logos' / 'd711_128x128.png'
  modified = logo.stat().st_mtime_ns
  logo.chmod(0o444)
  # a write attempt would fail (and log a warning) on the read-only file
  store.add_object('d711.png', 2, 3, PNG_32)
  store.add_service_information(service_information())
  assert logo.stat().st_mtime_ns == modified


def test_other_objects_are_ignored(tmp_path):
  store = EpgStore(tmp_path, Clock())
  store.add_service_information(service_information(logo='d711.gif'))
  store.add_object('d711.gif', 2, 0, b'GIF89a')
  assert not (tmp_path / 'logos').exists()


def test_save_and_load(tmp_path):
  clock = Clock()
  store = EpgStore(tmp_path, clock)
  store.add_service_information(service_information())
  store.add_schedule(schedule([programme(NOW, HOUR, 'A')]))
  store.mark_complete('8C')
  store.save(force=True)
  data = json.loads(gzip.decompress((tmp_path / 'epg.json.gz').read_bytes()))
  assert data['version'] == 1
  assert not (tmp_path / 'epg.json.gz.tmp').exists()

  loaded = EpgStore(tmp_path, clock)
  assert names(loaded) == ['A']
  assert loaded.services[0xd711]['medium_name'] == 'BAYERN 1 Main'
  assert loaded.complete_since('8C') == NOW


def test_save_at_most_once_per_interval(tmp_path):
  clock = Clock()
  store = EpgStore(tmp_path, clock)
  store.add_schedule(schedule([programme(NOW, HOUR, 'A')]))
  store.save(force=True)
  store.add_schedule(schedule([programme(NOW, HOUR, 'B')]))
  store.save()
  assert names(EpgStore(tmp_path, clock)) == ['A']
  clock.now += EpgStore.SAVE_INTERVAL
  store.save()
  assert names(EpgStore(tmp_path, clock)) == ['B']


def test_old_and_far_programmes_are_removed(tmp_path):
  clock = Clock()
  store = EpgStore(tmp_path, clock)
  store.add_schedule(schedule([programme(NOW - 2 * 24 * HOUR, HOUR, 'old'), programme(NOW, HOUR, 'now'),
                               programme(NOW + 9 * 24 * HOUR, HOUR, 'far')]))
  store.prune()
  assert names(store) == ['now']
  clock.now += 3 * 24 * HOUR
  store.prune()
  assert 0xd711 not in store.programmes


def test_invalid_epg_file(tmp_path, caplog):
  (tmp_path / 'epg.json.gz').write_bytes(b'no gzip')
  assert EpgStore(tmp_path, Clock()).programmes == {}
  assert 'Could not load the EPG' in caplog.text



def test_image_size():
  assert image_size(PNG_32) == (32, 32)
  jpeg = b'\xff\xd8\xff\xe0\x00\x10JFIF' + b'\xff\xc0\x00\x11\x08' + (240).to_bytes(2, 'big') + (320).to_bytes(2, 'big')
  assert image_size(jpeg) == (320, 240)
  assert image_size(b'GIF89a') == (0, 0)


def test_image_memory_limit(tmp_path, monkeypatch):
  monkeypatch.setattr(EpgStore, 'MAX_IMAGE_BYTES', 2 * len(PNG_32))
  store = EpgStore(tmp_path, Clock())
  for index in range(3):
    store.add_object(f'{index}.png', 2, 3, PNG_32)
  # the oldest image was dropped
  store.add_service_information(service_information(logo='0.png'))
  assert not (tmp_path / epg_store.LOGO_DIR).exists()
  store.add_service_information(service_information(logo='2.png'))
  assert store.logo_files(0xd711)
