#!/usr/bin/env python3
# coding=utf-8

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

"""Main class which starts cast sender and DAB server"""

from __future__ import annotations
import sys
import signal
import asyncio
import argparse
import datetime
import logging
import types
from typing import Any
import ifaddr
from aiohttp import web

from mpdcast_dab.dabserver.output_grabber import RedirectedStreams
from mpdcast_dab.mpdcast.mpd_caster import MpdCaster
try:
  from mpdcast_dab.dabserver.dab_server import DabServer
  WELLIO_IMPORT_ERROR = None
except (ModuleNotFoundError, ImportError, AttributeError) as error:
  WELLIO_IMPORT_ERROR = error

logger = logging.getLogger(__name__)

def get_first_ipv4_address() -> str | None:
  for iface in ifaddr.get_adapters():
    # Skip the loopback interface. Besides 127.0.0.1, it can carry further
    # addresses which are not reachable from the network (eg 10.255.255.254 on WSL)
    if iface.name == 'lo':
      continue
    for addr in iface.ips:
      # Filter out link-local addresses.
      if addr.is_IPv4:
        ip_string = str(addr.ip)
        if not (ip_string.startswith('169.254.') or ip_string == '127.0.0.1'):
          return ip_string
  return None

def update_logger_config(verbose: bool) -> None:
  internal_log_level = logging.INFO    if verbose else logging.WARNING
  external_log_level = logging.WARNING if verbose else logging.ERROR
  # when running in a terminal, add timestamps (the systemd journal adds them itself)
  log_format = '%(name)s - %(levelname)s: %(message)s'
  if sys.stdout.isatty():
    log_format = '%(asctime)s ' + log_format
  logging.basicConfig(format=log_format,
                      encoding='utf-8', level=internal_log_level,
                      stream=sys.stdout, force=True)
  logging.getLogger('aiohttp').setLevel(external_log_level)
  logging.getLogger('pychromecast').setLevel(external_log_level)
  logging.getLogger('zeroconf').setLevel(external_log_level)
  logging.getLogger('mpd').setLevel(external_log_level)
  logging.getLogger('Welle.io').setLevel(external_log_level)
  logging.getLogger(__name__).setLevel(logging.INFO)

def get_args() -> dict[str, Any]:
  parser = argparse.ArgumentParser(description='MPD Cast Device Agent',
                                   formatter_class=argparse.ArgumentDefaultsHelpFormatter)
  parser.add_argument('-p', '--port', help= 'Communication port to use.', type=int, default=8864)
  parser.add_argument('-c', '--conf', help= 'MPD config file to use.', default='/etc/mpd.conf')
  parser.add_argument('--mpd-host', help= 'Host / IP of the MPD server.', default='localhost')
  parser.add_argument('--disable-dabserver', help= 'Disable DAB server functionality', action='store_true')
  parser.add_argument('--disable-mpdcast', help= 'Disable MPD Cast functionality', action='store_true')
  parser.add_argument('--epg-time', help= 'Daily time of the DAB EPG reception (HH:MM, local time).',
                      type=datetime.time.fromisoformat, default='03:00')
  parser.add_argument('--disable-epg', help= 'Disable the reception of the DAB EPG', action='store_true')
  parser.add_argument('-v', '--verbose', help= 'Enable verbose output', action='store_true')
  return vars(parser.parse_args())

def prepare_cast(options: dict[str, Any], web_app: web.Application, prefix: str) -> MpdCaster | None:
  if options['disable_mpdcast']:
    logger.warning('Disabling MPD cast functionality')
    return None

  my_ip = get_first_ipv4_address()
  if not my_ip:
    logger.error('Could not retrieve local IP address')
    return None

  mpd_caster = MpdCaster(options['conf'], my_ip, options['port'], options['mpd_host'])
  if not mpd_caster.initialize():
    return None
  web_app.add_routes(mpd_caster.get_routes(prefix))
  return mpd_caster

def prepare_dab(options: dict[str, Any], web_app: web.Application, prefix: str) -> DabServer | None:
  if options['disable_dabserver']:
    logger.warning('Disabling DAB server functionality')
    return None
  if WELLIO_IMPORT_ERROR:
    logger.warning('Failed to load DAB+ library')
    logger.warning(str(WELLIO_IMPORT_ERROR))
    return None
  dab_server = DabServer(epg_time=None if options['disable_epg'] else options['epg_time'])
  if not dab_server.initialize():
    return None
  web_app.add_routes(dab_server.get_routes(prefix))
  return dab_server

async def setup_webserver(runner: web.AppRunner, port: int) -> bool:
  try:
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', port, shutdown_timeout=0.1)
    await site.start()
    return True
  except OSError as ex:
    logger.error(str(ex))
    return False

def main(run_from_local: bool = False) -> None:
  options = get_args()

  redirectors = RedirectedStreams('Welle.io')
  if not options['disable_dabserver']:
    redirectors.redirect_out_streams()
  update_logger_config(options['verbose'])

  loop = asyncio.new_event_loop()
  asyncio.set_event_loop(loop)
  web_app = web.Application()
  prefix = 'src' if run_from_local else '/usr/share/mpdcast-dab'
  mpd_caster = prepare_cast(options, web_app, prefix)
  dab_server = prepare_dab (options, web_app, prefix)

  if not mpd_caster and not dab_server:
    logger.error('Fatal. Both MpdCast and DAB processing failed to initialize. Exiting.')
    redirectors.restore_out_streams()
    sys.exit(1)

  runner = web.AppRunner(web_app)
  if not loop.run_until_complete(setup_webserver(runner, options['port'])):
    logger.error('Fatal. Could not set up web server. Exiting')
    redirectors.restore_out_streams()
    sys.exit(1)

  if mpd_caster:
    loop.run_until_complete(mpd_caster.start())
  if dab_server:
    loop.run_until_complete(dab_server.start())

  logger.info('Succesfully initialized MpdCast DAB')
  # prepare the main loop
  async def mainloop() -> None:
    while True:
      await asyncio.sleep(3600)
  mainloop_task = loop.create_task(mainloop())

  # set up cleanup handler...
  def sigterm_handler(signal_number: int, stack_frame: types.FrameType | None) -> None:
    mainloop_task.cancel()
  # ... which handles SIGTERM
  signal.signal(signal.SIGTERM, sigterm_handler)

  try:
    loop.run_until_complete(mainloop_task)
  except (KeyboardInterrupt, asyncio.CancelledError):
    loop.run_until_complete(cleanup(mpd_caster, dab_server, runner))
    redirectors.restore_out_streams()

async def cleanup(mpd_caster: MpdCaster | None, dab_server: DabServer | None, runner: web.AppRunner) -> None:
  logger.info('Stopping MpdCast DAB as requested')
  if mpd_caster:
    await mpd_caster.stop()
  if dab_server:
    await dab_server.stop()
  await runner.cleanup()

if __name__ == '__main__':
  main(True)
