"""
ROI pixel coordinates for the Topcon "OCT Angiography Report" layout. Calibrated
against the anonymized samples in reference/octa/ (1286x909).

Unlike the glaucoma reports, one patient normally has several of these: the
operator picks which retinal layers to analyze before generating the report,
and the same page then prints different layer boundaries and density values.
Every report is one CSV row, told apart by its LAYER_RANGE_BOXES columns.

All boxes are (x1, y1, x2, y2) in absolute image pixels, same convention as
config/GlaucomaReport.py. Images are shifted onto this page via PAGE_LANDMARKS.
"""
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
DENSITY_MAP_BOX = (648, 552, 948, 852)
# The grid follows the fovea, so the numbers have no fixed position. They do sit
# at a fixed distance from each other: position -> offset from the center number.
DENSITY_NUMBER_OFFSETS = {
    "top": (0, -88),
    "left": (-88, 0),
    "center": (0, 0),
    "right": (88, 0),
    "bottom": (0, 88),
}
# The B-scan crosshair, drawn over the digits at the middle of the panel.
DENSITY_CROSSHAIR = (798, 702)  # (x, y)

# Arial digits rendered at the size this panel prints them, by
# scripts/make_octa_density_glyphs.py -- 10 cells of DENSITY_GLYPH_SIZE, 0 to 9.
DENSITY_GLYPHS_FILE = Path(__file__).with_name("octa_density_digits.png")
DENSITY_GLYPH_SIZE = (15, 20)  # (width, height)
# Arial's digit and "." advance widths at that size.
DENSITY_DIGIT_ADVANCE = 15.0
DENSITY_POINT_ADVANCE = 7.5
