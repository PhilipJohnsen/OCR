"""Orchestrates ROI extraction for one report image into a flat CSV-ready row.

Supports multiple Topcon report layouts (config/GlaucomaHood.py,
config/GlaucomaReport.py, config/OCTA.py) selected via the `report_type`
argument. All share the same human-readable column-naming convention --
"<Display Name>" / "<Display Name> confidence", a single `avg_confidence`
rollup, and Nasal/Temporal labels mirrored by eye -- but each report type has
its own header/body extractor since the underlying fields printed on the
layouts differ.
"""
import math
import re
import shutil
from pathlib import Path
from typing import Any

import cv2

from config import GlaucomaHood, GlaucomaReport, OCTA, settings
from . import align, density, fields, sectors

REPORT_CONFIGS = {
    "GlaucomaHood": GlaucomaHood,
    "GlaucomaReport": GlaucomaReport,
    "OCTA": OCTA,
}

FILENAME_RE = re.compile(
    r"^(?P<patient_id>\d{6}-\d{4})_(?P<date>\d{8})_(?P<time>\d{6})"
    r"_OCTReport_(?P<eye>[LR])_(?P<seq>\d+)"
)

# (min, max) plausibility ranges for fields where "OCR succeeded but produced
# nonsense" needs to be caught (e.g. misread digits giving RNFL thickness of 900um).
NUMERIC_RANGES = {
    "image_quality": (0, 100),
    "age": (0, 120),
    # Every quadrant/clock-hour/GCL sector thickness value, in um. Below 10 means a
    # digit went missing (no sector is that thin), see _thickness_field.
    "rnfl": (10, 350),
    "density": (0, 100),  # OCTA vessel density, in %
}

# A name never ends in punctuation, but a stray mark just after the last glyph
# (Glaucoma Report 1 philip.tif has a 2px dot after "Jo") OCRs as ":" or "." --
# match lazily and drop any trailing run of those.
NAME_PATTERN = r"Name:?\s*(.*?)[\s.:;,'`]*$"

# DOB and Age are OCR'd as two separate tokens out of the same "DOB: .../ Age:
# .." crop -- tesseract scores digit-only "15" much higher than a slash-
# separated date like "2008/07/03" even when both read correctly, so DOB sits
# well below the general FIELD_CONFIDENCE_THRESHOLD on essentially every
# report, for both report types (they share this header layout). A
# dedicated, lower bar for this one field avoids flagging that as
# review-worthy while still catching an actually bad read.
DOB_CONFIDENCE_THRESHOLD = 70

# 12-clock-hour RNFL labels, for a LEFT eye report (Nasal on the left of the
# wheel, at 9 o'clock). 12 = top/Superior, clockwise. For a RIGHT eye report,
# Nasal and Temporal sit on opposite sides of the wheel -- _hood_clock_label()
# below swaps those two words rather than re-deriving a second table, since
# the clock-hour position itself doesn't move, only which side of the eye it
# corresponds to. Originally GlaucomaHood-specific, now also used by
# GlaucomaReport's RNFL clock wheel (same naming scheme, per request).
HOOD_CLOCK_LABELS_L = {
    12: "RNFL Superior Superior",
    1: "RNFL Superior Temporal",
    2: "RNFL Temporal Top",
    3: "RNFL Temporal Temporal",
    4: "RNFL Temporal Bottom",
    5: "RNFL Inferior Temporal",
    6: "RNFL Inferior Inferior",
    7: "RNFL Inferior Nasal",
    8: "RNFL Nasal Bottom",
    9: "RNFL Nasal Nasal",
    10: "RNFL Nasal Top",
    11: "RNFL Superior Nasal",
}

HOOD_QUADRANT_LABELS = {"S": "RNFL Superior", "T": "RNFL Temporal", "N": "RNFL Nasal", "I": "RNFL Inferior"}


# GlaucomaReport's "Average thickness RNFL(um)" values, derived from the clock
# wheel rather than OCR'd off the printed panel: each is the mean of its
# component sectors, rounded half-up to a whole um. The component names are
# the same set for either eye (only their wheel positions mirror), so no eye
# handling is needed here.
RNFL_THICKNESS_AVERAGES = {
    "RNFL Avg total thickness": tuple(HOOD_CLOCK_LABELS_L.values()),
    "RNFL Avg superior thickness": ("RNFL Superior Superior", "RNFL Superior Nasal", "RNFL Superior Temporal"),
    "RNFL Avg inferior thickness": ("RNFL Inferior Inferior", "RNFL Inferior Nasal", "RNFL Inferior Temporal"),
}
RNFL_WHEEL_COLUMNS = frozenset(HOOD_CLOCK_LABELS_L.values())


def derive_rnfl_thickness(row: dict[str, Any]) -> list[float]:
    """Write the RNFL_THICKNESS_AVERAGES columns into `row` from its wheel
    columns, and return their confidences. Each confidence is the mean of its
    components' confidences. A missing or implausible component blanks the
    value with confidence 0 -- that component is already flagged for review
    itself, and the GUI re-derives these whenever a reviewer corrects a wheel
    value (see GUI/gui.py)."""
    lo, hi = NUMERIC_RANGES["rnfl"]
    confidences = []
    for display_name, components in RNFL_THICKNESS_AVERAGES.items():
        try:
            values = [float(row[c]) for c in components]
        except (KeyError, ValueError):
            values = None
        if values and all(lo <= v <= hi for v in values):
            value = str(math.floor(sum(values) / len(values) + 0.5))
            confidence = round(sum(row[f"{c} confidence"] for c in components) / len(components), 1)
        else:
            value, confidence = "", 0.0
        row[display_name] = value
        row[f"{display_name} confidence"] = confidence
        confidences.append(confidence)
    return confidences


# The eye the sector columns are labelled for when R/L eye can't be read. The row
# is flagged then, and a reviewer correcting the eye relabels them (see
# remap_eye_columns).
DEFAULT_MAPPING_EYE = "L"


def mapping_eye(eye: str) -> str:
    """The eye a row's sector columns were labelled for, given its R/L eye value."""
    return eye if eye in ("L", "R") else DEFAULT_MAPPING_EYE


def swap_nasal_temporal(label: str) -> str:
    """A sector label as the other eye names it: Nasal and Temporal sit on
    opposite sides of a left and a right eye's graphics, so the two words swap.
    Three-step swap avoids one word's replacement being re-matched by the other's."""
    return label.replace("Temporal", "\0").replace("Nasal", "Temporal").replace("\0", "Nasal")


def filename_eye(source_file: str) -> str | None:
    """The eye in a filename following Topcon's pattern (FILENAME_RE), else None."""
    m = FILENAME_RE.match(Path(source_file).stem)
    return m.group("eye") if m else None


def _hood_clock_label(hour: int, eye: str) -> str:
    base = HOOD_CLOCK_LABELS_L[hour]
    return base if eye == "L" else swap_nasal_temporal(base)


# GlaucomaReport's GCL++/GCL+ macula 6-sector grids, for a LEFT eye report
# (Nasal on the left, same convention as the RNFL wheel above). The grid's
# four diagonal sectors are named by which side (Nasal/Temporal) they're on
# and whether they're the upper or lower one on that side; top/bottom are
# always Superior/Inferior regardless of eye.
GLAUCOMA_REPORT_GCL_LABELS_L = {
    "top": "Superior",
    "upper_left": "NasalTop",
    "upper_right": "TemporalTop",
    "lower_left": "NasalBottom",
    "lower_right": "TemporalBottom",
    "bottom": "Inferior",
}


def _gcl_sector_label(prefix: str, position: str, eye: str) -> str:
    suffix = GLAUCOMA_REPORT_GCL_LABELS_L[position]
    return f"{prefix} {suffix if eye == 'L' else swap_nasal_temporal(suffix)}"


# OCTA's density map, for a LEFT eye report (Nasal on the left, as above; the
# samples' fundus photos confirm it, with the optic disc on the nasal side).
OCTA_DENSITY_LABELS_L = {
    "top": "Density Superior",
    "left": "Density Nasal",
    "center": "Density Central",
    "right": "Density Temporal",
    "bottom": "Density Inferior",
}


def _octa_density_label(position: str, eye: str) -> str:
    label = OCTA_DENSITY_LABELS_L[position]
    return label if eye == "L" else swap_nasal_temporal(label)


# Every column whose label depends on the eye, under either eye's naming.
EYE_DEPENDENT_COLUMNS = frozenset(
    name
    for label in (
        *HOOD_CLOCK_LABELS_L.values(),
        *HOOD_QUADRANT_LABELS.values(),
        *(f"{prefix} {suffix}" for prefix in ("GCL++", "GCL+") for suffix in GLAUCOMA_REPORT_GCL_LABELS_L.values()),
        *OCTA_DENSITY_LABELS_L.values(),
    )
    for name in (label, swap_nasal_temporal(label))
)


def remap_eye_columns(row: dict[str, Any], from_eye: str, to_eye: str) -> dict[str, str]:
    """Relabel a row's sector columns from one eye's naming to the other's, after
    a reviewer corrects R/L eye: each Nasal/Temporal pair swaps its values and
    confidences. Superior/Inferior/Central columns stay, and so do the derived
    RNFL averages, whose sectors are the same set for either eye.

    Returns {old column: new column} for every column whose value moved -- empty
    when the eye didn't change."""
    if from_eye == to_eye:
        return {}
    moved = {}
    for column in row:
        other = swap_nasal_temporal(column)
        if column in EYE_DEPENDENT_COLUMNS and other != column and other in row:
            moved[column] = other
    for column, other in moved.items():
        if column < other:  # each pair once
            row[column], row[other] = row[other], row[column]
            a, b = f"{column} confidence", f"{other} confidence"
            if a in row and b in row:
                row[a], row[b] = row[b], row[a]
    return moved


def _octa_scan_size(image, config) -> tuple[str | None, str]:
    """The OCTA scan size to read the Density Map with -- one of
    config.DENSITY_PROFILES' keys -- or (None, why not): no mm part on the
    Scantype line, one read below config.SCAN_SIZE_MIN_CONFIDENCE, or a size
    without a density template."""
    size, confidence, line = fields.extract_scan_size(
        image, config.TEXT_FIELDS["scan_info"], config.SCAN_SIZE_PATTERN, border=config.TEXT_OCR_BORDER,
    )
    if size is None:
        return None, f'no scan size on the Scan line, read as "{line}"'
    if confidence < config.SCAN_SIZE_MIN_CONFIDENCE:
        return None, f"{size} read at confidence {confidence:.0f}, below {config.SCAN_SIZE_MIN_CONFIDENCE}"
    if size not in config.DENSITY_PROFILES:
        return None, f"{size} has no density template"
    return size, ""


# Review crop of the whole Density Map, saved for a report whose scan size is
# unknown so a reviewer can tell the size from the grid. Not a CSV column, so the
# GUI's field review skips it.
SCAN_SIZE_DENSITY_CROP = "Density map"


class LayoutMismatch(Exception):
    pass


def _write_named_field(
    row, field_confidences, low_confidence_rois, reasons, display_name: str,
    result: fields.FieldResult, box, numeric_range=None, confidence_threshold=None, review_as=None,
) -> bool:
    """Writes value + confidence under human-readable column names --
    "<Display Name>" / "<Display Name> confidence" -- and registers the ROI
    for review-crop saving when the field is invalid or low-confidence.
    "/" is swapped for "-" in the saved crop's filename only (e.g. "R/L eye"
    -> "R-L eye.png", "C/D Area Ratio" -> "C-D Area Ratio.png") since "/" is
    a path separator, not a valid filename character -- the CSV column
    itself keeps the real display_name.

    confidence_threshold overrides settings.FIELD_CONFIDENCE_THRESHOLD for
    fields (like DOB) whose realistic OCR confidence ceiling sits below the
    general bar even when read correctly.

    review_as saves the review crop under another column's name instead --
    for a derived field (GlaucomaReport's Age) whose fix is made in the field
    it came from (DOB), not in the derived value itself."""
    if confidence_threshold is None:
        confidence_threshold = settings.FIELD_CONFIDENCE_THRESHOLD
    row[display_name] = result.value
    row[f"{display_name} confidence"] = round(result.confidence, 1)
    valid = result.valid
    if valid and numeric_range and result.value != "":
        try:
            valid = numeric_range[0] <= float(result.value) <= numeric_range[1]
        except ValueError:
            valid = False
    field_confidences.append(result.confidence)
    if not valid or result.confidence < confidence_threshold:
        low_confidence_rois.append(((review_as or display_name).replace("/", "-"), box))
        reasons.append(f"{display_name}_low_confidence")
    return valid


def extract_report(image_path: Path, report_type: str = "GlaucomaHood", scan_size: str | None = None) -> dict[str, Any]:
    """scan_size, for OCTA only: one of OCTA.DENSITY_PROFILES' keys, picked by a
    reviewer, to use in place of the one read off the Scantype line.

    An OCTA report whose scan size can't be read, or has no density template,
    comes back with scan_size_unknown set and its Density Map left unread: the
    GUI asks a reviewer for the size and runs it again with scan_size."""
    if report_type not in REPORT_CONFIGS:
        raise ValueError(f"Unknown report_type {report_type!r}; expected one of {sorted(REPORT_CONFIGS)}")
    config = REPORT_CONFIGS[report_type]
    is_hood = report_type == "GlaucomaHood"

    row: dict[str, Any] = {"source_file": image_path.name, "report_type": report_type}
    low_confidence_rois: list[tuple[str, tuple[int, int, int, int]]] = []
    reasons: list[str] = []

    # Wipe any review crops left over from a previous run of this same file --
    # otherwise a field that used to be flagged but now reads fine leaves a
    # stale, misleading crop behind (review dir isn't touched at all when a
    # row no longer needs review).
    shutil.rmtree(Path(settings.REVIEW_DIR) / image_path.stem, ignore_errors=True)

    image = cv2.imread(str(image_path))
    if image is None:
        row["layout_error"] = "image could not be read"
        row["needs_human_review"] = True
        return row

    # Every report type's boxes are calibrated for one exact export
    # resolution -- a config can declare its own EXPECTED_IMAGE_SIZE (see
    # config/GlaucomaReport.py) when it differs from the shared default
    # (settings.EXPECTED_IMAGE_SIZE, which GlaucomaHood uses). A config with
    # PAGE_LANDMARKS gets its image shifted onto the reference page first
    # (src/align.py), so a few pixels of extra margin or offset -- e.g. a
    # hand-cropped screenshot -- still reads. Otherwise (or if alignment
    # fails) don't silently crop garbage out of a differently-shaped report:
    # flag it, with the reason in layout_error.
    expected_size = getattr(config, "EXPECTED_IMAGE_SIZE", settings.EXPECTED_IMAGE_SIZE)
    landmarks = getattr(config, "PAGE_LANDMARKS", None)
    if landmarks:
        image, align_error = align.align_to_reference(image, landmarks, expected_size)
        if image is None:
            row["layout_error"] = align_error
            row["needs_human_review"] = True
            return row
    else:
        h, w = image.shape[:2]
        if (w, h) != expected_size:
            row["layout_error"] = f"image is {w}x{h}, expected {expected_size[0]}x{expected_size[1]}"
            row["needs_human_review"] = True
            return row

    field_confidences: list[float] = []

    if is_hood:
        eye_for_mapping = _extract_hood_header(image, config, row, field_confidences, low_confidence_rois, reasons)
        _extract_hood_body(image, config, eye_for_mapping, row, field_confidences, low_confidence_rois, reasons)
    elif report_type == "OCTA":
        eye_for_mapping = _extract_octa_header(image, config, row, field_confidences, low_confidence_rois, reasons)
        size, unknown_why = (scan_size, "") if scan_size else _octa_scan_size(image, config)
        profile = config.DENSITY_PROFILES.get(size)
        row["Scan size"] = size if profile else ""
        _extract_octa_body(
            image, config, eye_for_mapping, profile, row, field_confidences, low_confidence_rois, reasons,
        )
        if profile is None:
            row["scan_size_unknown"] = unknown_why or f"{size} has no density template"
    else:
        eye_for_mapping = _extract_glaucoma_report_header(
            image, config, row, field_confidences, low_confidence_rois, reasons
        )
        _extract_glaucoma_report_body(
            image, config, eye_for_mapping, row, field_confidences, low_confidence_rois, reasons
        )

    # --- cross-check against the filename, when it follows the known pattern --
    m = FILENAME_RE.match(image_path.stem)
    if m:
        row["filename_patient_id_match"] = m.group("patient_id") == row.get("ID")
        row["filename_eye_match"] = filename_eye(image_path.name) == row.get("R/L eye")
        if not row["filename_patient_id_match"]:
            reasons.append("patient_id_filename_mismatch")
        if not row["filename_eye_match"]:
            reasons.append("eye_filename_mismatch")
    else:
        row["filename_patient_id_match"] = None
        row["filename_eye_match"] = None

    # --- roll up overall confidence + review flag ------------------------------
    overall_confidence = sum(field_confidences) / len(field_confidences) if field_confidences else 0.0
    row["avg_confidence"] = round(overall_confidence, 1)
    needs_review = bool(reasons) or overall_confidence < settings.ROW_CONFIDENCE_THRESHOLD
    row["needs_human_review"] = needs_review

    if needs_review:
        _save_review_crops(image, image_path.stem, low_confidence_rois)

    return row


def _extract_hood_header(image, config, row, field_confidences, low_confidence_rois, reasons) -> str:
    """GlaucomaHood's header fields, under the human-readable column names
    requested for this report type: ID, Name, Gender, DOB, Age, Fixation
    type, Scan type, R/L eye, Image Quality. Ethnicity/Technician/Capture
    Date aren't extracted at all for this report type. Returns the eye value
    ('L'/'R'), defaulting to 'L' when unreadable, so callers can resolve N/T
    sides."""
    text_fields = {
        "ID": (config.TEXT_FIELDS["patient_id"], r"ID:?\s*([\w-]+)"),
        "Name": (config.TEXT_FIELDS["name"], NAME_PATTERN),
        "Gender": (config.TEXT_FIELDS["gender"], r"Gender:?\s*(\w*)"),
        "Fixation type": (config.TEXT_FIELDS["fixation"], r"Fixation:?\s*(.*)"),
        "Scan type": (config.TEXT_FIELDS["scan_info"], r"Scan:?\s*(.*)"),
    }
    for display_name, (box, pattern) in text_fields.items():
        result = fields.extract_labeled_field(image, box, pattern)
        _write_named_field(row, field_confidences, low_confidence_rois, reasons, display_name, result, box)

    dob_age_box = config.TEXT_FIELDS["dob_age"]
    dob_result = fields.extract_labeled_field(image, dob_age_box, r"DOB:?\s*(\d{4}/\d{2}/\d{2})")
    _write_named_field(
        row, field_confidences, low_confidence_rois, reasons, "DOB", dob_result, dob_age_box,
        confidence_threshold=DOB_CONFIDENCE_THRESHOLD,
    )
    # Match the trailing number rather than anchoring on the "Age" label text --
    # OCR sometimes mangles that label (e.g. "Aaqe") while the digits stay clean.
    age_result = fields.extract_labeled_field(image, dob_age_box, r"(\d{1,3})\s*$")
    _write_named_field(
        row, field_confidences, low_confidence_rois, reasons, "Age", age_result, dob_age_box,
        numeric_range=NUMERIC_RANGES["age"],
    )

    # --- eye laterality ------------------------------------------------------
    eye_result = fields.extract_eye_laterality(image, config.EYE_BOX)
    _write_named_field(row, field_confidences, low_confidence_rois, reasons, "R/L eye", eye_result, config.EYE_BOX)

    # --- image quality ---------------------------------------------------------
    quality_result, quality_band = fields.extract_image_quality(image, config.IMAGE_QUALITY_BOX)
    quality_valid = _write_named_field(
        row, field_confidences, low_confidence_rois, reasons, "Image Quality", quality_result,
        config.IMAGE_QUALITY_BOX, numeric_range=NUMERIC_RANGES["image_quality"],
    )
    row["image_quality_band"] = quality_band
    is_low_scan_quality = quality_valid and float(quality_result.value) < settings.IMAGE_QUALITY_LOW_THRESHOLD
    row["low_scan_quality"] = is_low_scan_quality
    if is_low_scan_quality:
        reasons.append("low_scan_quality")

    return mapping_eye(eye_result.value)


def _thickness_field(value: str, conf: float) -> fields.FieldResult:
    """An RNFL/GCL sector thickness: whole um within NUMERIC_RANGES["rnfl"],
    with no leading zero -- a "07" is a "107" missing its first digit."""
    lo, hi = NUMERIC_RANGES["rnfl"]
    valid = value.isdigit() and not value.startswith("0") and lo <= int(value) <= hi
    return fields.FieldResult(value=value, confidence=conf, valid=valid)


# Cross-checks between values a report prints, each calculated from the others.
# A failed check sends every value it involves to review, however confidently
# each was read: it means at least one of them is wrong, not which.
#
# GlaucomaHood: each RNFL quadrant is the mean of the three clock hours it spans
# (90 degrees = 3 x 30). All values are printed rounded, so they agree within 1.
HOOD_QUADRANT_HOURS = {
    quadrant: tuple(HOOD_CLOCK_LABELS_L[h] for h in hours)
    for quadrant, hours in (
        ("RNFL Superior", (11, 12, 1)),
        ("RNFL Temporal", (2, 3, 4)),
        ("RNFL Inferior", (5, 6, 7)),
        ("RNFL Nasal", (8, 9, 10)),
    )
}
HOOD_QUADRANT_TOLERANCE = 1.0
# GlaucomaReport: the printed "Average thickness RNFL" values against the same
# averages derived from the clock wheel. Topcon averages the unrounded sectors,
# so the two differ by 1 on some reports (5 of 36 values on the samples).
RNFL_AVERAGE_PANEL_ROWS = {
    "RNFL Avg total thickness": "total",
    "RNFL Avg superior thickness": "superior",
    "RNFL Avg inferior thickness": "inferior",
}
RNFL_AVERAGE_TOLERANCE = 1
# Disc Topography: values print to 0.01, so each true value lies within this of
# the printed one.
DISC_HALF_UNIT = 0.005


def _send_to_review(rois, low_confidence_rois, reasons, reason: str):
    low_confidence_rois.extend(rois)
    reasons.append(reason)


def _number(row, column) -> float | None:
    try:
        return float(row[column])
    except (KeyError, TypeError, ValueError):
        return None


def _check_hood_quadrants(row, wheel_rois, low_confidence_rois, reasons):
    """Each quadrant against the mean of its clock hours. On any mismatch, or a
    value missing, all 16 wheel values go to review. Written to
    row["rnfl_average_check"]."""
    problems = []
    for quadrant, hours in HOOD_QUADRANT_HOURS.items():
        q, values = _number(row, quadrant), [_number(row, h) for h in hours]
        if q is None or None in values:
            problems.append(f"{quadrant} not checkable")
        elif abs(q - sum(values) / 3) > HOOD_QUADRANT_TOLERANCE:
            problems.append(f"{quadrant} {q:g} vs its clock hours' mean {sum(values) / 3:.1f}")
    row["rnfl_average_check"] = "; ".join(problems) or "ok"
    if problems:
        _send_to_review(wheel_rois, low_confidence_rois, reasons, "rnfl_average_mismatch")


def _check_rnfl_averages(image, config, row, wheel_rois, low_confidence_rois, reasons):
    """The printed Average thickness RNFL values against the ones derived from
    the clock wheel (already in `row`). On any mismatch, or a printed value that
    can't be read confidently, all 12 wheel values go to review -- a longer
    review rather than a wrong value. Written to row["rnfl_average_check"]."""
    problems = []
    for name, key in RNFL_AVERAGE_PANEL_ROWS.items():
        printed = fields.extract_panel_value(image, config.RNFL_AVERAGE_BOXES[key], decimal=False)
        derived = _number(row, name)
        if not printed.valid or printed.value == "" or printed.confidence < settings.FIELD_CONFIDENCE_THRESHOLD:
            problems.append(f"printed {key} average not read")
        elif derived is None:
            problems.append(f"{key} average not derivable from the wheel")
        elif abs(int(printed.value) - derived) > RNFL_AVERAGE_TOLERANCE:
            problems.append(f"printed {key} average {printed.value} vs wheel's {derived:g}")
    row["rnfl_average_check"] = "; ".join(problems) or "ok"
    if problems:
        _send_to_review(wheel_rois, low_confidence_rois, reasons, "rnfl_average_mismatch")


def _overlap(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] <= b[1] + 1e-9 and b[0] <= a[1] + 1e-9


def _check_disc_topography(row, disc_rois, low_confidence_rois, reasons):
    """Disc Topography's calculated values against the ones they come from:
    Rim Area = Disc Area - Cup Area, C/D Area Ratio = Cup Area / Disc Area, and
    Linear CDR = sqrt(C/D Area Ratio). Every printed value is rounded to 0.01,
    so each relation is tested on the ranges the true values can lie in. A
    relation that fails sends the values in it to review; one with a value
    missing is skipped (that value is flagged already). Written to
    row["disc_topography_check"]."""
    h = DISC_HALF_UNIT
    disc, cup, rim, cd, linear = (
        _number(row, c) for c in ("Disc Area", "Cup Area", "Rim Area", "C/D Area Ratio", "Linear CDR")
    )
    if all(row.get(c, "") == "" for c in ("Disc Area", "Cup Area", "Rim Area", "C/D Area Ratio", "Linear CDR")):
        row["disc_topography_check"] = "not printed"
        return
    relations = [
        ("Rim Area = Disc Area - Cup Area", ("Disc Area", "Cup Area", "Rim Area"),
         lambda: _overlap((rim - h, rim + h), (disc - cup - 2 * h, disc - cup + 2 * h))),
        ("C/D Area Ratio = Cup Area / Disc Area", ("Disc Area", "Cup Area", "C/D Area Ratio"),
         lambda: disc - h > 0 and _overlap((cd - h, cd + h), ((cup - h) / (disc + h), (cup + h) / (disc - h)))),
        ("Linear CDR = sqrt(C/D Area Ratio)", ("C/D Area Ratio", "Linear CDR"),
         lambda: _overlap((linear - h, linear + h), (math.sqrt(max(cd - h, 0)), math.sqrt(cd + h)))),
    ]
    failed, unchecked = [], []
    for name, columns, holds in relations:
        if any(_number(row, c) is None for c in columns):
            unchecked.append(name)
        elif not holds():
            failed.append(name)
            _send_to_review([(c.replace("/", "-"), disc_rois[c]) for c in columns], low_confidence_rois, reasons,
                            "disc_topography_inconsistent")
    if failed:
        row["disc_topography_check"] = "failed: " + "; ".join(failed)
    else:
        row["disc_topography_check"] = "ok" if not unchecked else "not checkable: " + "; ".join(unchecked)


def _extract_hood_body(image, config, eye_for_mapping, row, field_confidences, low_confidence_rois, reasons):
    """RNFL 4-slice quadrant wheel and 12-slice clock wheel, under the
    human-readable names requested for GlaucomaHood. Both follow the eye's
    Nasal/Temporal mirroring -- Superior and Inferior never move. The quadrants
    are then checked against the clock hours (_check_hood_quadrants)."""
    wheel_rois = []
    quad = sectors.read_quadrant_wheel(image, eye_for_mapping, config.RNFL_QUADRANT_LABEL_BOXES)
    for label in ("S", "T", "N", "I"):
        display_name = HOOD_QUADRANT_LABELS[label]
        value, conf, box = quad[label]
        _write_named_field(
            row, field_confidences, low_confidence_rois, reasons, display_name, _thickness_field(value, conf), box,
        )
        wheel_rois.append((display_name, box))

    clock = sectors.read_clock_wheel(image, config.RNFL_CLOCK_LABEL_BOXES)
    for hour in (12, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11):
        display_name = _hood_clock_label(hour, eye_for_mapping)
        value, conf, box = clock[hour]
        _write_named_field(
            row, field_confidences, low_confidence_rois, reasons, display_name, _thickness_field(value, conf), box,
        )
        wheel_rois.append((display_name, box))

    _check_hood_quadrants(row, wheel_rois, low_confidence_rois, reasons)


def _extract_glaucoma_report_header(image, config, row, field_confidences, low_confidence_rois, reasons) -> str:
    """GlaucomaReport's header fields: ID, Name, Gender, DOB, Age, Fixation,
    Scantype, R/L eye, Image quality, Capture Date. Ethnicity/Technician
    aren't extracted at all for this report type. Age is computed from DOB and
    Capture Date rather than OCR'd. Returns the eye value
    ('L'/'R'), defaulting to 'L' when unreadable, so callers can resolve N/T
    sides."""
    text_fields = {
        "ID": (config.TEXT_FIELDS["patient_id"], r"ID:?\s*([\w-]+)"),
        "Name": (config.TEXT_FIELDS["name"], NAME_PATTERN),
        "Gender": (config.TEXT_FIELDS["gender"], r"Gender:?\s*(\w*)"),
        "Fixation": (config.TEXT_FIELDS["fixation"], r"Fixation:?\s*(.*)"),
        "Scantype": (config.TEXT_FIELDS["scan_info"], r"Scan:?\s*(.*)"),
    }
    for display_name, (box, pattern) in text_fields.items():
        result = fields.extract_labeled_field(image, box, pattern)
        _write_named_field(row, field_confidences, low_confidence_rois, reasons, display_name, result, box)

    # Dates are read day/month/year as separate digit-only crops (see
    # config/GlaucomaReport.py), so they score like any other number -- no
    # DOB_CONFIDENCE_THRESHOLD special case needed here, unlike GlaucomaHood's
    # whole-line DOB read.
    capture_box = config.CAPTURE_DATE_LINE
    capture_result, capture_date = fields.extract_date(image, capture_box)
    _write_named_field(
        row, field_confidences, low_confidence_rois, reasons, "Capture Date", capture_result, capture_box,
    )
    dob_box = config.DOB_LINE
    dob_result, dob = fields.extract_date(image, dob_box)
    _write_named_field(row, field_confidences, low_confidence_rois, reasons, "DOB", dob_result, dob_box)

    # Age is derived, not OCR'd: age on the capture date, which is what the
    # report prints. Only as trustworthy as the two dates it came from. A bad
    # Age is reviewed via the DOB crop -- the GUI re-derives Age whenever a
    # reviewer corrects DOB or Capture Date (see GUI/gui.py).
    if dob and capture_date:
        age_result = fields.FieldResult(
            value=str(fields.age_on(dob, capture_date)),
            confidence=min(dob_result.confidence, capture_result.confidence),
            valid=True,
        )
    else:
        age_result = fields.FieldResult(value="", confidence=0.0, valid=False)
    _write_named_field(
        row, field_confidences, low_confidence_rois, reasons, "Age", age_result, dob_box,
        numeric_range=NUMERIC_RANGES["age"], review_as="DOB",
    )

    # --- eye laterality ------------------------------------------------------
    eye_result = fields.extract_eye_laterality(image, config.EYE_BOX)
    _write_named_field(row, field_confidences, low_confidence_rois, reasons, "R/L eye", eye_result, config.EYE_BOX)

    # --- image quality ---------------------------------------------------------
    quality_result, quality_band = fields.extract_image_quality(image, config.IMAGE_QUALITY_BOX)
    quality_valid = _write_named_field(
        row, field_confidences, low_confidence_rois, reasons, "Image quality", quality_result,
        config.IMAGE_QUALITY_BOX, numeric_range=NUMERIC_RANGES["image_quality"],
    )
    row["image_quality_band"] = quality_band
    is_low_scan_quality = quality_valid and float(quality_result.value) < settings.IMAGE_QUALITY_LOW_THRESHOLD
    row["low_scan_quality"] = is_low_scan_quality
    if is_low_scan_quality:
        reasons.append("low_scan_quality")

    return mapping_eye(eye_result.value)


def _extract_glaucoma_report_body(image, config, eye_for_mapping, row, field_confidences, low_confidence_rois, reasons):
    """RNFL 12-slice clock wheel (same naming/eye-mirroring scheme as
    GlaucomaHood), GCL++/GCL+ macula 6-sector grids (mirrored the same way),
    average RNFL thickness (derived from the wheel, and checked against the
    printed one), and disc topography panel (checked against its own
    calculations)."""
    # Wheel and GCL boxes are anchors, re-fit to each printed number's actual
    # width (2 or 3 digits) before reading -- see sectors.locate_number.
    wheel_rois = []
    clock = sectors.read_clock_wheel(image, config.RNFL_CLOCK_LABEL_BOXES, locate=True)
    for hour in (12, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11):
        display_name = _hood_clock_label(hour, eye_for_mapping)
        value, conf, box = clock[hour]
        _write_named_field(
            row, field_confidences, low_confidence_rois, reasons, display_name, _thickness_field(value, conf), box,
        )
        wheel_rois.append((display_name, box))

    for prefix, boxes in (("GCL++", config.GCL_PLUS_PLUS_SECTOR_BOXES), ("GCL+", config.GCL_PLUS_SECTOR_BOXES)):
        grid = sectors.read_number_grid(image, boxes, config.GCL_DARK_THRESHOLD, locate=True)
        for position, (value, conf, box) in grid.items():
            display_name = _gcl_sector_label(prefix, position, eye_for_mapping)
            _write_named_field(
                row, field_confidences, low_confidence_rois, reasons, display_name, _thickness_field(value, conf), box,
            )

    # "Average thickness RNFL(um)" panel: derived from the wheel just read, then
    # the printed one is read to check the wheel against.
    field_confidences.extend(derive_rnfl_thickness(row))
    _check_rnfl_averages(image, config, row, wheel_rois, low_confidence_rois, reasons)

    # Disc Topography panel: "Label (unit)   value" rows, decimal value.
    disc_labels = {
        "disc_area": "Disc Area",
        "cup_area": "Cup Area",
        "rim_area": "Rim Area",
        "cd_area_ratio": "C/D Area Ratio",
        "linear_cdr": "Linear CDR",
        "vertical_cdr": "Vertical CDR",
        "cup_volume": "Cup Volume",
        "rim_volume": "Rim Volume",
        "horizontal_dd": "Horizontal D.D",
        "vertical_dd": "Vertical D.D",
    }
    disc_rois = {}
    for key, display_name in disc_labels.items():
        box = config.DISC_TOPOGRAPHY_FIELDS[key]
        result = fields.extract_panel_value(image, box, decimal=True)
        _write_named_field(row, field_confidences, low_confidence_rois, reasons, display_name, result, box)
        disc_rois[display_name] = box
    _check_disc_topography(row, disc_rois, low_confidence_rois, reasons)


def _extract_octa_header(image, config, row, field_confidences, low_confidence_rois, reasons) -> str:
    """OCTA's header fields, the same set as GlaucomaReport's: ID, Name, Gender,
    DOB, Age, Fixation, Scantype, R/L eye, Image quality, Capture Date. Age is
    computed from DOB and Capture Date rather than OCR'd. Returns the eye value
    ('L'/'R'), defaulting to 'L' when unreadable, so callers can resolve N/T
    sides."""
    text_fields = {
        "ID": (config.TEXT_FIELDS["patient_id"], r"ID:?\s*([\w-]+)", config.LARGE_TEXT_UPSCALE),
        "Name": (config.TEXT_FIELDS["name"], NAME_PATTERN, config.LARGE_TEXT_UPSCALE),
        "Gender": (config.TEXT_FIELDS["gender"], r"Gender:?\s*(\w*)", None),
        "Fixation": (config.TEXT_FIELDS["fixation"], r"Fixation:?\s*(.*)", None),
        "Scantype": (config.TEXT_FIELDS["scan_info"], r"Scan:?\s*(.*)", None),
    }
    for display_name, (box, pattern, scale) in text_fields.items():
        result = fields.extract_labeled_field(image, box, pattern, scale=scale, border=config.TEXT_OCR_BORDER)
        _write_named_field(row, field_confidences, low_confidence_rois, reasons, display_name, result, box)

    capture_box = config.CAPTURE_DATE_LINE
    capture_result, capture_date = fields.extract_year_first_date(image, capture_box)
    _write_named_field(row, field_confidences, low_confidence_rois, reasons, "Capture Date", capture_result, capture_box)
    dob_box = config.DOB_LINE
    dob_result, dob = fields.extract_year_first_date(image, dob_box)
    _write_named_field(row, field_confidences, low_confidence_rois, reasons, "DOB", dob_result, dob_box)

    # Same derivation as GlaucomaReport's Age: a bad Age is reviewed via the DOB
    # crop, and the GUI re-derives it when a reviewer corrects either date.
    if dob and capture_date:
        age_result = fields.FieldResult(
            value=str(fields.age_on(dob, capture_date)),
            confidence=min(dob_result.confidence, capture_result.confidence),
            valid=True,
        )
    else:
        age_result = fields.FieldResult(value="", confidence=0.0, valid=False)
    _write_named_field(
        row, field_confidences, low_confidence_rois, reasons, "Age", age_result, dob_box,
        numeric_range=NUMERIC_RANGES["age"], review_as="DOB",
    )

    # --- eye laterality ------------------------------------------------------
    eye_result = fields.extract_eye_laterality(image, config.EYE_BOX)
    _write_named_field(row, field_confidences, low_confidence_rois, reasons, "R/L eye", eye_result, config.EYE_BOX)

    # --- image quality ---------------------------------------------------------
    quality_result, quality_band = fields.extract_image_quality(image, config.IMAGE_QUALITY_BOX)
    quality_valid = _write_named_field(
        row, field_confidences, low_confidence_rois, reasons, "Image quality", quality_result,
        config.IMAGE_QUALITY_BOX, numeric_range=NUMERIC_RANGES["image_quality"],
    )
    row["image_quality_band"] = quality_band
    is_low_scan_quality = quality_valid and float(quality_result.value) < settings.IMAGE_QUALITY_LOW_THRESHOLD
    row["low_scan_quality"] = is_low_scan_quality
    if is_low_scan_quality:
        reasons.append("low_scan_quality")

    return mapping_eye(eye_result.value)


def _extract_octa_body(image, config, eye_for_mapping, profile, row, field_confidences, low_confidence_rois, reasons):
    """The layer range under each angiography panel -- what tells several reports
    of the same patient and eye apart -- and the density map's five values, read
    with the scan size's DensityProfile. Without one, the density values are left
    blank and the row is marked scan_size_unknown, with the Scantype and Density
    Map crops saved for the reviewer who picks the size."""
    for display_name, box in config.LAYER_RANGE_BOXES.items():
        result = fields.extract_layer_range(image, box, config.LAYER_BOUNDARIES)
        _write_named_field(row, field_confidences, low_confidence_rois, reasons, display_name, result, box)

    if profile is None:
        row["scan_size_unknown"] = True  # extract_report fills in why
        reasons.append("scan_size_unknown")
        for position in OCTA_DENSITY_LABELS_L:
            display_name = _octa_density_label(position, eye_for_mapping)
            row[display_name] = ""
            row[f"{display_name} confidence"] = 0.0
        # Left out of field_confidences: these weren't read badly, just not read yet.
        low_confidence_rois.append(("Scantype", config.TEXT_FIELDS["scan_info"]))
        low_confidence_rois.append((SCAN_SIZE_DENSITY_CROP, config.DENSITY_MAP_BOX))
        return

    for position, (value, conf, box) in density.read_density_map(image, config, profile).items():
        display_name = _octa_density_label(position, eye_for_mapping)
        result = fields.FieldResult(value=value, confidence=conf, valid=value != "")
        _write_named_field(
            row, field_confidences, low_confidence_rois, reasons, display_name, result, box,
            numeric_range=NUMERIC_RANGES["density"], confidence_threshold=settings.OCTA_DENSITY_CONFIDENCE_THRESHOLD,
        )


def _save_review_crops(image, stem: str, flagged_rois: list[tuple[str, tuple[int, int, int, int]]]):
    if not flagged_rois:
        return
    out_dir = Path(settings.REVIEW_DIR) / stem
    out_dir.mkdir(parents=True, exist_ok=True)
    seen = set()
    for name, box in flagged_rois:
        if name in seen:
            continue
        seen.add(name)
        x1, y1, x2, y2 = box
        cv2.imwrite(str(out_dir / f"{name}.png"), image[y1:y2, x1:x2])
