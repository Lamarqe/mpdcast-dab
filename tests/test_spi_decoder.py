"""Tests of the SPI (EPG) decoder of the DAB+ library: binary encoding of ETSI TS 102 371."""

import datetime

import pytest

# the decoder is part of the DAB+ library (C++ extension)
welle_io = pytest.importorskip('mpdcast_dab.dabserver.welle_io')

SI = 0
PI = 1


def tlv(tag: int, *content: bytes) -> bytes:
  """Data object of the binary encoding (element or attribute), with extended length if needed."""
  value = b''.join(content)
  if len(value) < 0xFE:
    length = bytes([len(value)])
  elif len(value) <= 0xFFFF:
    length = b'\xfe' + len(value).to_bytes(2, 'big')
  else:
    length = b'\xff' + len(value).to_bytes(3, 'big')
  return bytes([tag]) + length + value


def text(tag: int, value: str) -> bytes:
  """Element with CDATA content, eg <mediumName>."""
  return tlv(tag, tlv(0x01, value.encode()))


def utc(timestamp: int) -> datetime.datetime:
  return datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc)


# Annex C.1 of TS 102 371: service information (with the mimeValue bytes as given there)
SI_EXAMPLE = bytes.fromhex(
  '039e'                                                          # <serviceInformation>
  '269c' '8003e1c185'                                             # <ensemble id="e1.c185">
  '100a0108' '4c6f6e646f6e2031'                                   # <shortName>London 1
  '110a0108' '4c6f6e646f6e2031'                                   # <mediumName>London 1
  '287d'                                                          # <service>
  '10090107' '4361706974616c'                                     # <shortName>Capital
  '110c010a' '4361706974616c20464d'                               # <mediumName>Capital FM
  '130b' '2b09' '820434373953' '830106'                           # <multimedia url="479S">
  '130b' '2b09' '820434373952' '830104'                           # <multimedia url="479R">
  '131e' '2b1c' '820434373941' '830102' '8009696d6a67652f706e67' '85020080' '84020080'
  '131e' '2b1c' '82043437394c' '830102' '8009696d6a67652f706e67' '850200f0' '84020140'
  '2908' '800640e1c185c479')                                      # <bearer id="dab:ce1.c185.c479.0">

# Annex C.2 of TS 102 371: programme information
PI_EXAMPLE = bytes.fromhex(
  '0235' '2133'                                                   # <epg> <schedule>
  '2416' '800433bfc440' '810433bfc480'                            # <scope startTime stopTime>
  '2508' '800640e1ce15c224'                                       # <serviceScope id="dab:ce1.ce15.c224.0">
  '1c19' '8103fae451'                                             # <programme shortId="16442449">
  '11040102' '504d'                                               # <mediumName>PM
  '190c' '2c0a' '800433bfc440' '81020e10')                        # <location><time time duration="PT1H">


def test_service_information_example():
  info = welle_io.decode_spi(SI_EXAMPLE, SI)
  assert info['ensemble'] == {'ecc': 0xe1, 'eid': 0xc185, 'sid': 0, 'scids': 0}
  assert info['ensemble_names']['short_name'] == 'London 1'
  service, = info['services']
  assert service['bearers'] == [{'ecc': 0xe1, 'eid': 0xc185, 'sid': 0xc479, 'scids': 0}]
  assert service['short_name'] == 'Capital'
  assert service['medium_name'] == 'Capital FM'
  assert [media['url'] for media in service['multimedia']] == ['479S', '479R', '479A', '479L']
  # type values of annex F (the annotation of the example swaps square and rectangle)
  assert [media['type'] for media in service['multimedia']] == [
    'logo_colour_rectangle', 'logo_colour_square', 'logo_unrestricted', 'logo_unrestricted']
  assert (service['multimedia'][3]['width'], service['multimedia'][3]['height']) == (320, 240)


def test_programme_information_example():
  schedule = welle_io.decode_spi(PI_EXAMPLE, PI)
  assert utc(schedule['scope_start']) == datetime.datetime(2003, 12, 18, 17, 0, tzinfo=datetime.timezone.utc)
  assert utc(schedule['scope_end']) == datetime.datetime(2003, 12, 18, 18, 0, tzinfo=datetime.timezone.utc)
  assert schedule['service'] == {'ecc': 0xe1, 'eid': 0xce15, 'sid': 0xc224, 'scids': 0}
  programme, = schedule['programmes']
  assert programme['short_id'] == 16442449
  assert programme['medium_name'] == 'PM'
  assert utc(programme['start']) == datetime.datetime(2003, 12, 18, 17, 0, tzinfo=datetime.timezone.utc)
  assert programme['duration'] == 3600
  assert programme['on_air'] and not programme['recommended']


def test_tokens_long_time_and_genre():
  # token 0x01 = 'Bayern 1', time in long form with seconds and a local time offset of +1 hour
  token_table = tlv(0x04, bytes([0x01, 8]) + b'Bayern 1')
  start = (51544 << 14 | 1 << 12 | 1 << 11 | 9 << 6 | 5).to_bytes(4, 'big') + bytes([30 << 2, 0]) + bytes([2])
  programme = tlv(0x1c,
                  tlv(0x81, (7).to_bytes(3, 'big')),
                  tlv(0x84, b'\x02'),
                  text(0x11, '\x01 am Vormittag'),
                  tlv(0x13, text(0x1a, 'Mit \x01')),
                  tlv(0x14, tlv(0x80, bytes([0x30, 6, 4])), tlv(0x81, b'\x02')),
                  tlv(0x19, tlv(0x2c, tlv(0x80, start), tlv(0x81, (175 * 60).to_bytes(2, 'big')))))
  schedule = welle_io.decode_spi(tlv(0x02, token_table, tlv(0x21, programme)), PI)
  programme, = schedule['programmes']
  assert programme['medium_name'] == 'Bayern 1 am Vormittag'
  assert programme['short_description'] == 'Mit Bayern 1'
  assert not programme['on_air']
  # MJD 51544 = 2000-01-01
  assert utc(programme['start']) == datetime.datetime(2000, 1, 1, 9, 5, 30, tzinfo=datetime.timezone.utc)
  assert programme['local_time_offset'] == 3600
  assert programme['duration'] == 175 * 60
  assert programme['genres'] == [{'href': 'urn:tva:metadata:cs:ContentCS:2002:3.6.4', 'type': 'secondary'}]


def test_extended_length_and_scope_id_parameter():
  # more than 253 bytes: extended length. Without serviceScope, the service comes from the MOT parameter ScopeID
  long_name = 'x' * 300
  start = (51544 << 14).to_bytes(4, 'big')
  programme = tlv(0x1c, text(0x12, long_name), tlv(0x19, tlv(0x2c, tlv(0x80, start), tlv(0x81, b'\x00\x3c'))))
  data = tlv(0x02, tlv(0x21, programme))
  assert data[1] == 0xfe
  scope_id = bytes.fromhex('10e0' '1147' 'e0d00147')   # 32 bit SId
  schedule = welle_io.decode_spi(data, PI, scope_id)
  assert schedule['programmes'][0]['long_name'] == long_name
  assert schedule['service'] == {'ecc': 0xe0, 'eid': 0x1147, 'sid': 0xe0d00147, 'scids': 0}


@pytest.mark.parametrize('data, sub_type', [
  (b'', SI),
  (SI_EXAMPLE[:-3], SI),          # truncated
  (PI_EXAMPLE, SI),               # epg element instead of serviceInformation
  (SI_EXAMPLE, PI),
  (SI_EXAMPLE, 2),                # group information is not decoded
])
def test_invalid_objects(data, sub_type):
  assert welle_io.decode_spi(data, sub_type) is None
