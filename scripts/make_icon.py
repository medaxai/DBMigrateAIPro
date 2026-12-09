"""
Render the approved brand mark — white chevron » on the blue→green tile
(the light theme's palette, ui/theme_light.py) — to assets/dbmigratepro.ico.

    python scripts/make_icon.py

Re-run only if the brand colours change; the .ico is committed.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "dbmigratepro.ico"
TOP, BOTTOM = (0x25, 0x63, 0xEB), (0x16, 0xA3, 0x4A)   # light theme blue → green
SIZE = 256


def _font(px: int) -> ImageFont.FreeTypeFont:
    for name in ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default()


def render() -> Image.Image:
    # Diagonal gradient, top-left light to bottom-right dark, like the tile.
    grad = Image.new("RGB", (SIZE, SIZE))
    px = grad.load()
    for y in range(SIZE):
        for x in range(SIZE):
            t = (x + y) / (2 * (SIZE - 1))
            px[x, y] = tuple(round(a + (b - a) * t) for a, b in zip(TOP, BOTTOM))

    mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, SIZE - 1, SIZE - 1), radius=56, fill=255)
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)

    draw = ImageDraw.Draw(img)
    font = _font(320)
    l, t, r, b = draw.textbbox((0, 0), "»", font=font)
    draw.text(((SIZE - (r - l)) / 2 - l, (SIZE - (b - t)) / 2 - t), "»",
              font=font, fill=(255, 255, 255, 255))
    return img


if __name__ == "__main__":
    OUT.parent.mkdir(exist_ok=True)
    render().save(OUT, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64),
                              (128, 128), (256, 256)])
    print(f"wrote {OUT}")
