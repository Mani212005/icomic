"""The vectorized calm-slot search must pick exactly what the scalar rules pick.

`place_in_calm_art` scores a grid of candidate slots in one numpy pass. This module keeps the
original one-candidate-at-a-time search as an oracle (built only from the still-public scalar
rules `Box.overlaps`, `ArtSafetyMap.intersects_face`, `busy_fraction` and `slot_cost`) and
asserts identical boxes and bit-identical costs over many random pages.
"""

import json
import math
import random
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageFilter

from app.gen.models import LetteringDocument
from app.services import lettering
from app.services.lettering import art_safety, layout_bytes, layout_page
from app.services.lettering.art_safety import (
    COST_PREFERRED,
    HARD_MARGIN,
    MAX_BUSY,
    MAX_SLOT_COST,
    ZONE_COST_LIMIT,
    ArtSafetyMap,
    CalmArtSearch,
    Subject,
    _components,
    _dilate_7,
    _integral,
    place_in_calm_art,
    slot_cost,
)
from app.services.lettering.geometry import Box
from app.services.lettering.typography import select_font, shape

ASPECT = 2 / 3


def scalar_place_in_calm_art(
    size, zones, occupied, gap, edge, floor, preferred, safety, aspect, panel=None
):
    step_x = max(size.width * 0.16, aspect / safety.width * 8)
    step_y = max(size.height * 0.16, 8 / safety.height)
    inset = 0.004

    def search(regions, limit):
        options = []
        for region in regions:
            if region.width < size.width or region.height < size.height:
                continue
            y = region.y
            if edge == "bottom":
                y = region.bottom - size.height
            while y <= region.bottom - size.height + 1e-9:
                xs = []
                x = region.x
                while x <= region.right - size.width + 1e-9:
                    xs.append(x)
                    x += step_x
                xs.append(region.right - size.width)
                for x in xs:
                    candidate = Box(x, y, size.width, size.height)
                    if (
                        (y, x) >= floor
                        and not any(candidate.overlaps(b, gap) for b in occupied)
                        and not safety.intersects_face(candidate, aspect, margin=HARD_MARGIN)
                        and safety.busy_fraction(candidate, aspect) <= MAX_BUSY
                    ):
                        cost = slot_cost(candidate, panel or region, safety, aspect)
                        if cost <= limit:
                            options.append((cost, y, x, candidate))
                y += step_y
        if not options:
            return None
        cost, _, _, box = min(
            options,
            key=lambda o: (
                round(
                    o[0] + COST_PREFERRED * math.hypot(o[3].x - preferred.x, o[3].y - preferred.y),
                    6,
                ),
                o[1],
                o[2],
            ),
        )
        return cost, box

    found = search(zones, ZONE_COST_LIMIT)
    if found is None and panel is not None:
        wide = Box(
            panel.x + inset, panel.y + inset, panel.width - 2 * inset, panel.height - 2 * inset
        )
        found = search([wide], MAX_SLOT_COST)
    return (found[1], found[0]) if found else (None, math.inf)


def _random_map(rng: random.Random, with_edge: bool) -> ArtSafetyMap:
    width, height = rng.choice([(48, 72), (64, 96), (120, 180)])
    nprng = np.random.default_rng(rng.randrange(2**32))

    def blobs(density: float) -> np.ndarray:
        raw = nprng.random((height, width))
        return (raw < density).astype(np.float64)

    def box() -> Box:
        w, h = rng.uniform(0.04, 0.4), rng.uniform(0.03, 0.3)
        return Box(rng.uniform(0, 1 - w), rng.uniform(0, 1 - h), w, h)

    subjects = tuple(
        Subject(box(), rng.choice(["face", "hand", "bird", "object"]), rng.uniform(0.05, 1.0))
        for _ in range(rng.randint(0, 4))
    )
    faces = tuple(box() for _ in range(rng.randint(0, 2)))
    return ArtSafetyMap(
        width,
        height,
        _integral(blobs(rng.uniform(0.0, 0.5))),
        _integral(blobs(rng.uniform(0.0, 0.3))),
        _integral(blobs(rng.uniform(0.0, 0.3))),
        _integral(blobs(rng.uniform(0.0, 0.3))),
        faces,
        subjects,
        _integral(blobs(rng.uniform(0.0, 0.4))) if with_edge else None,
    )


@pytest.mark.parametrize("seed", range(60))
def test_vectorized_search_matches_the_scalar_rules_exactly(seed):
    rng = random.Random(seed)
    safety = _random_map(rng, with_edge=seed % 5 != 0)
    aspect = rng.choice([ASPECT, 0.75, 1.0])
    panel = Box(
        rng.uniform(0.0, 0.05) * aspect,
        rng.uniform(0.0, 0.05),
        rng.uniform(0.5, 0.95) * aspect,
        rng.uniform(0.4, 0.95),
    )
    zones = [
        Box(
            panel.x + rng.uniform(0, 0.02),
            panel.y + rng.uniform(0, 0.4) * panel.height,
            rng.uniform(0.3, 1.0) * panel.width,
            rng.uniform(0.05, 0.3) * panel.height,
        )
        for _ in range(rng.randint(0, 2))
    ]
    size = Box(0, 0, rng.uniform(0.05, 0.25), rng.uniform(0.03, 0.12))
    occupied = [
        Box(
            panel.x + rng.uniform(0, 0.8) * panel.width,
            panel.y + rng.uniform(0, 0.8) * panel.height,
            rng.uniform(0.05, 0.3),
            rng.uniform(0.03, 0.15),
        )
        for _ in range(rng.randint(0, 3))
    ]
    preferred = Box(
        panel.x + rng.uniform(0, 1) * panel.width,
        panel.y + rng.uniform(0, 1) * panel.height,
        0.1,
        0.05,
    )
    edge = rng.choice([None, "bottom"])
    floor = rng.choice([(-math.inf, -math.inf), (-9, -9), (panel.y + 0.1, panel.x)])
    gap = rng.choice([0.0, 0.012])
    use_panel = None if seed % 7 == 0 else panel

    args = (size, zones, occupied, gap, edge, floor, preferred, safety, aspect, use_panel)
    assert place_in_calm_art(*args) == scalar_place_in_calm_art(*args)


def test_search_finds_a_slot_on_a_calm_page_and_withholds_on_solid_detail():
    rng = random.Random(1)
    calm = _random_map(rng, with_edge=True)
    calm = ArtSafetyMap(
        calm.width,
        calm.height,
        np.zeros_like(calm.busy_integral),
        np.zeros_like(calm.busy_integral),
        np.zeros_like(calm.busy_integral),
        np.zeros_like(calm.busy_integral),
        (),
        (),
        np.zeros_like(calm.busy_integral),
    )
    solid = ArtSafetyMap(
        calm.width,
        calm.height,
        _integral(np.ones((calm.height, calm.width))),
        calm.subject_integral,
        calm.gold_integral,
        calm.gold_pixel_integral,
        (),
        (),
        calm.edge_integral,
    )
    panel = Box(0.02, 0.02, 0.6, 0.9)
    zone = Box(0.03, 0.05, 0.5, 0.2)
    size = Box(0, 0, 0.18, 0.08)
    args = ([zone], [], 0.012, None, (-9, -9), zone)
    found, cost = place_in_calm_art(size, *args, calm, ASPECT, panel)
    assert found is not None and cost < math.inf
    assert place_in_calm_art(size, *args, solid, ASPECT, panel) == (None, math.inf)
    assert scalar_place_in_calm_art(size, *args, solid, ASPECT, panel) == (None, math.inf)


def test_shape_cache_returns_equal_immutable_runs():
    first = shape("Hello there, friend!", "comic-neue-v1", 0.03)
    second = shape("Hello there, friend!", "comic-neue-v1", 0.03)
    assert first == second
    assert first is second
    with pytest.raises(AttributeError):
        first.width = 0.0  # frozen: a shared cached run can never be mutated by a caller


def test_module_still_exports_the_scalar_rules_the_oracle_uses():
    assert callable(art_safety.slot_cost)


def _scalar_components(mask: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    height, width = mask.shape
    seen = np.zeros(mask.shape, dtype=np.bool_)
    components = []
    for y, x in zip(*np.nonzero(mask)):
        if seen[y, x]:
            continue
        stack = [(int(y), int(x))]
        seen[y, x] = True
        min_x = max_x = int(x)
        min_y = max_y = int(y)
        area = 0
        while stack:
            cy, cx = stack.pop()
            area += 1
            min_x, max_x = min(min_x, cx), max(max_x, cx)
            min_y, max_y = min(min_y, cy), max(max_y, cy)
            for ny in range(max(0, cy - 1), min(height, cy + 2)):
                for nx in range(max(0, cx - 1), min(width, cx + 2)):
                    if mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
        components.append((min_x, min_y, max_x + 1, max_y + 1, area))
    return components


@pytest.mark.parametrize("shape_hw", [(1, 1), (3, 4), (7, 7), (15, 17), (64, 48)])
@pytest.mark.parametrize("density", [0.0, 0.05, 0.35, 1.0])
def test_dilate_7_matches_pil_max_filter_bit_for_bit(shape_hw, density):
    rng = np.random.default_rng(shape_hw[0] * 1000 + shape_hw[1] * 10 + int(density * 100))
    mask = rng.random(shape_hw) < density
    expected = (
        np.asarray(Image.fromarray(mask.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(7)))
        > 0
    )
    assert np.array_equal(_dilate_7(mask), expected)


@pytest.mark.parametrize("shape_hw", [(1, 1), (1, 10), (10, 1), (7, 7), (32, 24), (60, 45)])
@pytest.mark.parametrize("density", [0.0, 0.08, 0.35, 0.6, 1.0])
def test_components_matches_pixel_dfs_oracle_and_order(shape_hw, density):
    rng = np.random.default_rng(shape_hw[0] * 997 + shape_hw[1] * 31 + int(density * 100))
    mask = rng.random(shape_hw) < density
    assert _components(mask) == _scalar_components(mask)


def test_calm_art_search_reuses_scored_grid_with_identical_results():
    rng = random.Random(7)
    safety = _random_map(rng, with_edge=True)
    panel = Box(0.02 * ASPECT, 0.02, 0.9 * ASPECT, 0.9)
    zones = [
        Box(panel.x, panel.y, panel.width, panel.height * 0.28),
        Box(panel.x, panel.y + panel.height * 0.32, panel.width, panel.height * 0.2),
    ]
    search = CalmArtSearch(zones, safety, ASPECT, panel)
    sizes = [Box(0, 0, 0.14, 0.07), Box(0, 0, 0.22, 0.10)]
    for size in sizes:
        for edge in (None, "bottom"):
            for occupied in (
                [],
                [Box(panel.x + 0.01, panel.y + 0.01, 0.12, 0.06)],
                [
                    Box(panel.x + 0.01, panel.y + 0.01, 0.12, 0.06),
                    Box(panel.x + 0.2, panel.y + 0.02, 0.14, 0.08),
                ],
            ):
                preferred = Box(
                    panel.x + rng.uniform(0, 0.6) * panel.width,
                    panel.y + rng.uniform(0, 0.6) * panel.height,
                    size.width,
                    size.height,
                )
                floor = rng.choice([(-math.inf, -math.inf), (panel.y + 0.05, panel.x)])
                assert search.place(
                    size, occupied, 0.012, edge, floor, preferred
                ) == scalar_place_in_calm_art(
                    size, zones, occupied, 0.012, edge, floor, preferred, safety, ASPECT, panel
                )
                assert search.place(
                    size, occupied, 0.012, edge, floor, preferred, search_zones=False
                ) == scalar_place_in_calm_art(
                    size, [], occupied, 0.012, edge, floor, preferred, safety, ASPECT, panel
                )


@pytest.mark.parametrize(
    ("edge", "zone", "scores_grid"),
    [
        (None, Box(0, 5 / 128, 1, 1 / 16), True),
        (None, Box(0, 6 / 128, 1, 1 / 16), False),
        ("bottom", Box(0, 0, 1, 14 / 128), False),
    ],
)
def test_reserved_zone_skips_grid_only_above_cost_limit(monkeypatch, edge, zone, scores_grid):
    safety = art_safety._flat_map()
    size = Box(0, 0, 1 / 2, 1 / 16)
    panel = Box(0, 0, 1, 1)
    floor = (-math.inf, -math.inf)
    preferred = Box(0, zone.y, size.width, size.height)
    calls = []
    score = art_safety._slot_costs

    def record_score(*args, **kwargs):
        calls.append(args)
        return score(*args, **kwargs)

    monkeypatch.setattr(art_safety, "_slot_costs", record_score)
    search = CalmArtSearch([zone], safety, 1, panel)
    x, y, costs = search._zone_slots(size, edge)
    assert bool(calls) is scores_grid
    if scores_grid:
        assert (x[0], y[0], costs[0]) == (0, zone.y, ZONE_COST_LIMIT)
    else:
        assert not costs.size
    args = (size, [zone], [], 0, edge, floor, preferred, safety, 1, panel)
    assert place_in_calm_art(*args) == scalar_place_in_calm_art(*args)


def test_select_font_cache_returns_fresh_mutable_flags():
    font_a, flags_a = select_font("Hello world!")
    flags_a.append("mutated_by_caller")
    font_b, flags_b = select_font("Hello world!")
    assert font_a == font_b == "comic-neue-v1"
    assert flags_b == []


def _four_utterance_panel_doc() -> LetteringDocument:
    fixtures = Path(__file__).parents[1] / "fixtures/lettering"
    doc = json.loads((fixtures / "multiple-speakers.input.json").read_bytes())
    panel = doc["panels"][0]
    u0, u1 = panel["utterances"][0], panel["utterances"][1]
    u2 = json.loads(json.dumps(u0))
    u2.update(
        utterance_id="u-3",
        order=2,
        text="Wait until the signal flashes from the harbor tower!",
    )
    u3 = json.loads(json.dumps(u1))
    u3.update(
        utterance_id="u-4",
        order=3,
        kind="caption",
        text="Meanwhile, beneath the lantern-lit bridge...",
    )
    panel["utterances"] = [u0, u1, u2, u3]
    panel["rect"] = {"x": 0.05, "y": 0.05, "width": 0.9, "height": 0.45}
    panel["reserved_zones"] = [{"x": 0.06, "y": 0.06, "width": 0.88, "height": 0.25}]
    doc["panels"] = [panel]
    return LetteringDocument.model_validate(doc)


def test_layout_page_cached_search_matches_uncached_scalar_search_bit_for_bit(monkeypatch):
    """Cached per-panel search and permutation memoization must be byte-identical to uncached runs."""
    fixtures = Path(__file__).parents[1] / "fixtures/lettering"
    live3_raw = json.loads((fixtures / "live-3/lettering-01.json").read_bytes())
    live3_doc = LetteringDocument.model_validate(live3_raw.get("input", live3_raw))
    live3_art = (fixtures / "live-3/finished-art-01.jpg").read_bytes()

    corpus_data = json.loads((fixtures / "corpus/live-2.json").read_bytes())
    corpus_doc = LetteringDocument.model_validate(corpus_data["document"])
    corpus_art = (fixtures / "corpus/live-2.jpg").read_bytes()
    corpus_subjects = [
        Subject(Box(*item["rect"]), item["kind"], item["confidence"], item["character"])
        for item in corpus_data["subjects"]
    ]

    devanagari_doc = LetteringDocument.model_validate(
        json.loads((fixtures / "unicode-devanagari.input.json").read_bytes())
    )
    four_utt_doc = _four_utterance_panel_doc()

    cases = [
        ("four-utt-noart", four_utt_doc, None, None),
        ("four-utt-art", four_utt_doc, live3_art, None),
        ("live3-noart", live3_doc, None, None),
        ("live3-art", live3_doc, live3_art, None),
        ("corpus-live2-subjects", corpus_doc, corpus_art, corpus_subjects),
        ("devanagari-noart", devanagari_doc, None, None),
    ]

    optimized = {
        name: layout_bytes(layout_page(doc, art_image=art, subjects=subs))
        for name, doc, art, subs in cases
    }

    class _UncachedSearch:
        def __init__(self, zones, safety, aspect, panel):
            self._zones = list(zones)
            self._safety = safety
            self._aspect = aspect
            self._panel = panel

        def place(
            self,
            size,
            occupied,
            gap,
            edge,
            floor,
            preferred,
            *,
            search_zones=True,
        ):
            return place_in_calm_art(
                size,
                self._zones if search_zones else [],
                list(occupied),
                gap,
                edge,
                floor,
                preferred,
                self._safety,
                self._aspect,
                self._panel,
            )

    monkeypatch.setattr(lettering, "CalmArtSearch", _UncachedSearch)
    for name, doc, art, subs in cases:
        uncached = layout_bytes(layout_page(doc, art_image=art, subjects=subs))
        assert optimized[name] == uncached, name

    # Verify every document end-to-end against the scalar oracle.
    class _ScalarSearch(_UncachedSearch):
        def place(self, size, occupied, gap, edge, floor, preferred, *, search_zones=True):
            return scalar_place_in_calm_art(
                size,
                self._zones if search_zones else [],
                list(occupied),
                gap,
                edge,
                floor,
                preferred,
                self._safety,
                self._aspect,
                self._panel,
            )

    monkeypatch.setattr(lettering, "CalmArtSearch", _ScalarSearch)
    assert optimized["live3-art"] == layout_bytes(layout_page(live3_doc, art_image=live3_art))
    for name, doc, art, subs in cases:
        if name != "live3-art":
            assert optimized[name] == layout_bytes(
                layout_page(doc, art_image=art, subjects=subs)
            ), name
