"""The vectorized calm-slot search must pick exactly what the scalar rules pick.

`place_in_calm_art` scores a grid of candidate slots in one numpy pass. This module keeps the
original one-candidate-at-a-time search as an oracle (built only from the still-public scalar
rules `Box.overlaps`, `ArtSafetyMap.intersects_face`, `busy_fraction` and `slot_cost`) and
asserts identical boxes and bit-identical costs over many random pages.
"""

import math
import random

import numpy as np
import pytest

from app.services.lettering import art_safety
from app.services.lettering.art_safety import (
    COST_PREFERRED,
    HARD_MARGIN,
    MAX_BUSY,
    MAX_SLOT_COST,
    ZONE_COST_LIMIT,
    ArtSafetyMap,
    Subject,
    _integral,
    place_in_calm_art,
    slot_cost,
)
from app.services.lettering.geometry import Box
from app.services.lettering.typography import shape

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
