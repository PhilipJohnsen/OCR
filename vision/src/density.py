"""
Read the OCT Angiography report's Density Map: five white percentages printed
over a busy color map (config/OCTA.py).

Tesseract alone can't be trusted here. Blood vessels and the crosshair run
through the digits, and it misreads them at high confidence ("53.60" as "53.66"
at 92, "50.63" as "50.83" at 92) -- values the confidence threshold would never
send to a human. Two things make this panel readable anyway:

- The digits are the panel's only neutral white: vessels are yellow/pink and the
  crosshair is magenta/cyan, all of which have one low channel. So the darkest
  channel of each pixel ("whiteness") keeps the digits and mutes the rest.
- The font is fixed, so each digit can be matched against a template of its
  whole shape, ignoring the pixels the crosshair covers.

A value counts as read only if it also passes two checks. Tesseract has to see
the same digits, and each digit has to clearly beat every other digit on the
pixels where the two differ. Neither is enough alone: 5/6, 3/8 and 0/9 differ by
one stroke, and when a vessel or the crosshair confuses that stroke Tesseract can
make the same mistake as the templates.
"""
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from config import settings
from . import ocr

# Whiteness of a digit pixel, for finding the grid.
_WHITE_LEVEL = 190
# How far the grid's center may sit from the middle of the panel. A number's
# extent around its center depends on the scan size: see config/OCTA.py's
# DensityProfile.
_CENTER_SEARCH = 50
# How far a digit may sit from its nominal position.
_DIGIT_SEARCH = 2
# A template needs this share of its pixels clear of the crosshair to be scored.
_MIN_VISIBLE = 0.4
# Below this correlation a digit is damaged or hidden. Correctly read digits
# scored 0.71-0.98 on the samples; digits under a pen mark 0.42-0.51.
_MIN_MATCH = 0.6
# How clearly a digit must beat its closest rival, from -1 (the pixels where they
# differ look like the rival) to 1 (they look like this digit), see _evidence().
_MIN_EVIDENCE = 0.2
# Glyph levels counted as ink / as background, and the gap between two glyphs at
# which a pixel tells them apart.
_GLYPH_INK = 128
_GLYPH_PAPER = 40
_GLYPH_DIFFERENCE = 60
# Too little contrast means no evidence. So do too few differing pixels in view,
# a number set by the glyph size (DensityProfile.min_differing_pixels).
_MIN_CONTRAST = 20
# Integer digit counts to try. Two-digit values are the norm, and a wrong count
# correlates far below this -- only then are the others worth trying.
_INTEGER_DIGITS = (2, 1, 3)
_LAYOUT_ACCEPT = 0.6
# Ink cutoffs for the Tesseract read. Each suits a different background, so any
# of them agreeing is enough.
_SECOND_READ_CUTOFFS = (65, 85, 50)


@lru_cache(maxsize=None)
def _load_glyphs(path: Path, cell_width: int) -> dict[str, np.ndarray]:
    # np.fromfile, not cv2.imread: imread can't open a path with non-ASCII
    # characters on Windows, and the app may be unpacked under such a folder.
    strip = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    return {str(d): strip[:, d * cell_width:(d + 1) * cell_width].astype(np.float32) for d in range(10)}


def _correlation(a: np.ndarray, b: np.ndarray) -> float:
    a = a - a.mean()
    b = b - b.mean()
    denominator = np.sqrt((a * a).sum() * (b * b).sum())
    return float((a * b).sum() / denominator) if denominator > 1 else -1.0


def _find_grid_center(whiteness: np.ndarray, profile) -> tuple[int, int]:
    """The center (panel coordinates) that puts the most white under all five
    number positions -- the grid can't be found from any one number, as a stray
    bright vessel can outscore a number the crosshair cuts in half."""
    height, width = whiteness.shape
    summed = cv2.integral((whiteness > _WHITE_LEVEL).astype(np.uint8))
    half_w, half_h = profile.grid_number_half

    def white_in(x1, y1, x2, y2):
        x1, y1, x2, y2 = max(x1, 0), max(y1, 0), min(x2, width), min(y2, height)
        if x2 <= x1 or y2 <= y1:
            return 0
        return int(summed[y2, x2] - summed[y1, x2] - summed[y2, x1] + summed[y1, x1])

    candidates = (
        (x, y)
        for y in range(height // 2 - _CENTER_SEARCH, height // 2 + _CENTER_SEARCH + 1)
        for x in range(width // 2 - _CENTER_SEARCH, width // 2 + _CENTER_SEARCH + 1)
    )
    return max(
        candidates,
        key=lambda c: sum(
            white_in(c[0] + dx - half_w, c[1] + dy - half_h, c[0] + dx + half_w, c[1] + dy + half_h)
            for dx, dy in profile.number_offsets.values()
        ),
    )


def _match_digit(whiteness, visible, glyphs, x, y) -> tuple[str, float, tuple[int, int] | None]:
    """The template best matching the cell at (x, y), give or take _DIGIT_SEARCH,
    its correlation and where it matched -- or ("", -1.0, None) if the cell falls
    off the panel."""
    best_digit, best_score, best_position = "", -1.0, None
    height, width = next(iter(glyphs.values())).shape
    for digit, glyph in glyphs.items():
        for cy in range(y - _DIGIT_SEARCH, y + _DIGIT_SEARCH + 1):
            for cx in range(x - _DIGIT_SEARCH, x + _DIGIT_SEARCH + 1):
                if cx < 0 or cy < 0 or cx + width > whiteness.shape[1] or cy + height > whiteness.shape[0]:
                    continue
                mask = visible[cy:cy + height, cx:cx + width]
                if mask.mean() < _MIN_VISIBLE:
                    continue
                score = _correlation(whiteness[cy:cy + height, cx:cx + width][mask], glyph[mask])
                if score > best_score:
                    best_digit, best_score, best_position = digit, score, (cx, cy)
    return best_digit, best_score, best_position


def _evidence(whiteness, visible, glyphs, digit: str, position: tuple[int, int], min_differing: int) -> float:
    """How clearly the pixels at `position` favor `digit` over its closest rival.

    Against each other digit, this looks only at the visible pixels where the two
    glyphs differ, scaled so the digit's own ink is 1 and its background 0, and
    scores +1 if those pixels all look like `digit` and -1 if they all look like
    the rival. Correlation alone can't show this, as two digits that differ by one
    stroke correlate almost equally however that stroke actually looks.
    """
    x, y = position
    glyph = glyphs[digit]
    height, width = glyph.shape
    window = whiteness[y:y + height, x:x + width]
    seen = visible[y:y + height, x:x + width]
    ink, paper = seen & (glyph > _GLYPH_INK), seen & (glyph < _GLYPH_PAPER)
    if not ink.any() or not paper.any():
        return 0.0
    ink_level, paper_level = np.median(window[ink]), np.median(window[paper])
    if ink_level - paper_level < _MIN_CONTRAST:
        return 0.0
    level = np.clip((window - paper_level) / (ink_level - paper_level), 0, 1)
    evidence = 1.0
    for other, other_glyph in glyphs.items():
        if other == digit:
            continue
        difference = glyph - other_glyph
        differing = seen & (np.abs(difference) > _GLYPH_DIFFERENCE)
        if differing.sum() < min_differing:
            return 0.0
        votes = (level[differing] - 0.5) * 2 * np.sign(difference[differing])
        evidence = min(evidence, float(votes.mean()))
    return evidence


def _read_with_templates(whiteness, visible, glyphs, profile, center) -> tuple[str, str, float, float]:
    """Returns (value, its digits alone, lowest digit correlation, lowest digit
    evidence). The value is blank when a digit couldn't be scored at all (a number
    cut off by the panel edge) -- a guess there would just be noise for a reviewer
    to second-guess."""
    x, y = center
    advance, point = profile.digit_advance, profile.point_advance
    height = profile.glyph_size[1]
    attempts = []
    for integers in _INTEGER_DIGITS:
        left = x - (integers * advance + point + 2 * advance) / 2
        columns = [left + i * advance for i in range(integers)]
        columns += [left + integers * advance + point + i * advance for i in range(2)]
        matches = [_match_digit(whiteness, visible, glyphs, round(c), round(y - height / 2)) for c in columns]
        score = sum(s for _, s, _ in matches) / len(matches)
        attempts.append((score, integers, matches))
        if score >= _LAYOUT_ACCEPT:
            break
    _, integers, matches = max(attempts, key=lambda a: a[0])
    digits = "".join(d for d, _, _ in matches)
    if not all(d for d, _, _ in matches):
        return "", "", -1.0, -1.0
    evidence = min(
        _evidence(whiteness, visible, glyphs, d, position, profile.min_differing_pixels) for d, _, position in matches
    )
    return f"{digits[:integers]}.{digits[integers:]}", digits, min(s for _, s, _ in matches), evidence


def _tesseract_agrees(whiteness, crosshair_mask, profile, center, digits: str) -> bool:
    """Whether Tesseract reads the same digits at any ink cutoff, with the
    crosshair painted out. The "." is left out of the comparison, as Tesseract
    often drops it or adds a stray one on a value that otherwise reads clean."""
    x, y = center
    half_w, half_h = profile.number_half
    filled = cv2.inpaint(whiteness, crosshair_mask, 2, cv2.INPAINT_TELEA)
    roi = 255 - filled[max(y - half_h, 0):y + half_h, max(x - half_w, 0):x + half_w]
    roi_bgr = cv2.merge([roi, roi, roi])
    for cutoff in _SECOND_READ_CUTOFFS:
        value, _ = ocr.read_number(roi_bgr, dark_threshold=cutoff, decimal=True)
        if value.replace(".", "") == digits:
            return True
    return False


def _confidence(match: float, evidence: float, agrees: bool) -> float:
    """Puts a read on the pipeline's 0-100 scale, where
    only a read passing every check reaches settings.FIELD_CONFIDENCE_THRESHOLD,
    however strong the match alone. Above that, a stronger match scores higher;
    settings.OCTA_DENSITY_CONFIDENCE_THRESHOLD is the review bar."""
    bar = settings.FIELD_CONFIDENCE_THRESHOLD
    if agrees and match >= _MIN_MATCH and evidence >= _MIN_EVIDENCE:
        return bar + (100 - bar) * (match - _MIN_MATCH) / (1 - _MIN_MATCH)
    return min(bar - 1.0, max(match, 0.0) * 100)


def read_density_map(image: np.ndarray, config, profile) -> dict[str, tuple[str, float, tuple[int, int, int, int]]]:
    """Returns {position: (value, confidence, box to review, in page coordinates)}
    for each of profile.number_offsets. `profile` is the scan size's
    config.DENSITY_PROFILES entry."""
    px1, py1, px2, py2 = config.DENSITY_MAP_BOX
    whiteness = ocr.crop(image, config.DENSITY_MAP_BOX).min(axis=2)
    glyphs = _load_glyphs(profile.glyphs_file, profile.glyph_size[0])

    # The lines are about 2px wide, plus a little JPEG smear around them.
    crosshair_x, crosshair_y = config.DENSITY_CROSSHAIR
    crosshair_mask = np.zeros(whiteness.shape, np.uint8)
    crosshair_mask[:, crosshair_x - px1 - 2:crosshair_x - px1 + 3] = 1
    crosshair_mask[crosshair_y - py1 - 1:crosshair_y - py1 + 3, :] = 1
    visible = crosshair_mask == 0

    center_x, center_y = _find_grid_center(whiteness, profile)
    half_w, half_h = profile.review_half
    whiteness_f = whiteness.astype(np.float32)
    out = {}
    for position, (dx, dy) in profile.number_offsets.items():
        x, y = center_x + dx, center_y + dy
        value, digits, match, evidence = _read_with_templates(whiteness_f, visible, glyphs, profile, (x, y))
        agrees = bool(digits) and _tesseract_agrees(whiteness, crosshair_mask, profile, (x, y), digits)
        box = (
            max(x - half_w, 0) + px1,
            max(y - half_h, 0) + py1,
            min(x + half_w + px1, px2),
            min(y + half_h + py1, py2),
        )
        out[position] = (value, _confidence(match, evidence, agrees), box)
    return out
