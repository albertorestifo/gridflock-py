"""Section image of the DoD big stack's corner at the SW-/NW-rounded interface, before vs after
corner harmonization. Writes an SVG: argv[1]."""
import sys

import manifold3d as mf
import numpy as np

from gridflock import stacking
from gridflock.job import job_param_defaults
from gridflock.params import Params
from gridflock.stacking import StackParams, plan_stacks

P = Params.from_dict(job_param_defaults({"plate_size": [280, 504], "bed_size": [256, 256],
                                         "connector_intersection_puzzle": False, "numbering": False,
                                         "segment_strategy": "max"}))
orig = stacking._harmonize_corners


def build(harmonize):
    stacking._BODY_CACHE.clear()
    stacking._harmonize_corners = orig if harmonize else (lambda placed, local, bp: placed)
    pl = plan_stacks(P, StackParams(sets=6))
    stacking._harmonize_corners = orig
    return pl.stacks[0]


def corner_of(st, i):
    """Bed xy of the corner of level i's outline that the interface i-1 -> i mismatch is at."""
    lo, up = st.levels[i - 1].plate, st.levels[i].plate
    a = up.manifold.slice(up.z0 + 0.05)
    b = lo.manifold.slice(lo.z1 - 0.05)
    x0, y0, x1, y1 = (a - b).bounds() if not (a - b).is_empty() else (0, 0, 0, 0)
    return x0, y0, x1, y1


def section(st, levels, y, xr, zr):
    """Polygons (x, z) of plates (kind 'pla') and separators ('petg') cut by the plane y = const."""
    rot = np.array([[1, 0, 0, 0], [0, 0, 1, 0], [0, -1, 0, 0]], dtype=float)   # (x, y, z) -> (x, z, -y)
    out = []
    for i in levels:
        lv = st.levels[i]
        for kind, m in (("pla", lv.plate.manifold), ("petg", lv.separator)):
            if m is None:
                continue
            box = mf.Manifold.cube((xr[1] - xr[0], 4, zr[1] - zr[0])).translate((xr[0], y - 2, zr[0]))
            cs = (m ^ box).transform(rot).slice(-y)
            for poly in cs.to_polygons():
                out.append((kind, np.asarray(poly)))
    return out


def svg_panel(polys, xr, zr, ox, title, scale=24):
    w = (xr[1] - xr[0]) * scale
    h = (zr[1] - zr[0]) * scale
    s = [f'<g transform="translate({ox},40)">',
         f'<rect x="0" y="0" width="{w:.1f}" height="{h:.1f}" fill="#fafafa" stroke="#999"/>',
         f'<text x="0" y="-12" font-family="sans-serif" font-size="13">{title}</text>']
    for kind, p in polys:
        pts = " ".join(f"{(x - xr[0]) * scale:.2f},{(zr[1] - z) * scale:.2f}" for x, z in p)
        col = "#9aa7b8" if kind == "pla" else "#f08a24"
        s.append(f'<polygon points="{pts}" fill="{col}" stroke="#333" stroke-width="0.4"/>')
    s.append("</g>")
    return "\n".join(s), w, h


def main(path):
    before, after = build(False), build(True)
    i = next(k for k in range(1, before.n) if before.levels[k].info.get("outside_lower_outline_area", 0) > 1e-3)
    x0, y0, x1, y1 = corner_of(before, i)
    y = (y0 + y1) / 2                      # through the overhanging sliver
    xr = (x0 - 3, x1 + 6) if x0 < 100 else (x0 - 6, x1 + 3)
    z_mid = before.levels[i].plate.z0
    zr = (z_mid - 7, z_mid + 7)
    lv = range(max(0, i - 3), min(before.n, i + 3))
    pa, w, h = svg_panel(section(before, lv, y, xr, zr), xr, zr, 20,
                         f"before: L{i} square corner over L{i - 1} rounded corner")
    pb, _, _ = svg_panel(section(after, lv, y, xr, zr), xr, zr, 60 + w,
                         f"after: L{i}+ corner rounded too")
    t = lambda k, txt: f'<text x="20" y="{h + 62 + 17 * k:.0f}" font-family="sans-serif" font-size="12">{txt}</text>'
    note = "\n".join([
        t(0, f"DoD stack1 (255.5 x 168, 18 plates), vertical section at bed y = {y:.2f} mm through the drawer-wall "
             f"corner, x {xr[0]:.1f}..{xr[1]:.1f}, z {zr[0]:.1f}..{zr[1]:.1f} (levels {lv.start}-{lv.stop - 1})."),
        t(1, "Grey: PLA plates (flipped, the cavity is the bin profile); orange: PETG separators."),
        t(2, f"Before: the separator and plate L{i} stand {before.levels[i].info['outside_lower_outline_area']:.2f} mm2 "
             f"past the rounded corner of L{i - 1}; after: {after.levels[i].info['outside_lower_outline_area']:.2f} mm2.")])
    W = max(2 * w + 80, 900)
    open(path, "w").write(f'<svg xmlns="http://www.w3.org/2000/svg" width="{W:.0f}" height="{h + 120:.0f}" '
                          f'viewBox="0 0 {W:.0f} {h + 120:.0f}"><rect width="100%" height="100%" fill="white"/>\n'
                          f'{pa}\n{pb}\n{note}</svg>\n')
    print("interface", i, "corner bbox", (x0, y0, x1, y1))


main(sys.argv[1])
