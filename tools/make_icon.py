"""Generate the app, installer and extension icons from one drawing."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
EXTENSION_ICONS = ROOT / "extension" / "icons"

TOP = (239, 68, 68)
BOTTOM = (153, 27, 27)


def _gradient(size: int) -> Image.Image:
    column = Image.new("RGB", (1, size))
    for y in range(size):
        t = y / max(1, size - 1)
        column.putpixel(
            (0, y),
            tuple(round(TOP[i] + (BOTTOM[i] - TOP[i]) * t) for i in range(3)),
        )
    return column.resize((size, size), Image.Resampling.BILINEAR)


def _draw(size: int) -> Image.Image:
    scale = 4
    s = size * scale
    image = _gradient(s).convert("RGBA")
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, s - 1, s - 1), radius=int(s * 0.22), fill=255
    )
    image.putalpha(mask)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (s * 0.045, s * 0.045, s * 0.955, s * 0.955),
        radius=int(s * 0.19),
        outline=(255, 255, 255, 36),
        width=max(1, s // 64),
    )
    draw.polygon(
        [
            (s * 0.36, s * 0.27),
            (s * 0.36, s * 0.73),
            (s * 0.72, s * 0.5),
        ],
        fill=(255, 255, 255, 255),
    )
    return image.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    EXTENSION_ICONS.mkdir(parents=True, exist_ok=True)
    sizes = (16, 24, 32, 48, 64, 128, 256)
    images = {size: _draw(size) for size in sizes}
    images[256].save(
        ASSETS / "app.ico",
        format="ICO",
        sizes=[(size, size) for size in sizes],
    )
    for size in (16, 32, 48, 128, 256):
        images[size].save(ASSETS / f"icon-{size}.png")
    for size in (16, 32, 48, 128):
        images[size].save(EXTENSION_ICONS / f"icon{size}.png")
    print(f"Wrote icons to {ASSETS} and {EXTENSION_ICONS}")


if __name__ == "__main__":
    main()
