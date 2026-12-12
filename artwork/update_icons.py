"""
Updates all files derived from the app icon (artwork/app_icon.svg) and the splash image (artwork/splash.svg):
  artwork/cast_sdk_console_logo.jpg  512 px, for the Google Cast SDK Developer Console (full square tile)
  src/cast_receiver/res/logo.png     128 px, logo of the cast receiver (see css/receiver.css, full square tile)
  src/webui/favicon.ico              16-64 px, favicon of the DAB web UI
  src/cast_receiver/res/splash.png   1280x720 px, splash image of the cast receiver (see css/receiver.css)

The title of the splash image uses the font Ubuntu Sans (fallback DejaVu Sans), it has to be installed.

Requires resvg-py and Pillow:  pip install resvg-py pillow
usage: python3 update_icons.py
"""
import io
import pathlib

import resvg_py
from PIL import Image

ARTWORK_DIR = pathlib.Path(__file__).resolve().parent
PROJECT_DIR = ARTWORK_DIR.parent
SVG_FILE    = ARTWORK_DIR / 'app_icon.svg'
# rounded corners of the background tile in the SVG
TILE_CORNERS = 'rx="110"'

CONSOLE_FILE = ARTWORK_DIR / 'cast_sdk_console_logo.jpg'
CONSOLE_SIZE = 512
LOGO_FILE    = PROJECT_DIR / 'src/cast_receiver/res/logo.png'
LOGO_SIZE    = 128
ICO_FILE  = PROJECT_DIR / 'src/webui/favicon.ico'
ICO_SIZES = (16, 32, 48, 64)
SPLASH_SVG_FILE = ARTWORK_DIR / 'splash.svg'
SPLASH_FILE     = PROJECT_DIR / 'src/cast_receiver/res/splash.png'


def render(size: int, square: bool = False) -> Image.Image:
  """Renders the icon. With square, the background tile fills the full square (no rounded corners)."""
  svg = SVG_FILE.read_text(encoding='utf-8')
  if square:
    if TILE_CORNERS not in svg:
      raise ValueError(f'{TILE_CORNERS} of the background tile not found in {SVG_FILE.name}')
    svg = svg.replace(TILE_CORNERS, 'rx="0"', 1)
  png = resvg_py.svg_to_bytes(svg_string=svg, width=size, height=size)
  return Image.open(io.BytesIO(bytes(png))).convert('RGBA')


def main() -> None:
  # Full square without transparency (the console fails on PNG uploads, JPEG has no transparency).
  # The platforms apply their own icon shape anyway.
  render(CONSOLE_SIZE, square=True).convert('RGB').save(CONSOLE_FILE, quality=95)
  print(f'{CONSOLE_FILE.relative_to(PROJECT_DIR)}: {CONSOLE_SIZE} px')

  # Full square without transparency: the receiver page also uses it as favicon, which the touch UI of
  # the cast device shows next to the title of the browse content. Transparent areas appear white there.
  render(LOGO_SIZE, square=True).save(LOGO_FILE, optimize=True)
  print(f'{LOGO_FILE.relative_to(PROJECT_DIR)}: {LOGO_SIZE} px')

  # the icon file takes the largest image and scales it to the other sizes,
  # so render the largest size directly
  render(max(ICO_SIZES)).save(ICO_FILE, sizes=[(size, size) for size in ICO_SIZES])
  print(f'{ICO_FILE.relative_to(PROJECT_DIR)}: {", ".join(str(size) for size in ICO_SIZES)} px')

  # in the size of the SVG
  splash = Image.open(io.BytesIO(bytes(resvg_py.svg_to_bytes(svg_path=str(SPLASH_SVG_FILE)))))
  splash.convert('RGB').save(SPLASH_FILE, optimize=True)
  print(f'{SPLASH_FILE.relative_to(PROJECT_DIR)}: {splash.width}x{splash.height} px')


if __name__ == '__main__':
  main()
