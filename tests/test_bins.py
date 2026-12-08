import itertools

import manifold3d as mf
import pytest

from gridflock import bins as B
from gridflock.printers import get_printer

COMBOS = list(itertools.product([1, 2, 3], [1, 2], [2, 3, 6], [False, True], [False, True], [False, True]))


@pytest.mark.parametrize("w,d,u,label,scoop,lip", COMBOS)
def test_bin_is_one_valid_solid_of_spec_size(w, d, u, label, scoop, lip):
    s = B.BinSpec(w, d, u, label, scoop, lip)
    m = B.build_bin(s)
    assert m.status() == mf.Error.NoError
    assert len(m.decompose()) == 1
    b = m.bounding_box()
    assert b[3] - b[0] == pytest.approx(w * 42 - 0.5, abs=1e-3)
    assert b[4] - b[1] == pytest.approx(d * 42 - 0.5, abs=1e-3)
    assert b[2] == pytest.approx(0, abs=1e-6)
    assert b[5] == pytest.approx(s.total_height, abs=0.6)   # lip top is truncated by up to 0.5


@pytest.mark.parametrize("base", ["ribbed", "solid"])
def test_floor_is_flat(base):
    """Just above the floor the inside is one clean region: no foot pockets show through."""
    s = B.BinSpec(3, 2, 3, label=False, scoop=False, base=base)
    m = B.build_bin(s)
    inside = m.slice(B.FLOOR_TOP + 0.05)
    W, D = s.size
    # the slice is only the wall ring: its area is the outline minus the inner pocket
    outer = mf.CrossSection([B.rounded_rect(W, D, B.OUTER_R)]).area()
    inner = mf.CrossSection([B.rounded_rect(W - 2 * B.WALL, D - 2 * B.WALL, B.OUTER_R - B.WALL)]).area()
    assert inside.area() == pytest.approx(outer - inner, rel=1e-3)
    below = m.slice(B.FLOOR_TOP - 0.05)       # the floor slab itself is solid across
    assert below.area() == pytest.approx(outer, rel=1e-3)


def test_ribbed_base_is_lighter():
    s = B.BinSpec(2, 2, 4, True, True, base="ribbed")
    assert B.BinSpec().base == "solid"      # default: hollow feet lifted off the bed
    assert B.build_bin(s).volume() < 0.7 * B.build_bin(B.BinSpec(2, 2, 4, True, True, base="solid")).volume()


def test_max_units():
    assert B.max_units(65) == 9          # 63 mm + 1.5 clearance
    assert B.max_units(64.5) == 9
    assert B.max_units(64.4) == 8
    assert B.max_units(65, lip=True) == 8


@pytest.mark.parametrize("w,d,free,expect", [
    (6, 6, (256, 256), ([6], [6])),
    (7, 3, (256, 256), ([4, 3], [3])),
    (12, 12, (180, 180), ([4, 4, 4], [4, 4, 4])),
    (5, 2, (180, 180), ([3, 2], [2])),
])
def test_split_is_even_and_minimal(w, d, free, expect):
    assert B.plan_split(B.BinSpec(w, d, 3), free) == expect


def test_split_pieces_tile_the_bin_and_fit():
    s = B.BinSpec(8, 5, 3, True, True)
    free = (180, 180)
    pieces = B.split_bin(s, free)
    W, D = s.size
    area = 0.0
    for p in pieces:
        w, d, _ = p.size
        assert (w <= free[0] - 4 and d <= free[1] - 4) or (d <= free[0] - 4 and w <= free[1] - 4)
        area += p.cells[0] * p.cells[1]
        b = p.bbox    # each piece sits on its own cells of the whole bin's grid
        assert b[0] == pytest.approx(-s.w * 21 + p.origin_cell[0] * 42 + 0.25, abs=1e-3)
    assert area == s.w * s.d
    assert pieces[0].manifold.volume() > 0
    # no two pieces overlap
    for a, b in itertools.combinations(pieces, 2):
        assert (a.manifold ^ b.manifold).volume() < 1e-6


def test_clips_grip_the_seam_walls_only():
    s = B.BinSpec(7, 3, 4, True, True)
    pieces = B.split_bin(s, (256, 256))
    poses = B.seam_clips(s, pieces)
    assert len(poses) == 2
    whole = B._union([p.manifold for p in pieces])
    clips = B._union([B.clip_in_place(s, q) for q in poses])
    # only the snap nubs press into the walls
    assert 0 < (whole ^ clips).volume() < 5.0
    assert B.seam_clips(s, pieces[:1]) == []


@pytest.mark.parametrize("pid", ["p2s", "a1-mini", "x1-carbon"])
def test_plan_bins_fits_the_bed(pid):
    pr = get_printer(pid)
    bp = B.plan_bins(B.BinSpec(7, 3, 4, True, True), 2, pr)
    fx, fy, fw, fd = B.free_rect(pr)
    for pl in bp.placements:
        b = B.placed_manifold(bp, pl).bounding_box()
        assert b[0] >= fx - 1e-6 and b[1] >= fy - 1e-6
        assert b[3] <= fx + fw + 1e-6 and b[4] <= fy + fd + 1e-6
    for plate in range(bp.n_plates):
        on = [B.placed_manifold(bp, p) for p in bp.placements if p[3] == plate]
        for a, b in itertools.combinations(on, 2):
            ba, bb = a.bounding_box(), b.bounding_box()
            assert ba[3] <= bb[0] or bb[3] <= ba[0] or ba[4] <= bb[1] or bb[4] <= ba[1]


@pytest.mark.parametrize("u", [2, 3, 4])
def test_clips_clear_label_and_scoop_on_depth_seams(u):
    s = B.BinSpec(8, 8, u, True, True)
    pieces = B.split_bin(s, (256, 256))
    poses = B.seam_clips(s, pieces)
    whole = B._union([p.manifold for p in pieces])
    clips = B._union([B.clip_in_place(s, q) for q in poses])
    assert len(poses) == 8
    assert (whole ^ clips).volume() < 2.0 * len(poses)      # snap nubs only (~1.35 mm3 each)
    assert sum(p.manifold.volume() for p in pieces) > 0


@pytest.mark.parametrize("u", [2, 4])
def test_lip_takes_a_bin_foot(u):
    """A 1x1 bin set on top of a lip bin sits in the lip without touching it."""
    lower = B.build_bin(B.BinSpec(1, 1, u, label=False, lip=True))
    upper = B.build_bin(B.BinSpec(1, 1, 2, label=False)).translate((0, 0, u * 7.0))
    assert (lower ^ upper).volume() < 1e-3
    # and it is located: shifted 0.5 mm sideways it collides
    assert (lower ^ upper.translate((0.5, 0, 0))).volume() > 0.1


def test_compartments():
    s = B.BinSpec(3, 2, 3, label=False, cols=3, rows=3)
    m = B.build_bin(s)
    assert m.status() == mf.Error.NoError and len(m.decompose()) == 1
    # just above the floor: 9 separate openings
    holes = m.slice(B.FLOOR_TOP + 1.0).decompose()
    assert len(holes) == 1     # one connected wall + divider web
    assert m.volume() > B.build_bin(B.BinSpec(3, 2, 3, label=False)).volume()
    with pytest.raises(ValueError):
        B.BinSpec(1, 1, 3, cols=5)
    pieces = B.split_bin(B.BinSpec(8, 2, 3, cols=8), (256, 256))
    assert [p.cells[0] for p in pieces] == [4, 4]
