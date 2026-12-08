"""Draw ALIAS's icon (alias/web/alias.ico + alias.png). Run once: .venv\\Scripts\\python.exe scripts\\make_icon.py

A dark rounded square with an accent "A" and a small node mark: the same colours as the UI.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parent.parent / "alias" / "web"
BG, PANEL, ACCENT, NODE = (13, 17, 23, 255), (22, 27, 34, 255), (63, 182, 255, 255), (126, 231, 135, 255)


def font(size: int) -> ImageFont.FreeTypeFont:
    for name in ("segoeuib.ttf", "seguisb.ttf", "arialbd.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def draw(size: int = 1024) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size * 0.04
    d.rounded_rectangle((pad, pad, size - pad, size - pad), radius=size * 0.22, fill=BG,
                        outline=PANEL, width=max(1, int(size * 0.025)))
    f = font(int(size * 0.70))
    box = d.textbbox((0, 0), "A", font=f)
    w, h = box[2] - box[0], box[3] - box[1]
    d.text(((size - w) / 2 - box[0], (size - h) / 2 - box[1] + size * 0.02), "A", font=f, fill=ACCENT)
    r = size * 0.075                              # the "node": ALIAS links things together
    cx, cy = size * 0.78, size * 0.24
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=NODE)
    return img


def main() -> None:
    big = draw()
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    big.resize((256, 256), Image.LANCZOS).save(OUT / "alias.ico", sizes=[(s, s) for s in sizes])
    big.resize((256, 256), Image.LANCZOS).save(OUT / "alias.png")
    print(f"wrote {OUT / 'alias.ico'} and alias.png")


if __name__ == "__main__":
    main()
