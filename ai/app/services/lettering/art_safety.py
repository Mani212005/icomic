"""Deterministic raster analysis for keeping automatic lettering off subjects."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from io import BytesIO

import numpy as np
from PIL import Image, ImageFilter

from .geometry import EPSILON, Box

# Detected faces at or above this confidence are hard no-go areas for lettering. Lower
# confidence only adds placement cost, so a golden sky mistaken for a face is cheap.
HARD_FACE_CONFIDENCE = 0.85
BIRD_CONFIDENCE = 0.7
# Subject boxes supplied by the vision step (or hand-marked fixtures) are hard no-go areas
# from this confidence upward; weaker boxes only add cost.
HARD_SUBJECT_CONFIDENCE = 0.5
# Breathing room kept around every hard box: detected boxes are never tight, and two sources
# (a vision call and a human) rarely agree to the pixel.
HARD_MARGIN = 0.004
SUBJECT_KINDS = ("face", "hand", "bird", "object")
HARD_KINDS = ("face", "hand", "bird")


@dataclass(frozen=True)
class Subject:
    """A detected face, hand, bird/prop or figure in page-normalized coordinates.

    `character` names the character a face (or hand) belongs to when the vision step could
    tell, so a speech tail can point at its own speaker.
    """

    box: Box
    kind: str
    confidence: float
    character: str | None = None


@dataclass(frozen=True)
class ArtSafetyMap:
    width: int
    height: int
    busy_integral: np.ndarray
    subject_integral: np.ndarray
    gold_integral: np.ndarray
    gold_pixel_integral: np.ndarray
    face_boxes: tuple[Box, ...]
    subjects: tuple[Subject, ...] = ()
    edge_integral: np.ndarray | None = None

    def _fraction(self, integral: np.ndarray, box: Box, aspect: float) -> float:
        x0 = max(0, min(self.width, int(box.x / aspect * self.width)))
        x1 = max(x0 + 1, min(self.width, int(np.ceil(box.right / aspect * self.width))))
        y0 = max(0, min(self.height, int(box.y * self.height)))
        y1 = max(y0 + 1, min(self.height, int(np.ceil(box.bottom * self.height))))
        total = integral[y1, x1] - integral[y0, x1] - integral[y1, x0] + integral[y0, x0]
        return float(total / ((x1 - x0) * (y1 - y0)))

    def busy_fraction(self, box: Box, aspect: float) -> float:
        return self._fraction(self.busy_integral, box, aspect)

    def subject_fraction(self, box: Box, aspect: float) -> float:
        return self._fraction(self.subject_integral, box, aspect)

    def gold_fraction(self, box: Box, aspect: float) -> float:
        return self._fraction(self.gold_integral, box, aspect)

    def gold_pixel_fraction(self, box: Box, aspect: float) -> float:
        return self._fraction(self.gold_pixel_integral, box, aspect)

    def intersects_face(self, box: Box, aspect: float, margin: float = 0.0) -> bool:
        page_box = Box(box.x / aspect, box.y, box.width / aspect, box.height)
        return any(
            page_box.overlaps(
                Box(
                    face.x - margin,
                    face.y - margin,
                    face.width + 2 * margin,
                    face.height + 2 * margin,
                )
            )
            for face in self.face_boxes
        )


def with_subjects(base: ArtSafetyMap | None, subjects: Sequence[Subject]) -> ArtSafetyMap:
    """Replace colour heuristics with explicit subject boxes, keeping detail (edge) scoring.

    Boxes from the vision step replace the face/brass/silhouette heuristics entirely; the
    local detail maps still describe how calm each slot is. Without pixels the map is flat.
    """
    if base is None:
        base = _flat_map()
    zeros = np.zeros_like(base.subject_integral)
    # Faces, hands and birds are never covered. Key objects (lamps, boats) only add cost.
    hard = tuple(
        s.box for s in subjects if s.kind in HARD_KINDS and s.confidence >= HARD_SUBJECT_CONFIDENCE
    )
    return replace(
        base,
        subject_integral=zeros,
        gold_integral=zeros,
        gold_pixel_integral=zeros,
        face_boxes=hard,
        subjects=tuple(subjects),
    )


def _flat_map() -> ArtSafetyMap:
    """A perfectly calm map with no subjects, for pages without art pixels."""
    zeros = np.zeros((73, 49), dtype=np.float64)
    return ArtSafetyMap(48, 72, zeros, zeros, zeros, zeros, (), (), zeros)


def _dilate_7(mask: np.ndarray) -> np.ndarray:
    """Separable 7x7 binary dilation matching PIL `ImageFilter.MaxFilter(7)` bit-for-bit."""
    mask_bool = np.asarray(mask, dtype=np.bool_)
    if not mask_bool.size:
        return mask_bool.copy()
    height, width = mask_bool.shape
    padded_x = np.pad(mask_bool, ((0, 0), (3, 3)), constant_values=False)
    horiz = (
        padded_x[:, :width]
        | padded_x[:, 1 : width + 1]
        | padded_x[:, 2 : width + 2]
        | padded_x[:, 3 : width + 3]
        | padded_x[:, 4 : width + 4]
        | padded_x[:, 5 : width + 5]
        | padded_x[:, 6 : width + 6]
    )
    padded_y = np.pad(horiz, ((3, 3), (0, 0)), constant_values=False)
    return (
        padded_y[:height, :]
        | padded_y[1 : height + 1, :]
        | padded_y[2 : height + 2, :]
        | padded_y[3 : height + 3, :]
        | padded_y[4 : height + 4, :]
        | padded_y[5 : height + 5, :]
        | padded_y[6 : height + 6, :]
    )


def _components(mask: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    """Return 8-connected component bounds and area in row-major first-pixel order."""
    mask_bool = np.asarray(mask, dtype=np.bool_)
    if not mask_bool.size or not mask_bool.any():
        return []
    height, width = mask_bool.shape
    padded = np.zeros((height, width + 2), dtype=np.int8)
    padded[:, 1:-1] = mask_bool
    diff = np.diff(padded, axis=1)
    ys, xs = np.nonzero(diff == 1)
    _, xe = np.nonzero(diff == -1)
    n = len(ys)
    ys_list = ys.tolist()
    xs_list = xs.tolist()
    xe_list = xe.tolist()

    parent = list(range(n))
    min_x = xs_list[:]
    max_x = xe_list[:]
    min_y = ys_list[:]
    max_y = [y + 1 for y in ys_list]
    area = [e - s for s, e in zip(xs_list, xe_list)]

    row_ranges: list[tuple[int, int, int]] = []
    i = 0
    while i < n:
        row = ys_list[i]
        j = i + 1
        while j < n and ys_list[j] == row:
            j += 1
        row_ranges.append((row, i, j))
        i = j

    for idx in range(len(row_ranges) - 1):
        r1, a, a_end = row_ranges[idx]
        r2, b, b_end = row_ranges[idx + 1]
        if r2 != r1 + 1:
            continue
        ia, ib = a, b
        while ia < a_end and ib < b_end:
            sa, ea = xs_list[ia], xe_list[ia]
            sb, eb = xs_list[ib], xe_list[ib]
            if sa <= eb and sb <= ea:
                ra = ia
                while parent[ra] != ra:
                    parent[ra] = parent[parent[ra]]
                    ra = parent[ra]
                rb = ib
                while parent[rb] != rb:
                    parent[rb] = parent[parent[rb]]
                    rb = parent[rb]
                if ra != rb:
                    # Attach the larger root to the smaller so each root stays the
                    # component's lexicographically first (y, x) run.
                    if ra > rb:
                        ra, rb = rb, ra
                    parent[rb] = ra
                    min_x[ra] = min(min_x[ra], min_x[rb])
                    max_x[ra] = max(max_x[ra], max_x[rb])
                    max_y[ra] = max(max_y[ra], max_y[rb])
                    area[ra] += area[rb]
            if ea <= eb:
                ia += 1
            else:
                ib += 1

    return [(min_x[i], min_y[i], max_x[i], max_y[i], area[i]) for i in range(n) if parent[i] == i]


def _integral(values: np.ndarray) -> np.ndarray:
    return np.pad(values.astype(np.float64), ((1, 0), (1, 0))).cumsum(0).cumsum(1)


def _pixel_mean(integral: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> float:
    x1, y1 = max(x1, x0 + 1), max(y1, y0 + 1)
    total = integral[y1, x1] - integral[y0, x1] - integral[y1, x0] + integral[y0, x0]
    return float(total / ((x1 - x0) * (y1 - y0)))


def _page_mean(integral: np.ndarray, box: Box, width: int, height: int) -> float:
    return _pixel_mean(
        integral,
        max(0, int(box.x * width)),
        max(0, int(box.y * height)),
        min(width, int(np.ceil(box.right * width))),
        min(height, int(np.ceil(box.bottom * height))),
    )


def analyze_art(image_bytes: bytes) -> ArtSafetyMap:
    """Build a calmness map and conservative subject exclusions."""
    with Image.open(BytesIO(image_bytes)) as source:
        if source.mode == "RGB":
            source.load()
            image = source
        else:
            image = source.convert("RGB")
        image.thumbnail((480, 720), Image.Resampling.LANCZOS)
        rgb = np.asarray(image, dtype=np.uint8)
    height, width, _ = rgb.shape
    red, green, blue = rgb.astype(np.int16).transpose(2, 0, 1)
    skin = (
        (red > 42)
        & (red - green > 15)
        & (green - blue > 8)
        & (red > green * 1.025)
        & (red - green < 100)
        & (green - blue < 100)
    )
    # Real skin is a saturated orange-brown. Golden skies, sunlit windows and light
    # beams satisfy the loose ordering above but are paler and more yellow, so the
    # share of tightly skin-colored pixels in a box measures how face-like it is.
    hue, saturation, value = np.asarray(Image.fromarray(rgb).convert("HSV")).transpose(2, 0, 1)
    tight = skin & (hue <= 21) & (saturation >= 105) & (value <= 215)
    tight_integral = _integral(tight)
    skin_array = _dilate_7(skin)
    cell = 4
    trim_h, trim_w = height - height % cell, width - width % cell
    skin_cells = (
        skin_array[:trim_h, :trim_w]
        .reshape(trim_h // cell, cell, trim_w // cell, cell)
        .mean(axis=(1, 3))
        >= 0.30
    )
    faces: list[Subject] = []
    subjects: list[Subject] = []

    def page_box(left, top, right, bottom):
        return Box(left, top, right - left, bottom - top)

    def add_face(box):
        faces.append(
            Subject(box, "face", min(1.0, _page_mean(tight_integral, box, width, height) / 0.35))
        )

    for x0, y0, x1, y1, area in _components(skin_cells):
        w, h = (x1 - x0) * cell, (y1 - y0) * cell
        ratio = w / max(h, 1)
        if w > width * 0.24 or h > height * 0.20:
            # Skin-colored pixels can connect from a face through a hand/body.
            # Keep a conservative upper-center head region for that figure.
            component_top = y0 * cell
            face_top = (
                max(0, component_top - h * 0.12) if component_top > height * 0.5 else component_top
            )
            face_left = max(0, x0 * cell + w * 0.25) / width
            face_top /= height
            face_right = min(width, x0 * cell + w * 0.94) / width
            face_bottom = min(height, y0 * cell + h * 0.65) / height
            add_face(Box(face_left, face_top, face_right - face_left, face_bottom - face_top))
            continue
        if w < width * 0.03 or h < height * 0.03:
            continue
        # Reject torso, hand and lighting components. The skin-color mask can
        # span several warm pixels, so only face-sized components become hard
        # exclusions; metallic props are protected by the separate gold mask.
        if w > width * 0.24 or h > height * 0.20 or not 0.38 <= ratio <= 1.65:
            continue
        # Allow a modest jaw/hairline margin. Large padding merged unrelated warm
        # regions across whole panels and falsely marked every top pocket as a face.
        pad_x, pad_y = w * 0.18, h * 0.24
        left = max(0, x0 * cell - pad_x) / width
        top = max(0, y0 * cell - pad_y) / height
        right = min(width, x1 * cell + pad_x) / width
        bottom = min(height, y1 * cell + pad_y) / height
        add_face(Box(left, top, right - left, bottom - top))

    luminance = Image.fromarray(rgb).convert("L")
    edges = np.asarray(luminance.filter(ImageFilter.FIND_EDGES), dtype=np.float32) / 255
    edge_image = Image.fromarray(np.uint8(edges * 255))
    edge_density = np.asarray(edge_image.filter(ImageFilter.BoxBlur(8)), dtype=np.float32) / 255
    gray = np.asarray(luminance, dtype=np.float32) / 255
    mean = np.asarray(luminance.filter(ImageFilter.BoxBlur(8)), dtype=np.float32) / 255
    squared = Image.fromarray(np.uint8(np.clip(gray * gray * 255, 0, 255)))
    mean_square = np.asarray(squared.filter(ImageFilter.BoxBlur(8)), dtype=np.float32) / 255
    local_variance = np.maximum(0, mean_square - mean * mean)
    color_range = (rgb.max(axis=2).astype(np.float32) - rgb.min(axis=2)) / 255
    # Calmness depends only on local detail and variation. Brightness alone must
    # not make a dark, smooth background look busy (or a bright sky look unsafe).
    edge_integral = _integral(edge_density)
    busy = (edge_density >= 0.13) | (local_variance >= 0.012)
    integral = np.pad(busy.astype(np.int32), ((1, 0), (1, 0))).cumsum(0).cumsum(1)

    # Exclude connected warm metallic highlights such as the brass bird and
    # bright props. A dilated mask catches their immediate silhouettes.
    warm_gold = (
        (rgb[:, :, 0] >= 120)
        & (rgb[:, :, 1] >= 90)
        & (rgb[:, :, 0] >= rgb[:, :, 1] * 0.90)
        & (rgb[:, :, 1] > rgb[:, :, 2] * 1.25)
        & (gray >= 0.48)
        & (color_range >= 0.20)
    )
    # Keep coarse component bounds for clear subjects and the local pixel mask
    # for large connected glows. Both must be clear before a bubble is placed.
    gold_mask = _dilate_7(warm_gold)
    gold_subject = np.zeros((height, width), dtype=np.bool_)
    for x0, y0, x1, y1, area in _components(gold_mask):
        box_w, box_h = x1 - x0, y1 - y0
        if (
            width * height * 0.0002 <= area <= width * height * 0.10
            and box_w <= width * 0.35
            and box_h <= height * 0.35
        ):
            if area >= width * height * 0.002:
                # Compact, detailed brass areas are birds or props; confidence is
                # moderate because glints and light beams also pass this test.
                grow_x, grow_y = box_w * 0.12, box_h * 0.12
                subjects.append(
                    Subject(
                        Box(
                            max(0, x0 - grow_x) / width,
                            max(0, y0 - grow_y) / height,
                            (box_w + 2 * grow_x) / width,
                            (box_h + 2 * grow_y) / height,
                        ),
                        "bird",
                        BIRD_CONFIDENCE,
                    )
                )
            margin = max(1, round(12 * width / 1280))
            gold_subject[
                max(0, y0 - margin) : min(height, y1 + margin),
                max(0, x0 - margin) : min(width, x1 + margin),
            ] = True

    # Large coherent edge components approximate figure silhouettes without
    # classifying dark pixels as people. Bounding-box fill protects the interior.
    edge_mask = edge_density >= 0.28
    silhouette = np.zeros((height, width), dtype=np.bool_)
    for x0, y0, x1, y1, area in _components(edge_mask):
        box_w, box_h = x1 - x0, y1 - y0
        bounds_area = box_w * box_h
        if (
            area >= width * height * 0.006
            and bounds_area <= width * height * 0.50
            and box_w >= width * 0.12
            and box_h >= height * 0.12
        ):
            pad_x, pad_y = round(box_w * 0.05), round(box_h * 0.05)
            silhouette[
                max(0, y0 - pad_y) : min(height, y1 + pad_y),
                max(0, x0 - pad_x) : min(width, x1 + pad_x),
            ] = True

    # Bright, chromatic connected highlights protect lanterns and sun glints.
    highlights = (gray >= 0.88) & (color_range >= 0.08)
    highlight_mask = _dilate_7(highlights)
    highlight_subject = np.zeros((height, width), dtype=np.bool_)
    for x0, y0, x1, y1, area in _components(highlight_mask):
        if width * height * 0.0001 <= area <= width * height * 0.03:
            highlight_subject[y0:y1, x0:x1] = True
    subject = gold_subject | silhouette | highlight_subject
    subject_integral = np.pad(subject.astype(np.int32), ((1, 0), (1, 0)))
    subject_integral = subject_integral.cumsum(0).cumsum(1)
    gold_integral = np.pad(gold_subject.astype(np.int32), ((1, 0), (1, 0)))
    gold_integral = gold_integral.cumsum(0).cumsum(1)
    gold_pixel_integral = np.pad(gold_mask.astype(np.int32), ((1, 0), (1, 0)))
    gold_pixel_integral = gold_pixel_integral.cumsum(0).cumsum(1)
    return ArtSafetyMap(
        width,
        height,
        integral,
        subject_integral,
        gold_integral,
        gold_pixel_integral,
        tuple(f.box for f in faces if f.confidence >= HARD_FACE_CONFIDENCE),
        (*faces, *subjects),
        edge_integral,
    )


# Slot cost weights. Costs are dimensionless sums of area fractions (0-1) and the
# normalized edge density, so one unit is roughly "a slot entirely over detail".
COST_BUSY = 1.0
COST_EDGE = 0.5
COST_SUBJECT = 4.0
COST_GOLD = 0.25
COST_GOLD_GLOW = 0.5
COST_FACE = 3.0
COST_TOP = 8.0
COST_SIDE = 6.0
COST_AREA = 6.0
HALO = 0.02
# Pull toward the preferred position (the speaker's side of the panel for speech).
COST_PREFERRED = 0.5
# A slot that is almost entirely detail (busy fraction above this) is never lettered over,
# whatever else it scores: with every slot like that the line is withheld for review.
MAX_BUSY = 0.95
# A slot costing more than this is not calm enough to letter; the line is withheld
# with a review note rather than drawn over art.
MAX_SLOT_COST = 14.0
# A reserved-zone slot at or below this cost is taken as is. Above it the search widens
# to the whole panel margin and takes the cheapest slot anywhere inside the panel.
ZONE_COST_LIMIT = 1.0
# Cost of using the smallest permitted type instead of the requested size. Type may
# shrink when that buys a calmer slot, but never below the documented 18 pt floor.
SIZE_COST = 1.0


def slot_cost(box: Box, panel: Box, safety: ArtSafetyMap, aspect: float) -> float:
    """Continuous cost of lettering over `box` (physical page-height units)."""
    edge = 0.0
    if safety.edge_integral is not None:
        edge = (
            _page_mean(
                safety.edge_integral,
                Box(box.x / aspect, box.y, box.width / aspect, box.height),
                safety.width,
                safety.height,
            )
            / 0.15
        )
    area = max(box.width * box.height, 1e-12)
    # Subjects are scored against a slightly grown slot so a bubble hugging a face or
    # bird costs more than one with breathing room (detected boxes are never tight).
    halo = Box(box.x - HALO, box.y - HALO, box.width + 2 * HALO, box.height + 2 * HALO)
    covered = 0.0
    for subject in safety.subjects:
        page = Box(
            subject.box.x * aspect, subject.box.y, subject.box.width * aspect, subject.box.height
        )
        ox = min(halo.right, page.right) - max(halo.x, page.x)
        oy = min(halo.bottom, page.bottom) - max(halo.y, page.y)
        if ox > 0 and oy > 0:
            covered += subject.confidence * ox * oy / (halo.width * halo.height)
    top = (box.bottom - panel.y) / max(panel.height, 1e-12)
    side = min(box.x - panel.x, panel.right - box.right) / max(panel.width, 1e-12)
    return (
        COST_BUSY * safety.busy_fraction(box, aspect)
        + COST_EDGE * edge
        + COST_SUBJECT * safety.subject_fraction(halo, aspect)
        + COST_GOLD * safety.gold_fraction(halo, aspect)
        + COST_GOLD_GLOW * safety.gold_pixel_fraction(box, aspect)
        + COST_FACE * min(covered, 1.0)
        + COST_TOP * max(0.0, top)
        + COST_SIDE * max(0.0, side)
        + COST_AREA * area / max(panel.width * panel.height, 1e-12)
    )


def _overlaps_array(
    xs: np.ndarray, ys: np.ndarray, size: Box, other: Box, gap: float
) -> np.ndarray:
    """`Box(x, y, size).overlaps(other, gap)` for every (x, y), in the scalar's float order."""
    return (
        (xs < other.right + gap - EPSILON)
        & ((xs + size.width) + gap > other.x + EPSILON)
        & (ys < other.bottom + gap - EPSILON)
        & ((ys + size.height) + gap > other.y + EPSILON)
    )


def _overlaps_face_array(
    xs: np.ndarray, ys: np.ndarray, size: Box, face: Box, aspect: float, margin: float
) -> np.ndarray:
    """`ArtSafetyMap.intersects_face` against one face box for every slot origin."""
    grown = Box(face.x - margin, face.y - margin, face.width + 2 * margin, face.height + 2 * margin)
    px = xs / aspect
    return (
        (px < grown.right + 0 - EPSILON)
        & ((px + size.width / aspect) + 0 > grown.x + EPSILON)
        & (ys < grown.bottom + 0 - EPSILON)
        & ((ys + size.height) + 0 > grown.y + EPSILON)
    )


def _integral_mean_array(
    integral: np.ndarray, x0: np.ndarray, y0: np.ndarray, x1: np.ndarray, y1: np.ndarray
) -> np.ndarray:
    total = integral[y1, x1] - integral[y0, x1] - integral[y1, x0] + integral[y0, x0]
    return total / ((x1 - x0) * (y1 - y0))


def _fraction_coords(
    safety: ArtSafetyMap,
    xs: np.ndarray,
    ys: np.ndarray,
    size: Box,
    aspect: float,
    grow: float = 0.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    if grow:
        bx, by = xs - grow, ys - grow
        width, height = size.width + 2 * grow, size.height + 2 * grow
    else:
        bx, by, width, height = xs, ys, size.width, size.height
    x0 = np.minimum(np.maximum((bx / aspect * safety.width).astype(np.int64), 0), safety.width)
    x1 = np.maximum(
        x0 + 1,
        np.minimum(safety.width, np.ceil((bx + width) / aspect * safety.width).astype(np.int64)),
    )
    y0 = np.minimum(np.maximum((by * safety.height).astype(np.int64), 0), safety.height)
    y1 = np.maximum(
        y0 + 1,
        np.minimum(safety.height, np.ceil((by + height) * safety.height).astype(np.int64)),
    )
    return x0, y0, x1, y1, (x1 - x0) * (y1 - y0)


def _integral_mean_with_denom(
    integral: np.ndarray,
    x0: np.ndarray,
    y0: np.ndarray,
    x1: np.ndarray,
    y1: np.ndarray,
    denom: np.ndarray,
) -> np.ndarray:
    total = integral[y1, x1] - integral[y0, x1] - integral[y1, x0] + integral[y0, x0]
    return total / denom


def _slot_costs(
    xs: np.ndarray,
    ys: np.ndarray,
    size: Box,
    panel: Box,
    safety: ArtSafetyMap,
    aspect: float,
    *,
    busy: np.ndarray | None = None,
    base_coords: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None,
    region_subjects: Sequence[tuple[float, float, float, float, float]] | None = None,
) -> np.ndarray:
    """`slot_cost` for many slot origins of one size, with identical float results."""
    edge: np.ndarray | float = 0.0
    if safety.edge_integral is not None:
        px = xs / aspect
        ex0 = np.maximum(0, (px * safety.width).astype(np.int64))
        ey0 = np.maximum(0, (ys * safety.height).astype(np.int64))
        ex1 = np.minimum(
            safety.width, np.ceil((px + size.width / aspect) * safety.width).astype(np.int64)
        )
        ey1 = np.minimum(
            safety.height, np.ceil((ys + size.height) * safety.height).astype(np.int64)
        )
        ex1, ey1 = np.maximum(ex1, ex0 + 1), np.maximum(ey1, ey0 + 1)
        edge = _integral_mean_array(safety.edge_integral, ex0, ey0, ex1, ey1) / 0.15
    area = max(size.width * size.height, 1e-12)
    halo_x, halo_y = xs - HALO, ys - HALO
    halo_w, halo_h = size.width + 2 * HALO, size.height + 2 * HALO
    halo_right, halo_bottom = halo_x + halo_w, halo_y + halo_h
    halo_area = halo_w * halo_h
    covered: np.ndarray | float = 0.0
    if region_subjects is None:
        for subject in safety.subjects:
            sx = subject.box.x * aspect
            sy = subject.box.y
            sr = sx + subject.box.width * aspect
            sb = sy + subject.box.height
            ox = np.minimum(halo_right, sr) - np.maximum(halo_x, sx)
            oy = np.minimum(halo_bottom, sb) - np.maximum(halo_y, sy)
            covered = covered + np.where(
                (ox > 0) & (oy > 0), subject.confidence * ox * oy / halo_area, 0.0
            )
    else:
        for sx, sy, sr, sb, conf in region_subjects:
            ox = np.minimum(halo_right, sr) - np.maximum(halo_x, sx)
            oy = np.minimum(halo_bottom, sb) - np.maximum(halo_y, sy)
            covered = covered + np.where((ox > 0) & (oy > 0), conf * ox * oy / halo_area, 0.0)
    if base_coords is None:
        bx0, by0, bx1, by1, bdenom = _fraction_coords(safety, xs, ys, size, aspect)
    else:
        bx0, by0, bx1, by1, bdenom = base_coords
    if busy is None:
        busy = _integral_mean_with_denom(safety.busy_integral, bx0, by0, bx1, by1, bdenom)
    gold_glow = _integral_mean_with_denom(safety.gold_pixel_integral, bx0, by0, bx1, by1, bdenom)
    hx0, hy0, hx1, hy1, hdenom = _fraction_coords(safety, xs, ys, size, aspect, HALO)
    subject_frac = _integral_mean_with_denom(safety.subject_integral, hx0, hy0, hx1, hy1, hdenom)
    gold_frac = _integral_mean_with_denom(safety.gold_integral, hx0, hy0, hx1, hy1, hdenom)
    bottom = ys + size.height
    right = xs + size.width
    top = (bottom - panel.y) / max(panel.height, 1e-12)
    side = np.minimum(xs - panel.x, panel.right - right) / max(panel.width, 1e-12)
    return (
        COST_BUSY * busy
        + COST_EDGE * edge
        + COST_SUBJECT * subject_frac
        + COST_GOLD * gold_frac
        + COST_GOLD_GLOW * gold_glow
        + COST_FACE * np.minimum(covered, 1.0)
        + COST_TOP * np.maximum(0.0, top)
        + COST_SIDE * np.maximum(0.0, side)
        + COST_AREA * area / max(panel.width * panel.height, 1e-12)
    )


_EMPTY_F64 = np.empty(0, dtype=np.float64)
_EMPTY_SCORED = (_EMPTY_F64, _EMPTY_F64, _EMPTY_F64)
_WIDE_INSET = 0.004


def _score_regions(
    size: Box,
    regions: Sequence[Box],
    edge: str | None,
    limit: float,
    safety: ArtSafetyMap,
    aspect: float,
    panel: Box | None,
    subjects_page: Sequence[tuple[float, float, float, float, float]],
    face_boxes: Sequence[Box],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Build and score all art-valid slots (<= limit) for `regions`, independent of blockers."""
    step_x = max(size.width * 0.16, aspect / safety.width * 8)
    step_y = max(size.height * 0.16, 8 / safety.height)
    area = max(size.width * size.height, 1e-12)
    found_x: list[np.ndarray] = []
    found_y: list[np.ndarray] = []
    found_costs: list[np.ndarray] = []
    for region in regions:
        if region.width < size.width or region.height < size.height:
            continue
        y = region.bottom - size.height if edge == "bottom" else region.y
        cost_panel = panel or region
        # Top cost increases with y, area cost is fixed, and all other terms
        # are nonnegative. Reject the whole region before building its grid.
        top = max(0.0, (y + size.height - cost_panel.y) / max(cost_panel.height, 1e-12))
        area_cost = COST_AREA * area / max(cost_panel.width * cost_panel.height, 1e-12)
        if COST_TOP * top + area_cost > limit:
            continue
        ys: list[float] = []
        while y <= region.bottom - size.height + 1e-9:
            ys.append(y)
            y += step_y
        xs: list[float] = []
        x = region.x
        while x <= region.right - size.width + 1e-9:
            xs.append(x)
            x += step_x
        # The grid always includes the right-aligned slot, so both sides of a
        # region are equally reachable.
        xs.append(region.right - size.width)
        if not ys:
            continue
        # Row-major grid, evaluated in one numpy pass with the same float operations
        # (and order) the scalar rules use, so every slot and cost is bit-identical.
        grid_y = np.repeat(np.asarray(ys, dtype=np.float64), len(xs))
        grid_x = np.tile(np.asarray(xs, dtype=np.float64), len(ys))
        keep = np.ones(grid_x.shape, dtype=np.bool_)
        for face in face_boxes:
            keep &= ~_overlaps_face_array(grid_x, grid_y, size, face, aspect, HARD_MARGIN)
        bx0, by0, bx1, by1, bdenom = _fraction_coords(safety, grid_x, grid_y, size, aspect)
        busy = _integral_mean_with_denom(safety.busy_integral, bx0, by0, bx1, by1, bdenom)
        keep &= busy <= MAX_BUSY
        index = np.flatnonzero(keep)
        if not index.size:
            continue
        rx0, ry0 = region.x - HALO - 1e-6, region.y - HALO - 1e-6
        rx1, ry1 = region.right + HALO + 1e-6, region.bottom + HALO + 1e-6
        region_subjects = [
            s for s in subjects_page if s[2] > rx0 and s[0] < rx1 and s[3] > ry0 and s[1] < ry1
        ]
        costs = _slot_costs(
            grid_x[index],
            grid_y[index],
            size,
            cost_panel,
            safety,
            aspect,
            busy=busy[index],
            base_coords=(bx0[index], by0[index], bx1[index], by1[index], bdenom[index]),
            region_subjects=region_subjects,
        )
        within = np.flatnonzero(costs <= limit)
        if within.size:
            sel = index[within]
            found_x.append(grid_x[sel])
            found_y.append(grid_y[sel])
            found_costs.append(costs[within])
    if not found_costs:
        return _EMPTY_SCORED
    if len(found_costs) == 1:
        return found_x[0], found_y[0], found_costs[0]
    return np.concatenate(found_x), np.concatenate(found_y), np.concatenate(found_costs)


def _pick_best_slot(
    scored: tuple[np.ndarray, np.ndarray, np.ndarray],
    size: Box,
    occupied: Sequence[Box],
    gap: float,
    floor: tuple[float, float],
    preferred: Box,
) -> tuple[float, Box] | None:
    """Filter pre-scored slots by `floor` and `occupied`, then pick the exact scalar minimum."""
    all_x, all_y, all_costs = scored
    if not all_costs.size:
        return None
    if occupied or floor != (-math.inf, -math.inf):
        if floor != (-math.inf, -math.inf):
            keep = (all_y > floor[0]) | ((all_y == floor[0]) & (all_x >= floor[1]))
        else:
            keep = np.ones(all_x.shape, dtype=np.bool_)
        for b in occupied:
            keep &= ~_overlaps_array(all_x, all_y, size, b, gap)
        index = np.flatnonzero(keep)
        if not index.size:
            return None
        all_x = all_x[index]
        all_y = all_y[index]
        all_costs = all_costs[index]
    # np.hypot may differ from math.hypot in the last bit, so numpy only shortlists
    # the slots whose pull-adjusted cost could round to the minimum; the pick itself
    # is made with the scalar key, in grid order, exactly as before.
    approx = all_costs + COST_PREFERRED * np.hypot(all_x - preferred.x, all_y - preferred.y)
    shortlist = np.flatnonzero(approx <= approx.min() + 2e-6)
    best = min(
        (
            (
                round(
                    float(all_costs[i])
                    + COST_PREFERRED
                    * math.hypot(float(all_x[i]) - preferred.x, float(all_y[i]) - preferred.y),
                    6,
                ),
                float(all_y[i]),
                float(all_x[i]),
                i,
            )
            for i in shortlist
        ),
        key=lambda o: o[:3],
    )
    i = best[3]
    return float(all_costs[i]), Box(float(all_x[i]), float(all_y[i]), size.width, size.height)


class CalmArtSearch:
    """Per-panel calm-slot index caching art-only grid scoring across bubble placements.

    Art costs depend only on `(size.width, size.height, edge)` and the panel's static art map,
    not on previously placed bubbles (`occupied`) or pull targets (`preferred`). Caching the
    scored slot arrays lets `arrange` permutations and fallbacks reuse them with bit-identical
    results.
    """

    def __init__(
        self,
        zones: Sequence[Box],
        safety: ArtSafetyMap,
        aspect: float,
        panel: Box | None,
    ) -> None:
        self._zones = tuple(zones)
        self._safety = safety
        self._aspect = aspect
        self._panel = panel
        self._wide = (
            (
                Box(
                    panel.x + _WIDE_INSET,
                    panel.y + _WIDE_INSET,
                    panel.width - 2 * _WIDE_INSET,
                    panel.height - 2 * _WIDE_INSET,
                ),
            )
            if panel is not None
            else ()
        )
        subjects_page = [
            (
                s.box.x * aspect,
                s.box.y,
                s.box.x * aspect + s.box.width * aspect,
                s.box.y + s.box.height,
                s.confidence,
            )
            for s in safety.subjects
        ]
        bounds_regions = (*self._zones, *self._wide)
        if bounds_regions:
            bx0 = min(r.x for r in bounds_regions)
            by0 = min(r.y for r in bounds_regions)
            bx1 = max(r.right for r in bounds_regions)
            by1 = max(r.bottom for r in bounds_regions)
            px0, py0 = bx0 - HALO - 1e-6, by0 - HALO - 1e-6
            px1, py1 = bx1 + HALO + 1e-6, by1 + HALO + 1e-6
            self._subjects_page = tuple(
                s for s in subjects_page if s[2] > px0 and s[0] < px1 and s[3] > py0 and s[1] < py1
            )
            fx0 = (bx0 / aspect) - HARD_MARGIN - 1e-6
            fy0 = by0 - HARD_MARGIN - 1e-6
            fx1 = (bx1 / aspect) + HARD_MARGIN + 1e-6
            fy1 = by1 + HARD_MARGIN + 1e-6
            self._face_boxes = tuple(
                f
                for f in safety.face_boxes
                if f.right > fx0 and f.x < fx1 and f.bottom > fy0 and f.y < fy1
            )
        else:
            self._subjects_page = tuple(subjects_page)
            self._face_boxes = safety.face_boxes
        self._zone_cache: dict[
            tuple[float, float, str | None], tuple[np.ndarray, np.ndarray, np.ndarray]
        ] = {}
        self._wide_cache: dict[
            tuple[float, float, str | None], tuple[np.ndarray, np.ndarray, np.ndarray]
        ] = {}

    def _zone_slots(self, size: Box, edge: str | None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if not self._zones:
            return _EMPTY_SCORED
        key = (size.width, size.height, edge)
        scored = self._zone_cache.get(key)
        if scored is None:
            scored = _score_regions(
                size,
                self._zones,
                edge,
                ZONE_COST_LIMIT,
                self._safety,
                self._aspect,
                self._panel,
                self._subjects_page,
                self._face_boxes,
            )
            self._zone_cache[key] = scored
        return scored

    def _wide_slots(self, size: Box, edge: str | None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if not self._wide:
            return _EMPTY_SCORED
        key = (size.width, size.height, edge)
        scored = self._wide_cache.get(key)
        if scored is None:
            scored = _score_regions(
                size,
                self._wide,
                edge,
                MAX_SLOT_COST,
                self._safety,
                self._aspect,
                self._panel,
                self._subjects_page,
                self._face_boxes,
            )
            self._wide_cache[key] = scored
        return scored

    def place(
        self,
        size: Box,
        occupied: Sequence[Box],
        gap: float,
        edge: str | None,
        floor: tuple[float, float],
        preferred: Box,
        *,
        search_zones: bool = True,
    ) -> tuple[Box | None, float]:
        found = (
            _pick_best_slot(self._zone_slots(size, edge), size, occupied, gap, floor, preferred)
            if search_zones
            else None
        )
        if found is None and self._wide:
            found = _pick_best_slot(
                self._wide_slots(size, edge), size, occupied, gap, floor, preferred
            )
        return (found[1], found[0]) if found else (None, math.inf)


def place_in_calm_art(
    size: Box,
    zones: list[Box],
    occupied: list[Box],
    gap: float,
    edge: str | None,
    floor: tuple[float, float],
    preferred: Box,
    safety: ArtSafetyMap,
    aspect: float,
    panel: Box | None = None,
) -> tuple[Box | None, float]:
    """Pick the minimum-cost slot, preferring the reserved zones over the panel margin.

    Hard rules never bend: no overlap with a confident face, another bubble, or the
    panel edge. Everything else is a continuous cost (see `slot_cost`). The reserved
    zones are searched first; only when none is calm enough does the search widen to
    the rest of the panel. `None` means withhold the line for review.
    """
    return CalmArtSearch(zones, safety, aspect, panel).place(
        size, occupied, gap, edge, floor, preferred
    )
