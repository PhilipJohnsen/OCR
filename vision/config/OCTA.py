"""
ROI pixel coordinates for the Topcon "OCT Angiography Report" layout. Calibrated
against the anonymized samples in reference/octa/ (1286x909, 3.0x3.0 scans) and
reference/newsizes/ (4.5x4.5 and 6.0x6.0). The page is the same for every scan
size; only the Density Map's numbers change, see DENSITY_PROFILES.

Unlike the glaucoma reports, one patient normally has several of these: the
operator picks which retinal layers to analyze before generating the report,
and the same page then prints different layer boundaries and density values.
Every report is one CSV row, told apart by its LAYER_RANGE_BOXES columns.

All boxes are (x1, y1, x2, y2) in absolute image pixels, same convention as
config/GlaucomaReport.py. Images are shifted onto this page via PAGE_LANDMARKS.
"""
from dataclasses import dataclass
from pathlib import Path

EXPECTED_IMAGE_SIZE = (1286, 909)  # (width, height)

# See config/GlaucomaReport.py's PAGE_LANDMARKS and src/align.py.
PAGE_LANDMARKS = {
    "top_rule_y": 64,
    "left_x": 40,
    "rule_length": 1206,
    "rule_spacing": 814,
}

# Simple text fields: cropped and OCR'd as a single line, value read out with regex.
TEXT_FIELDS = {
    "patient_id": (30, 72, 330, 98),
    "name": (30, 100, 420, 124),
    "gender": (445, 92, 800, 107),
    "fixation": (812, 92, 1200, 107),
    "scan_info": (812, 110, 1200, 125),
}
# White margin added around these crops before OCR, plus a smaller upscale for the
# large bold ID and Name: at the default 4x the ID reads at 63-82 where 3x gives 91.
TEXT_OCR_BORDER = 12
LARGE_TEXT_UPSCALE = 3

# This layout prints dates YYYY/MM/DD (GlaucomaReport prints DD/MM/YYYY), read by
# src/fields.extract_year_first_date. Each box is the whole line the date sits on.
CAPTURE_DATE_LINE = (130, 161, 300, 180)
DOB_LINE = (445, 110, 800, 125)

EYE_BOX = (45, 132, 119, 158)
IMAGE_QUALITY_BOX = (218, 134, 259, 158)

# The line under each angiography panel, e.g. "ILM + 2.6 um ~ IPL/INL + 15.6 um":
# the layer range that was selected before the report was generated.
LAYER_RANGE_BOXES = {
    "Superficial layer": (30, 505, 325, 523),
    "Deep layer": (340, 505, 636, 523),
    "Outer retina layer": (650, 505, 946, 523),
    "Choriocapillaris layer": (960, 505, 1256, 523),
}

# Boundary names a layer range may use. The first four are printed on the
# samples; the rest are Topcon's other segmentation lines, unconfirmed against a
# real report. A name outside this list is kept but flagged for review, so a
# misread like "IPUINL" can't pass as a layer, and a genuine new name just needs
# adding here.
LAYER_BOUNDARIES = frozenset({
    "ILM", "GCL/IPL", "IPL/INL", "BM",
    "NFL/GCL", "INL/OPL", "OPL/ONL", "IS/OS", "RPE", "RPE/BM",
})

# Density Map panel: five percentages in white over a color map, see src/density.py.
# The panel itself sits in the same place for every scan size.
DENSITY_MAP_BOX = (648, 552, 948, 852)
# The B-scan crosshair, drawn over the digits at the middle of the panel.
DENSITY_CROSSHAIR = (798, 702)  # (x, y)

# The scan size, from the Scantype line, e.g. "3D(4.5x4.5mm - 320x320)" -> 4.5x4.5.
# Only the mm part counts: the same size can be scanned at different pixel
# counts (the 6.0x6.0 sample is 512x512). src/fields.extract_scan_size reads it.
SCAN_SIZE_PATTERN = r"(\d+)\s*[.,]\s*(\d)\s*[xX×]\s*(\d+)\s*[.,]\s*(\d)\s*mm"
# The size picks the density template, so a doubtful read goes to a reviewer
# instead (the GUI asks once every other report is done). Measured on the word
# holding the mm part only; correct reads scored 88-91 on the samples.
SCAN_SIZE_MIN_CONFIDENCE = 85


@dataclass(frozen=True)
class DensityProfile:
    """How the Density Map prints its numbers at one scan size. A larger scan
    zooms the map out, so the grid shrinks and its numbers are set smaller."""
    # The grid follows the fovea, so the numbers have no fixed position. They do
    # sit at a fixed distance from each other: position -> offset from the
    # center number.
    number_offsets: dict
    # Arial digits rendered at the size this panel prints them, by
    # scripts/make_octa_density_glyphs.py -- 10 cells of glyph_size, 0 to 9.
    glyphs_file: Path
    glyph_size: tuple[int, int]  # (width, height)
    # Arial's digit and "." advance widths at that size.
    digit_advance: float
    point_advance: float
    # A number's extent around its center: for scoring the grid, for the crop
    # given to Tesseract, and for the crop saved for human review. (half width,
    # half height)
    grid_number_half: tuple[int, int]
    number_half: tuple[int, int]
    review_half: tuple[int, int]
    # A digit pair differing on fewer visible pixels than this gives no evidence
    # either way (see src/density._evidence). About a quarter of the pixels the
    # closest pair (5/6) differ on, so fewer for smaller glyphs.
    min_differing_pixels: int


def _offsets(distance: int) -> dict:
    return {
        "top": (0, -distance),
        "left": (-distance, 0),
        "center": (0, 0),
        "right": (distance, 0),
        "bottom": (0, distance),
    }


# Keyed by the mm part of the Scantype, as src/fields.extract_scan_size gives it.
# The digits scale as 3 / scan size; the grid spacing was measured on the samples
# in reference/octa/ (3.0x3.0) and reference/newsizes/.
DENSITY_PROFILES = {
    "3.0x3.0": DensityProfile(
        number_offsets=_offsets(88),
        glyphs_file=Path(__file__).with_name("octa_density_digits.png"),
        glyph_size=(15, 20),
        digit_advance=15.0,
        point_advance=7.5,
        grid_number_half=(34, 12),
        number_half=(40, 14),
        review_half=(42, 16),
        min_differing_pixels=8,
    ),
    "4.5x4.5": DensityProfile(
        number_offsets=_offsets(66),
        glyphs_file=Path(__file__).with_name("octa_density_digits_4.5x4.5.png"),
        glyph_size=(10, 13),
        digit_advance=10.0,
        point_advance=5.0,
        grid_number_half=(23, 8),
        number_half=(27, 10),
        review_half=(30, 12),
        min_differing_pixels=3,
    ),
    "6.0x6.0": DensityProfile(
        number_offsets=_offsets(50),
        glyphs_file=Path(__file__).with_name("octa_density_digits_6.0x6.0.png"),
        glyph_size=(8, 10),
        digit_advance=7.5,
        point_advance=3.75,
        grid_number_half=(17, 6),
        number_half=(21, 8),
        review_half=(24, 10),
        min_differing_pixels=2,
    ),
}
