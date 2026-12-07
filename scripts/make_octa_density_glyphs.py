"""Regenerates vision/config/octa_density_digits.png, the digit templates
src/density.py matches the OCT Angiography report's density numbers against.

Only needed if the templates have to change; the PNG itself is committed, and
reading reports doesn't need Arial installed. Requires Pillow and numpy plus
opencv-python (requirements.txt). Windows's Arial by default, or pass a path:

    python scripts/make_octa_density_glyphs.py [path/to/arial.ttf]
"""
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

FONT_SIZE = 27  # px -- swept 26-29 against the samples; 27 correlated best
SUPERSAMPLE = 4
BLUR_SIGMA = 0.7  # the printed digits' soft edges
CELL_WIDTH = 15
OUTPUT = Path(__file__).resolve().parent.parent / "vision" / "config" / "octa_density_digits.png"


def main():
    font_path = sys.argv[1] if len(sys.argv) > 1 else r"C:\Windows\Fonts\arial.ttf"
    font = ImageFont.truetype(font_path, FONT_SIZE * SUPERSAMPLE)
    canvas_size = ((CELL_WIDTH + 2) * SUPERSAMPLE, int(FONT_SIZE * SUPERSAMPLE * 1.2))
    raw = []
    for digit in "0123456789":
        canvas = Image.new("L", canvas_size, 0)
        ImageDraw.Draw(canvas).text((0, 0), digit, fill=255, font=font)
        raw.append(np.array(canvas))
    # One shared row range, so every digit keeps its place on the baseline.
    rows = np.flatnonzero(np.max([a.max(axis=1) for a in raw], axis=0))
    cells = []
    for a in raw:
        a = a[rows[0]:rows[-1] + 1]
        small = cv2.resize(
            a, (round(a.shape[1] / SUPERSAMPLE), round(a.shape[0] / SUPERSAMPLE)), interpolation=cv2.INTER_AREA
        )
        cells.append(cv2.GaussianBlur(small[:, :CELL_WIDTH].astype(np.float32), (0, 0), BLUR_SIGMA))
    strip = np.hstack(cells).round().astype(np.uint8)
    cv2.imencode(".png", strip)[1].tofile(str(OUTPUT))
    print(f"Wrote {OUTPUT}: {strip.shape[1]}x{strip.shape[0]}")


if __name__ == "__main__":
    main()
