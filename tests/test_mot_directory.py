"""Tests of the MOT directory decoder of the DAB+ library (ETSI EN 301 234), including carousels which
alternate between versions with the same TransportIds for other objects (seen with "EPG Deutschland")."""

import pytest

# the decoder is part of the DAB+ library (C++ extension)
welle_io = pytest.importorskip('mpdcast_dab.dabserver.welle_io')

BODY = 4
DIRECTORY = 6


def data_group(dg_type, transport_id, data, segment=0, last=True):
  """MSC data group (without CRC) with session header and MOT segmentation header"""
  header = bytes([0x30 | dg_type, 0])                          # segment and user access flag
  session = (((0x80 if last else 0) << 8) | segment).to_bytes(2, 'big') + bytes([0x12]) + transport_id.to_bytes(2, 'big')
  return header + session + len(data).to_bytes(2, 'big') + data


def directory(objects, carousel_period=60):
  """MOT directory: objects is a list of (TransportId, ContentName, body size)"""
  entries = b''
  for transport_id, name, size in objects:
    content_name = bytes([0xCC, len(name) + 1, 0x40]) + name.encode('latin-1')
    header_size = 7 + len(content_name)
    core = ((size << 28) | (header_size << 15) | (2 << 9) | 3).to_bytes(7, 'big')    # image/png
    entries += transport_id.to_bytes(2, 'big') + core + content_name
  size = 13 + len(entries)
  return (size.to_bytes(4, 'big') + len(objects).to_bytes(2, 'big') + (carousel_period * 10).to_bytes(3, 'big')
          + bytes(4) + entries)


def directory_groups(transport_id, objects, segments=1):
  data = directory(objects)
  size = -(-len(data) // segments)
  parts = [data[i:i + size] for i in range(0, len(data), size)]
  return [data_group(DIRECTORY, transport_id, part, index, index == len(parts) - 1) for index, part in enumerate(parts)]


def body(transport_id, data):
  return data_group(BODY, transport_id, data)


def objects(events):
  return [(event[1], event[2], event[3]) for event in events if event[0] == 'object']


def states(events):
  return [event[1:] for event in events if event[0] == 'state']


VERSION_A = [(1, 'a.png', 3), (2, 'b.png', 4)]
# version B uses TransportId 1 for another object, TransportId 2 is unchanged
VERSION_B = [(1, 'c.png', 5), (2, 'b.png', 4)]


def test_carousel():
  events = welle_io._test_mot_carousel(directory_groups(100, VERSION_A) + [body(1, b'AAA'), body(2, b'BBBB')])
  assert objects(events) == [(1, 'a.png', b'AAA'), (2, 'b.png', b'BBBB')]
  assert states(events) == [(2, 0, 0), (2, 1, 0), (2, 2, 0)]


def test_bodies_before_the_directory():
  events = welle_io._test_mot_carousel([body(1, b'AAA')] + directory_groups(100, VERSION_A) + [body(2, b'BBBB')])
  assert objects(events) == [(1, 'a.png', b'AAA'), (2, 'b.png', b'BBBB')]


def test_new_version_with_the_same_transport_id_for_another_object():
  groups = (directory_groups(100, VERSION_A) + [body(1, b'AAA'), body(2, b'BBBB')]
            + directory_groups(101, VERSION_B) + [body(1, b'CCCCC'), body(2, b'BBBB')])
  events = welle_io._test_mot_carousel(groups)
  # c.png is passed on although TransportId 1 was received already (as a.png); b.png is unchanged: not again
  assert objects(events) == [(1, 'a.png', b'AAA'), (2, 'b.png', b'BBBB'), (1, 'c.png', b'CCCCC')]
  assert states(events)[-1] == (2, 2, 0)


def test_alternating_directory_segments():
  # the segments of two directories alternate: both are collected, each completed one becomes the current one
  b_segments = directory_groups(101, VERSION_B, segments=2)
  a_segments = directory_groups(100, VERSION_A, segments=2)
  groups = [a_segments[0], b_segments[0], a_segments[1], body(1, b'AAA'), b_segments[1], body(1, b'CCCCC')]
  events = welle_io._test_mot_carousel(groups)
  assert objects(events) == [(1, 'a.png', b'AAA'), (1, 'c.png', b'CCCCC')]


def test_body_of_the_next_version_before_its_directory():
  # TransportId 1 is c.png (5 bytes) in the next version: it does not match a.png (3 bytes) of the current one
  groups = directory_groups(100, VERSION_A) + [body(2, b'BBBB'), body(1, b'CCCCC')]
  events = welle_io._test_mot_carousel(groups)
  assert objects(events) == [(2, 'b.png', b'BBBB')]
  assert states(events)[-1] == (2, 1, 1)
  # with the directory of the next version, the object is received with the next cycle
  events = welle_io._test_mot_carousel(groups + directory_groups(101, VERSION_B) + [body(1, b'CCCCC')])
  assert objects(events)[-1] == (1, 'c.png', b'CCCCC')
  assert states(events)[-1] == (2, 2, 0)


def test_partial_body_of_another_object_is_dropped():
  # first segment of a.png (TransportId 1) in version A, then version B: TransportId 1 is c.png
  groups = (directory_groups(100, VERSION_A) + [data_group(BODY, 1, b'A', 0, False)]
            + directory_groups(101, VERSION_B)
            + [data_group(BODY, 1, b'CCC', 0, False), data_group(BODY, 1, b'CC', 1, True)])
  events = welle_io._test_mot_carousel(groups)
  assert objects(events) == [(1, 'c.png', b'CCCCC')]
