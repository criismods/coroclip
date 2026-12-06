"""Genera build/icon.png y build/icon.ico para el empaquetado (requiere Pillow)."""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 256
HERE = Path(__file__).resolve().parent


def main():
    gradient = Image.new("RGB", (SIZE, SIZE))
    px = gradient.load()
    for y in range(SIZE):
        for x in range(SIZE):
            t = (x + y) / (2 * SIZE)
            px[x, y] = (
                int(0x7C + (0x19 - 0x7C) * t),
                int(0x5C + (0xD3 - 0x5C) * t),
                int(0xFF + (0xFF - 0xFF) * t),
            )

    icon = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(mask).rounded_rectangle([14, 14, 242, 242], radius=50, fill=255)
    icon.paste(gradient, (0, 0), mask)
    ImageDraw.Draw(icon).polygon([(99, 74), (178, 128), (99, 182)], fill=(8, 10, 16, 255))

    icon.save(HERE / "icon.png")
    icon.save(HERE / "icon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("iconos generados en", HERE)


if __name__ == "__main__":
    main()
