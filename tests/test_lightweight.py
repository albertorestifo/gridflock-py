"""Lightweight styles: defaults stay upstream, volume, bin fit, flipped printability, flipped stacking.

    uv run pytest tests/test_lightweight.py
    uv run python tests/test_lightweight.py      # prints the per-style report

Bin foot: Gridfinity spec, 41.5 mm, profile 0.8 (45°) / 1.8 vertical / 2.15 (45°), 4.75 tall,
standing on the drawer floor (z = 0) like the plate.
"""
import math
import sys
from functools import lru_cache
from pathlib import Path

import manifold3d as mf
import numpy as np
import pytest
import shapely
from shapely.geometry import Polygon
from shapely.ops import unary_union

import gridflock as g
from gridflock import lightweight as lw
from gridflock.planning import cumulate

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "parity"))
from cases import params as case_params  # noqa: E402

BASE = {"connector_intersection_puzzle": False, "numbering": False}
SIX = {**BASE, "plate_size": [252, 252], "bed_size": [256, 256]}           # one 6x6 segment, no padding
PADDED = {**BASE, "plate_size": [190, 150], "bed_size": [256, 256], "filler_x": 0, "filler_y": 0}  # wide padding
DOD = case_params("dod")
SPLIT = {**BASE, "plate_size": [252, 504], "bed_size": [256, 256]}   # two 6x6 segments, no padding, one seam

STYLES = {
    "standard": {},
    "hollow": {"hollow": True},
    "hollow_skin": {"hollow": True, "hollow_bottom_skin": 0.4},
    "lowpro": {"plate_top": 3.0, "remove_bottom_lip": True, "open_frame_padding": True},
    "lowpro_hollow": {"plate_top": 3.0, "hollow": True, "hollow_bottom_skin": 0.4, "hollow_padding": 1},
    "lattice": {"lightweight_style": lw.STYLE_LATTICE},
}
LAYER = 0.2
OVERHANG_DEG = 47  # stacking spec threshold: chamfers are exactly 45°


def P(cfg, style):
    return g.Params.from_dict({**cfg, **STYLES[style]})


@lru_cache(maxsize=None)
def segments(cfg_name, style):
    cfg = {"six": SIX, "padded": PADDED, "dod": DOD, "split": SPLIT}[cfg_name]
    p = P(cfg, style)
    return p, [(d, g.build_segment(d, p)) for d in g.plan(p)]


# ---------------------------------------------------------------------------- bin foot / fit
def _rr(half, r):
    return mf.CrossSection.square([2 * (half - r)] * 2, center=True).offset(r, mf.JoinType.Round, circular_segments=64)


@lru_cache(maxsize=1)
def bin_foot():
    def slab(o, z0, z1):  # foot outline: 41.5 square r 3.75 at the top, inset by o
        return mf.Manifold.extrude(_rr(20.75 - o, 3.75 - o), z1 - z0).translate([0, 0, z0])

    def frustum(o0, z0, o1, z1):
        return mf.Manifold.hull(mf.Manifold.compose([slab(o0, z0, z0 + 1e-3), slab(o1, z1 - 1e-3, z1)]))
    return mf.Manifold.batch_boolean([frustum(2.95, 0, 2.15, 0.8), slab(2.15, 0.8 - 1e-3, 2.6),
                                      frustum(2.15, 2.6 - 1e-3, 0, 4.75), slab(0, 4.75 - 1e-3, 10)],
                                     mf.OpType.Add)


def cells(desc):
    """(ix, iy) -> (centre, dim) for the full 1x1 cells of a segment, segment-local."""
    sx, sy = desc.size
    gx0, gy0 = -sx / 2 + desc.padding[g.constants.WEST], -sy / 2 + desc.padding[g.constants.SOUTH]
    cx, cy = cumulate(desc.trace[0]), cumulate(desc.trace[1])
    out = {}
    for ix, tx in enumerate(desc.trace[0]):
        for iy, ty in enumerate(desc.trace[1]):
            if tx == 1 and ty == 1:
                out[(ix, iy)] = ((gx0 + (cx[ix] + 0.5) * 42, gy0 + (cy[iy] + 0.5) * 42), (42, 42))
    return out


DIRS = {"E": (1, 0), "W": (-1, 0), "N": (0, 1), "S": (0, -1)}


def bin_fit(m, centre):
    """Per side: (play mm until first contact, contact z range, band contact length mm)."""
    cx, cy = centre
    local = m ^ mf.Manifold.cube([46, 46, 20]).translate([cx - 23, cy - 23, -5])
    foot = bin_foot().translate([cx, cy, 0])
    interference = (local ^ foot).volume()
    band = local.slice(1.6)  # middle of the vertical locating band (0.7..2.5)
    res = {"interference": interference}
    for name, (dx, dy) in DIRS.items():
        lo, hi = 0.0, 1.5
        if (local ^ foot.translate([dx * hi, dy * hi, 0])).volume() < 1e-4:
            res[name] = (None, None, 0.0)
            continue
        for _ in range(16):
            mid = (lo + hi) / 2
            if (local ^ foot.translate([dx * mid, dy * mid, 0])).volume() > 1e-6:
                hi = mid
            else:
                lo = mid
        hit = local ^ foot.translate([dx * (hi + 0.05), dy * (hi + 0.05), 0])
        bb = hit.bounding_box()
        # length of the cell's waist outline (band wall surface, 34 sq r 1.85) backed by material,
        # within this side's quadrant: area of material in a 0.3 mm ring outside the waist / 0.3
        waist = _rr(17 + 1.85, 1.85).translate([cx, cy])
        ring = waist.offset(0.3, mf.JoinType.Round, circular_segments=64) - waist
        wedge = mf.CrossSection([[(0, 0), (30, -30), (30, 30)]]).rotate(math.degrees(math.atan2(dy, dx)))
        strip = ring ^ wedge.translate([cx, cy])
        res[name] = (hi, (bb[2], bb[5]), (band ^ strip).area() / 0.3)
    return res


# ---------------------------------------------------------------------------- flipped print checks
def _faces(m):
    mesh = m.to_mesh()
    v = np.asarray(mesh.vert_properties)[:, :3].astype(float)
    t = np.asarray(mesh.tri_verts)
    a, b, c = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
    n = np.cross(b - a, c - a)
    area2 = np.linalg.norm(n, axis=1)
    n = n / np.maximum(area2, 1e-30)[:, None]
    return v, t, n, area2 / 2


def _regions(v, t, sel):
    polys = [Polygon(v[tri, :2]) for tri in t[sel]]
    polys = [q for q in polys if q.is_valid and q.area > 1e-9]
    if not polys:
        return []
    u = unary_union([q.buffer(1e-4) for q in polys]).buffer(-1e-4)
    out = []
    for q in getattr(u, "geoms", [u]):
        if q.area < 1e-3:
            continue
        span = 2 * shapely.maximum_inscribed_circle(q, 0.01).length
        out.append((round(q.area, 2), round(span, 2)))
    return sorted(out, key=lambda r: -r[0])


def flipped_print(m):
    """Printed flipped (rotate 180° about x): its downward faces are the upward faces of m.

    Returns bridges [(area, span)] (up-facing faces flatter than OVERHANG_DEG off the top/bed plane)
    and internal voids [volume] (cavities closed by the part or by the bed)."""
    v, t, n, _ = _faces(m)
    top = m.bounding_box()[5]
    zmax = v[t, 2].max(axis=1)
    sel = (n[:, 2] > math.sin(math.radians(OVERHANG_DEG))) & (zmax < top - 1e-3)
    bridges = _regions(v, t, sel)
    # the bed seals whatever opens only on the bed plane: close it with a slab before counting cavities
    bb = m.bounding_box()
    bed = mf.Manifold.cube([bb[3] - bb[0] + 2, bb[4] - bb[1] + 2, 0.2]).translate([bb[0] - 1, bb[1] - 1, top])
    voids = sorted(round(-c.volume(), 1) for c in (m + bed).decompose() if c.volume() < 0)  # inverted shells
    return bridges, voids


def stack_support(m):
    """Flipped on flipped: plate N+1 lands its top face on plate N's (original) bottom face.

    Returns (unsupported area mm2, max span mm)."""
    top = m.bounding_box()[5]
    land, base = m.slice(top - 0.01), m.slice(0.01)
    un = (land - base.offset(0.05, mf.JoinType.Round)).offset(-0.02, mf.JoinType.Round).offset(0.02, mf.JoinType.Round)
    return un.area(), span(un)


def span(region):
    """Largest inscribed circle diameter (bridge span) of a CrossSection."""
    if region.area() < 1e-3:
        return 0.0
    lo, hi = 0.0, 30.0
    for _ in range(20):
        mid = (lo + hi) / 2
        if region.offset(-mid, mf.JoinType.Round).area() > 1e-6:
            lo = mid
        else:
            hi = mid
    return 2 * lo


def layers(m):
    return math.ceil(m.bounding_box()[5] / LAYER - 1e-6)


# ============================================================================ tests
def test_defaults_inactive():
    p = g.Params()
    assert not lw.is_active(p)
    assert lw.effective_params(p) is p
    assert lw.effective_height(p) == p.total_height


@pytest.mark.parametrize("cfg", [DOD, {**BASE, "hollow": True, "plate_size": [180, 130], "bed_size": [256, 256]}])
def test_inactive_options_reproduce_upstream(cfg):
    """Explicit zero / default values of every lightweight field give bit-identical upstream geometry."""
    p0 = g.Params.from_dict(cfg)
    p1 = p0.replace(plate_top=0, hollow_bottom_skin=0, lightweight_style=0, open_frame_padding=False,
                    lattice_post=20, lattice_rib=3, lattice_rim=0)
    for d in g.plan(p0):
        a, b = g.build_segment(d, p0), g.build_segment(d, p1)
        assert a.volume() == b.volume() and a.num_tri() == b.num_tri()


@pytest.mark.parametrize("bad", [
    {"plate_top": 2.0}, {"plate_top": 5.0}, {"hollow_bottom_skin": 0.4},
    {"hollow": True, "hollow_bottom_skin": 2}, {"lightweight_style": 7},
    {"lightweight_style": 1, "hollow": True}, {"lightweight_style": 1, "lattice_post": 8},
    {"lightweight_style": 1, "plate_top": 4.4}, {"lightweight_style": 1, "lattice_rib": 0.1},
])
def test_validation(bad):
    p = g.Params.from_dict({**SIX, **bad})
    with pytest.raises(ValueError):
        g.build_segment(g.plan(p)[0], p)


def test_top_never_below_band():
    p = g.Params.from_dict({**SIX, "plate_top": 3.2, "top_slice": 1.0, "stacked_print": True})
    assert lw.effective_top(p) == pytest.approx(2.9)          # min(3.2, 3.65) - 0.3
    p = g.Params.from_dict({**SIX, "plate_top": 2.6, "top_slice": 1.0, "stacked_print": True})
    assert lw.effective_top(p) == pytest.approx(lw.MIN_TOP)   # 2.3 clamped
    p = g.Params.from_dict({**SIX, "plate_top": 2.6, "top_slice": 3.0})
    assert lw.effective_top(p) == pytest.approx(lw.MIN_TOP)
    # the stacked slice composes with plate_top (stacking.py expects height - slice)
    p = g.Params.from_dict({**SIX, "lightweight_style": 1, "stacked_print": True, "stacked_print_slice": 0.4})
    assert lw.effective_height(p) == pytest.approx(2.6)
    m = g.build_segment(g.plan(p)[0], p)
    assert m.bounding_box()[5] == pytest.approx(2.6)


def test_for_stacking_forces_skin():
    assert lw.for_stacking(g.Params(hollow=True)).hollow_bottom_skin == lw.STACKING_HOLLOW_SKIN
    assert lw.for_stacking(g.Params(hollow=True, hollow_bottom_skin=0.6)).hollow_bottom_skin == 0.6
    assert lw.for_stacking(g.Params()).hollow_bottom_skin == 0


def test_top_chamfer_follows_plate_top():
    cfg = {**SIX, "top_chamfer": [1, 1, 1, 1]}
    p = g.Params.from_dict({**cfg, "plate_top": 3.0})
    m = g.build_segment(g.plan(p)[0], p)
    top = m.slice(2.99).bounds()  # chamfer 1 mm: top face inset ~1 mm from the 126 mm half-size
    assert top[2] == pytest.approx(126 - 1, abs=0.05)


# Volume bands relative to the upstream standard segment (same config). hollow_skin includes the
# solid node plugs of closed cores (lightweight.HOLLOW_NODE_PLUG; 0.68 on dod).
VOLUME_BANDS = {"hollow": (0.40, 0.60), "hollow_skin": (0.47, 0.70), "lowpro": (0.70, 0.85),
                "lowpro_hollow": (0.40, 0.58), "lattice": (0.35, 0.50)}


@pytest.mark.parametrize("cfg", ["six", "dod"])
@pytest.mark.parametrize("style", list(VOLUME_BANDS))
def test_volume(cfg, style):
    _, std = segments(cfg, "standard")
    _, seg = segments(cfg, style)
    v0 = sum(m.volume() for _, m in std)
    v = sum(m.volume() for _, m in seg)
    lo, hi = VOLUME_BANDS[style]
    assert lo < v / v0 < hi, v / v0
    for _, m in seg:
        assert m.status() == mf.Error.NoError


def test_open_frame_padding_any_style():
    _, solid = segments("padded", "standard")
    p = g.Params.from_dict({**PADDED, "open_frame_padding": True})
    for d, m in solid:
        o = g.build_segment(d, p)
        assert o.volume() < m.volume() - 100   # padding of 20+ mm on each side opens up
        assert o.bounding_box() == pytest.approx(m.bounding_box())


# bin fit at outer corner, outer edge, connector edge and interior cells of the dod segments,
# and of the wide-padding plate (outer corner next to an open-frame padding void)
FIT_CASES = [("dod", 0, (0, 0)), ("dod", 0, (0, 3)), ("dod", 0, (2, 5)), ("dod", 0, (1, 2)),
             ("dod", 3, (2, 0)), ("padded", 0, (0, 0))]


@pytest.mark.parametrize("style", list(STYLES))
@pytest.mark.parametrize("cfg,segi,cell", FIT_CASES)
def test_bin_fit(style, cfg, segi, cell):
    p, segs = segments(cfg, style)
    d, m = segs[segi]
    centre, _ = cells(d)[cell]
    r = bin_fit(m, centre)
    assert r["interference"] < 1e-6
    # sides on the segment's grid outline (padding, plate edge or connector edge)
    nx, ny = len(d.trace[0]), len(d.trace[1])
    outline = {"W": cell[0] == 0, "E": cell[0] == nx - 1, "S": cell[1] == 0, "N": cell[1] == ny - 1}
    for side in DIRS:
        play, zr, contact = r[side]
        assert play is not None, side
        assert 0.15 < play < 0.40, (side, play)
        assert zr[0] >= 0.6 and zr[1] <= 2.6, (side, zr)    # first contact is the vertical band
        if style == "lattice" and not outline[side]:
            # held by the two posts only: straight contact P/2 - 4 per corner (+ the corner arcs)
            assert contact >= 2 * (p.lattice_post / 2 - 4), (side, contact)
        else:
            assert contact >= 34, (side, contact)       # full straight side (34 mm) held


EXPECT_BRIDGES = {"standard": False, "hollow": False, "hollow_skin": True, "lowpro": False,
                  "lowpro_hollow": True, "lattice": False}
EXPECT_VOIDS = {"standard": False, "hollow": False, "hollow_skin": True, "lowpro": False,
                "lowpro_hollow": True, "lattice": False}


@pytest.mark.parametrize("cfg", ["six", "dod", "padded"])
@pytest.mark.parametrize("style", list(STYLES))
def test_flipped_print(style, cfg):
    for d, m in segments(cfg, style)[1]:
        bridges, voids = flipped_print(m)
        assert bool(bridges) == EXPECT_BRIDGES[style], (d.segi, bridges[:5])
        assert bool(voids) == EXPECT_VOIDS[style], (d.segi, voids[:5])
        if bridges:
            assert max(s for _, s in bridges) < 6.0, (d.segi, bridges[:5])   # stacking spec max_bridge


@pytest.mark.parametrize("cfg", ["six", "dod", "padded"])
@pytest.mark.parametrize("style", list(STYLES))
def test_flipped_stack_support(style, cfg):
    p, _ = segments(cfg, style)
    p = lw.for_stacking(p.replace(stacked_print=True))
    for d in g.plan(p):
        area, span = stack_support(g.build_segment(d, p))
        assert area < 1.0, (d.segi, area, span)


def test_upstream_hollow_stack_unsupported_without_skin():
    """The check sees the problem the skin fixes: upstream hollow's open core under the next land."""
    p = g.Params.from_dict({**SIX, "hollow": True, "stacked_print": True})
    area, span = stack_support(g.build_segment(g.plan(p)[0], p))
    assert area > 100 and span > 0.5, (area, span)


# ============================================================================ report
def report():
    extra = {"plate_top only": {"plate_top": 3.0},
             "lattice rim=0": {"lightweight_style": lw.STYLE_LATTICE, "lattice_rim": 0}}
    rows = [(k, STYLES[k]) for k in STYLES] + list(extra.items())
    v6 = sum(m.volume() for _, m in segments("six", "standard")[1])
    vd = sum(m.volume() for _, m in segments("dod", "standard")[1])
    print(f"{'style':15s} {'6x6 mm3':>8s} {'%std':>6s} {'top':>5s} {'lyr':>3s} {'dod mm3':>8s} {'%std':>6s}"
          f"  bridges(area,span)  sealed voids mm3  stack-unsupported(mm2,span)   params")
    for name, kw in rows:
        p6 = g.Params.from_dict({**SIX, **kw})
        m = g.build_segment(g.plan(p6)[0], p6)
        pd = g.Params.from_dict({**DOD, **kw})
        dv = sum(g.build_segment(d, pd).volume() for d in g.plan(pd))
        bridges, voids = flipped_print(m)
        ps = lw.for_stacking(p6.replace(stacked_print=True))
        ua, us = stack_support(g.build_segment(g.plan(ps)[0], ps))
        br = ",".join(f"({a:.0f},{sp:.2f})" for a, sp in bridges) or "-"
        print(f"{name:15s} {m.volume():8.0f} {100 * m.volume() / v6:5.1f}% {m.bounding_box()[5]:5.2f} {layers(m):3d}"
              f" {dv:8.0f} {100 * dv / vd:5.1f}%  {br:18s}  {str(voids or '-'):16s}  {ua:7.2f} {us:5.2f}   {kw}")
    p = g.Params.from_dict({**SIX, "hollow": True, "stacked_print": True})
    ua, us = stack_support(g.build_segment(g.plan(p)[0], p))
    print(f"upstream hollow stacked without skin: unsupported {ua:.1f} mm2, span {us:.2f}")
    print("\nbin fit (play mm per side E/W/N/S, band contact mm min):")
    for style in STYLES:
        for cfg, segi, cell in FIT_CASES:
            d, m = segments(cfg, style)[1][segi]
            r = bin_fit(m, cells(d)[cell][0])
            plays = "/".join(f"{r[s][0]:.2f}" for s in DIRS)
            print(f"  {style:14s} {cfg}:{segi}:{cell} interf {r['interference']:.1e} play {plays}"
                  f" contact min {min(r[s][2] for s in DIRS):5.1f}")


if __name__ == "__main__":
    report()


# stacking's corner harmonization (stacking._harmonize_corners) rounds extra outline corners of a
# piece (desc.round_corners) on the drawer perimeter, also next to a connector side. The notch must
# not touch any bin's locating band: the corner cell keeps full fit on every side. "split" (no
# padding at all, a seam on one side) is the worst case: the notch is right at the cell corner.
@pytest.mark.parametrize("style", ["standard", "hollow", "lattice"])
@pytest.mark.parametrize("cfg,segi,corner", [("dod", 2, "SW"), ("dod", 0, "NW"), ("split", 0, "NW"), ("split", 1, "SE")])
def test_bin_fit_harmonized_corner(style, cfg, segi, corner):
    import dataclasses
    p, segs = segments(cfg, style)
    d = dataclasses.replace(segs[segi][0], round_corners=(corner,))
    m = g.build_segment(d, p)
    assert m.volume() < segs[segi][1].volume()          # the notch is really there
    ix = 0 if corner[1] == "W" else len(d.trace[0]) - 1
    iy = 0 if corner[0] == "S" else len(d.trace[1]) - 1
    centre, _ = cells(d)[(ix, iy)]
    r = bin_fit(m, centre)
    assert r["interference"] < 1e-6
    for side in DIRS:
        play, zr, contact = r[side]
        assert play is not None and 0.15 < play < 0.40, (side, play)
        assert zr[0] >= 0.6 and zr[1] <= 2.6, (side, zr)
        if style != "lattice":
            assert contact >= 34, (side, contact)
