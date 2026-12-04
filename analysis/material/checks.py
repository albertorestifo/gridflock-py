"""Functional checks of geometry variants (reuses tests/test_lightweight.py helpers, frozen package).

    uv run python analysis/material/checks.py [NAME ...]

Per variant on the DoD segments: solid volume (all segments of one set), bin fit at the
FIT_CASES cells (interference, play per side, first-contact z, band contact length),
flipped-print bridges/voids, flipped-on-flipped stack support. Writes results/checks.json.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE / "snap"))
sys.path.insert(0, str(ROOT / "tests"))

import gridflock as g  # noqa: E402
from gridflock import lightweight as lw  # noqa: E402
import test_lightweight as T  # noqa: E402  (bin_fit, flipped_print, stack_support, cells, FIT_CASES)
import manifold3d as mf  # noqa: E402
from gridflock.stacking import StackParams, _tip_and_build_params  # noqa: E402

assert Path(g.__file__).is_relative_to(HERE), g.__file__

# the job's own segmentation (plan_stacks picked plan_x [1,6], plan_y [4,4,4]): 5.5x4 plates + 1x4 strips
BASE = {**T.DOD, "segment_strategy": "max", "segment_plan_x": [1, 6], "segment_plan_y": [4, 4, 4]}
# (segment size, cell): corner, outline edges, interior of the 6x4 plate; both ends of the 1x4 strip
FIT = [((234.5, 168.0), c) for c in [(0, 0), (0, 2), (3, 0), (4, 3), (4, 1), (2, 1), (3, 2)]] + \
      [((45.5, 168.0), c) for c in [(0, 0), (0, 1), (0, 3)]]
GEOM = {
    "std": {},
    "std_nolip": {"remove_bottom_lip": True},
    "std_top35": {"plate_top": 3.5},
    "std_top30": {"plate_top": 3.0},
    "lowpro": {"plate_top": 3.0, "remove_bottom_lip": True, "open_frame_padding": True},
    "lat": {"lightweight_style": 1},
    "lat_rib08": {"lightweight_style": 1, "lattice_rib": 0.84},
    "lat_post10": {"lightweight_style": 1, "lattice_post": 10},
    "lat_rim2": {"lightweight_style": 1, "lattice_rim": 2},
    "lat_top28": {"lightweight_style": 1, "plate_top": 2.8},
    "lat_lean": {"lightweight_style": 1, "lattice_rib": 0.84, "lattice_post": 10, "lattice_rim": 2},
}


def capture(m, centre, direction, step=0.05, eps=1e-4):
    """Largest lateral offset (mm, along direction) from which a bin foot lowered vertically still
    seats: simulate lowering; when blocked, slide inward along 45 deg (in, down 0.9); stuck = not seated."""
    cx, cy = centre
    ux, uy = direction
    n = (ux * ux + uy * uy) ** 0.5
    ux, uy = ux / n, uy / n
    local = m ^ mf.Manifold.cube([52, 52, 20]).translate([cx - 26, cy - 26, -5])
    foot0 = T.bin_foot()
    top = local.bounding_box()[5]

    def free(x, y, z):
        return (local ^ foot0.translate([cx + x, cy + y, z])).volume() < eps

    def seats(off):
        x, y, z = ux * off, uy * off, top + 0.05
        for _ in range(4000):
            if z <= 1e-6:
                return True
            dz = min(step, z)
            if free(x, y, z - dz):
                z -= dz
                continue
            # slide toward the centre along the slope
            d = (x * x + y * y) ** 0.5
            if d < 1e-9:
                return False
            sx, sy = -x / d * step, -y / d * step
            if free(x + sx, y + sy, z - 0.9 * min(step, z)):
                x, y, z = x + sx, y + sy, z - 0.9 * min(step, z)
                continue
            return False
        return False

    lo, hi = 0.0, 4.0
    if seats(hi):
        return hi
    for _ in range(8):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if seats(mid) else (lo, mid)
    return round(lo, 3)


def check(name, kw):
    p0 = g.Params.from_dict({**BASE, **kw})
    descs = g.plan(p0)
    # as printed in the stack: tip slice applied (plan_stacks' own build params)
    tip, p, h, _ = _tip_and_build_params(lw.for_stacking(p0), StackParams(), descs)
    segs = [(d, g.build_segment(d, p)) for d in descs]
    vol = sum(m.volume() for _, m in segs)
    fits = []
    by_size = {}
    for d, m in segs:
        by_size.setdefault(tuple(round(float(v), 1) for v in d.size), (d, m))
    for size, cell in FIT:
        d, m = by_size[size]
        segi = size
        r = T.bin_fit(m, T.cells(d)[cell][0])
        sides = {s: r[s] for s in T.DIRS}
        fits.append({"seg": segi, "cell": cell, "interference": r["interference"],
                     "play": {s: None if v[0] is None else round(v[0], 3) for s, v in sides.items()},
                     "contact_z": {s: None if v[1] is None else [round(z, 2) for z in v[1]] for s, v in sides.items()},
                     "band_contact_mm": {s: round(v[2], 1) for s, v in sides.items()}})
    fl = [T.flipped_print(m) for _, m in segs]
    sup = [T.stack_support(m) for _, m in segs]
    d, m = by_size[(234.5, 168.0)]
    cen = T.cells(d)[(2, 1)][0]            # interior cell of the 6x4 plate
    cap = {"x": capture(m, cen, (1, 0)), "diag": capture(m, cen, (1, 1))}
    plays = [v for f in fits for v in f["play"].values() if v is not None]
    res = {
        "name": name, "kw": kw, "set_volume_mm3": round(vol), "height": round(h, 3), "tip_slice": tip, "capture_mm": cap,
        "fit_ok": all(f["interference"] < 1e-6 for f in fits) and all(0.15 < v < 0.40 for v in plays)
        and all(z is not None and z[0] >= 0.6 and z[1] <= 2.6 for f in fits for z in f["contact_z"].values()),
        "play_range": [min(plays), max(plays)],
        "min_band_contact_mm": min(v for f in fits for v in f["band_contact_mm"].values()),
        "flipped_bridges_max_span": max([s for b, _ in fl for _, s in b] or [0]),
        "flipped_voids": sum(len(v) for _, v in fl),
        "stack_unsupported_mm2": round(max(a for a, _ in sup), 3),
        "fits": fits,
    }
    print(f"{name:11s} vol/set {vol:8.0f} H {res['height']:.2f} fit {res['fit_ok']} play {res['play_range'][0]:.2f}-"
          f"{res['play_range'][1]:.2f} contact>= {res['min_band_contact_mm']:5.1f} bridges {res['flipped_bridges_max_span']:.2f}"
          f" voids {res['flipped_voids']} unsup {res['stack_unsupported_mm2']} capture {cap}", flush=True)
    return res


if __name__ == "__main__":
    names = sys.argv[1:] or list(GEOM)
    out = HERE / "results" / "checks.json"
    allres = json.loads(out.read_text()) if out.exists() else {}
    for n in names:
        allres[n] = check(n, GEOM[n])
        out.write_text(json.dumps(allres, indent=1, default=str))
