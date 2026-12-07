"""Regenerates the digit templates src/density.py matches the OCT Angiography
report's density numbers against: one strip per scan size, at the size that scan
prints its numbers (config/OCTA.py's DENSITY_PROFILES).

Only needed if the templates have to change; the PNGs themselves are committed,
and reading reports doesn't need Arial installed. Requires Pillow and numpy plus
opencv-python (requirements.txt). Windows's Arial by default, or pass a path:

    python scripts/make_octa_density_glyphs.py [path/to/arial.ttf]
"""
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

CONFIG_DIR = Path(__file__).resolve().parent.parent / "vision" / "config"
# scan size -> (font size in px, blur sigma for the printed digits' soft edges,
# cell width, file). The digits scale as 3 / scan size. 3.0x3.0's 27 px was swept
# 26-29 against the samples and correlated best; the others were swept the same
# way, with blur 0.5-0.9, against reference/newsizes/.
STRIPS = {
    "3.0x3.0": (27, 0.7, 15, "octa_density_digits.png"),
    "4.5x4.5": (18, 0.7, 10, "octa_density_digits_4.5x4.5.png"),
    "6.0x6.0": (13.5, 0.5, 8, "octa_density_digits_6.0x6.0.png"),
}
SUPERSAMPLE = 4


def render_strip(font_path: str, font_size: float, cell_width: int, blur_sigma: float) -> np.ndarray:
    """Ten cells of cell_width, digits 0 to 9, white on black."""
    font = ImageFont.truetype(font_path, round(font_size * SUPERSAMPLE))
    canvas_size = ((cell_width + 2) * SUPERSAMPLE, int(font_size * SUPERSAMPLE * 1.2))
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
        cells.append(cv2.GaussianBlur(small[:, :cell_width].astype(np.float32), (0, 0), blur_sigma))
    return np.hstack(cells).round().astype(np.uint8)


def main():
    font_path = sys.argv[1] if len(sys.argv) > 1 else r"C:\Windows\Fonts\arial.ttf"
    for size, (font_size, blur_sigma, cell_width, filename) in STRIPS.items():
        strip = render_strip(font_path, font_size, cell_width, blur_sigma)
        output = CONFIG_DIR / filename
        cv2.imencode(".png", strip)[1].tofile(str(output))
        print(f"{size}: wrote {output}: {strip.shape[1]}x{strip.shape[0]}")


if __name__ == "__main__":
    main()
