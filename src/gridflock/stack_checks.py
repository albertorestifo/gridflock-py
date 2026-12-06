"""Automated checks of a StackPlan (docs/stacking-design.md section 7).

    report = check_plan(plan)            # dict, JSON-serialisable
    report["overall"] in ("PASS", "FAIL")  (warnings never fail)

Every check re-derives what it needs from the final placed meshes (face normals, slices,
projections, bounding boxes) instead of trusting the builder's intermediates.
"""
from __future__ import annotations

import math

import manifold3d as mf
import numpy as np

from .geometry import build_segment
from .stacking import (OUTLINE_TOL, corner_rule_limits, corner_upper_printable, printable_region, Stack, StackPlan, apply_m, plate_body, mesh_arrays, area, closing, count_swaps,
                       face_regions, fill_holes, outline_corners,
                       horizontal_faces, offset, union2d)

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
VOL_TOL = 1e-3      # mm^3
ANCHOR_SMALL_PIECE = 42.0   # mm: pieces under one cell both ways may go unanchored (check 14 WARN)
AREA_TOL = 1e-2     # mm^2
Z_TOL = 1e-6        # mm


def _r(x, nd=4):
    if isinstance(x, float):
        if math.isinf(x):
            return "inf"
        return round(x, nd)
    return x


class _Report:
    def __init__(self):
        self.items = []

    def add(self, cid, name, status, **values):
        self.items.append({"id": cid, "check": name, "status": status,
                           **{k: (_r(v) if not isinstance(v, (list, dict)) else v) for k, v in values.items()}})

    @property
    def status(self):
        s = [i["status"] for i in self.items]
        return FAIL if FAIL in s else (WARN if WARN in s else PASS)


_FULL = [True]   # set per check_plan call


def _vol_inter(a, b) -> float:
    """vol(a ∩ b). Bodies whose bounding boxes overlap by less than Z_TOL (in any axis) cannot
    share volume: answered from the boxes (exact). Fast mode trusts that shortcut only."""
    if a is None or b is None or a.is_empty() or b.is_empty():
        return 0.0
    ba, bb = a.bounding_box(), b.bounding_box()
    for k in range(3):
        if min(ba[k + 3], bb[k + 3]) - max(ba[k], bb[k]) <= Z_TOL:
            return 0.0
    return (a ^ b).volume()


def _vol_inter_sep(a, b) -> float:
    """Plate vs separator/props: in fast mode only the z ranges are compared (a separator lives in
    its own layers; touching planes share no volume); full mode runs the boolean."""
    if a is None or b is None or a.is_empty() or b.is_empty():
        return 0.0
    if not _FULL[0]:
        ba, bb = a.bounding_box(), b.bounding_box()
        ov = min(ba[5], bb[5]) - max(ba[2], bb[2])
        if ov <= Z_TOL:
            return 0.0
        # z ranges overlap: fall through to the exact boolean
    return _vol_inter(a, b)


def _bbox(m):
    return m.bounding_box()


def _closing_sq(cs, r):
    """Morphological closing with square (miter) joins: fills gaps up to 2 r flush to the edges
    beside them, also at the open end of a gap."""
    if cs.is_empty():
        return cs
    return cs.offset(r, mf.JoinType.Miter, 2.0).simplify(1e-6).offset(-r, mf.JoinType.Miter, 2.0)


def _sep_footprint(lv) -> mf.CrossSection:
    """Separator footprint re-derived from its mesh (slice at mid-height)."""
    if lv.separator is None:
        return mf.CrossSection()
    bb = _bbox(lv.separator)
    return lv.separator.slice((bb[2] + bb[5]) / 2)


def _enclosed_cell(pr: mf.CrossSection, centre, cell: float = 42.0) -> bool:
    """The free region of the plate projection around ``centre`` is closed by plate material within
    the grid cell (a cell column, not an opening to the outside). Replaces an earlier "the 3 mm band
    inside the cell edge is > 50 % plate" heuristic, which the lattice style (1.2 mm ribs between
    12 mm posts: 34-54 % of the band) failed although its cells are closed."""
    h = cell / 2 + 10.0
    big = mf.CrossSection.square((2 * h, 2 * h)).translate((centre[0] - h, centre[1] - h))
    probe = mf.CrossSection.square((0.2, 0.2)).translate((centre[0] - 0.1, centre[1] - 0.1))
    for comp in (big - pr).decompose():
        if area(comp ^ probe) > 1e-9:
            b = comp.bounds()
            e = 1e-6
            return (b[0] >= centre[0] - cell / 2 - e and b[1] >= centre[1] - cell / 2 - e
                    and b[2] <= centre[0] + cell / 2 + e and b[3] <= centre[1] + cell / 2 + e)
    return False   # the centre itself is covered


def check_stack(st: Stack, plan: StackPlan) -> dict:
    sp = plan.stack_params
    lh = sp.layer_height
    rep = _Report()
    levels = st.levels
    plates = [lv.plate.manifold for lv in levels]
    seps = [lv.separator for lv in levels]
    props_pla = [lv.props_pla for lv in levels]
    props_petg = [lv.props_petg for lv in levels]
    regions = [face_regions(m, sp.down_threshold) for m in plates]
    pbb = [_bbox(m) for m in plates]

    # ---- 1. no overlap plates/separators/props
    worst = 0.0
    for i in range(len(levels)):
        for j in (i, i + 1):
            if j < len(levels):
                worst = max(worst, _vol_inter_sep(plates[i], seps[j]), _vol_inter_sep(plates[i], props_petg[j]))
    worst_props = 0.0
    for j, pr in enumerate(props_pla):
        if pr is None:
            continue
        for i in range(len(levels)):
            worst_props = max(worst_props, _vol_inter(plates[i], pr))
    anchors = [lv.anchors if (lv.anchors is not None and not lv.anchors.is_empty()) else None for lv in levels]
    worst_anchor = 0.0
    for j, an in enumerate(anchors):
        if an is None:
            continue
        worst_anchor = max(worst_anchor, _vol_inter(an, seps[j]), _vol_inter(an, props_petg[j]),
                           *(_vol_inter(an, plates[i]) for i in (j - 1, j)))
    rep.add(1, "vol(plates ∩ separator) = 0", PASS if worst < VOL_TOL else FAIL, max_overlap_mm3=worst)
    rep.add(1, "vol(anchors ∩ separator / plates) = 0 (anchors only touch the plates)",
            PASS if worst_anchor < VOL_TOL else FAIL, max_overlap_mm3=worst_anchor)
    rep.add(1, "vol(plates ∩ props) = 0", PASS if worst_props < VOL_TOL else FAIL, max_overlap_mm3=worst_props)

    # ---- 2. plate gaps (z) and prop clearance (xy)
    gaps = [pbb[i][2] - pbb[i - 1][5] for i in range(1, len(levels))]
    need = [levels[i].separator_layers * lh for i in range(1, len(levels))]
    bad = [i + 1 for i, (g, n) in enumerate(zip(gaps, need)) if not (g > 0 and abs(g - n) < Z_TOL and g >= sp.separator_layers * lh - Z_TOL)]
    rep.add(2, "plates pairwise: no contact, z-gap = n·lh", PASS if not bad else FAIL,
            min_gap=min(gaps) if gaps else 0.0, max_gap=max(gaps) if gaps else 0.0, bad_interfaces=bad)
    min_prop_gap = math.inf
    for pr in props_pla:
        if pr is None:
            continue
        for m in plates:
            min_prop_gap = min(min_prop_gap, pr.min_gap(m, 5.0))
    rep.add(2, "props xy gap to plates ≥ prop_clearance",
            PASS if (min_prop_gap == math.inf or min_prop_gap >= sp.prop_clearance - 1e-3) else FAIL,
            min_gap=min_prop_gap, props_present=any(p is not None for p in props_pla))

    # per-interface 2D sets from the meshes
    Fm = [_sep_footprint(lv) for lv in levels]
    Tm = [r["up_top"] for r in regions]
    Dm = [r["down_bottom"] for r in regions]
    Tsup = []
    for i, lv in enumerate(levels):
        extra = []
        if i > 0 and props_pla[i] is not None:
            lo_top = pbb[i - 1][5]
            extra.append(props_pla[i].slice(lo_top - 1e-3))
        Tsup.append(union2d([Tm[i - 1]] + extra) if i > 0 else mf.CrossSection())

    # ---- 3. coverage
    Am = [_anchor_footprint(lv) for lv in levels]
    uncovered = [area(Dm[i] - (Fm[i] + Am[i])) for i in range(1, len(levels))]
    worst_unc = max(uncovered) if uncovered else 0.0
    rep.add(3, "coverage: D_if − (F ∪ anchors) empty for every non-bed plate", PASS if worst_unc < AREA_TOL else FAIL,
            max_uncovered_mm2=worst_unc)

    # ---- 4. no internal down faces
    d_int = [r["down_inner_area"] for r in regions]
    # spans narrower than max_bridge are internal PLA bridges (e.g. the closed skin over a hollow
    # core): printable without support, reported as a warning; anything wider needs support -> FAIL
    wide = max(area(offset(r["down_inner"], -sp.max_bridge / 2)) for r in regions)
    if max(d_int) < AREA_TOL:
        st4 = PASS
    else:
        st4 = WARN if wide < AREA_TOL else FAIL
    rep.add(4, "D_int area = 0 (no overhang inside plate layers; spans <= max_bridge are WARN)", st4,
            max_D_int_mm2=max(d_int), wider_than_max_bridge_mm2=wide)

    # ---- 5. separator support
    b = sp.max_bridge
    erode_left, weak, far, out_sep, out_plate = 0.0, [], 0.0, 0.0, 0.0
    tol = OUTLINE_TOL
    for i in range(1, len(levels)):
        F, T = Fm[i], Tsup[i]
        # overhang = beyond the OUTLINE of what is directly below (lower plate + PLA props), holes
        # filled: spans over the lower plate's cell openings are bridges (checked by the erosion)
        # (+ gaps up to 1 mm, i.e. the prop_clearance channel between a prop and the plate beside it
        # including where it opens at a rounded plate corner: bridged from both sides)
        # square joins: a round closing left the channel's open end (where it leaves the plate
        # edge) unfilled, 0.03 mm2 of a 0.6 mm channel at a plate corner (A1 mini 352 x 176)
        Tout = offset(fill_holes(_closing_sq(T, max(0.5, sp.prop_clearance / 2 + 0.05))), tol)
        out_plate = max(out_plate, area(Dm[i] - Tout))
        if F.is_empty():
            continue
        unsup = F - T
        erode_left = max(erode_left, area(offset(unsup, -b / 2)))
        for comp in F.decompose():
            a = area(comp ^ T)
            if a < 2.0:
                weak.append({"interface": i, "component_area": round(area(comp), 3), "on_lower": round(a, 3)})
        far = max(far, area(F - offset(T, sp.max_cantilever)))
        out_sep = max(out_sep, area(F - Tout))
    rep.add(5, "separator support: erode(F − T, max_bridge/2) empty", PASS if erode_left < AREA_TOL else FAIL,
            residual_mm2=erode_left)
    rep.add(5, "separator support: every component overlaps T ≥ 2 mm²", PASS if not weak else FAIL,
            weak_components=weak[:10], n_weak=len(weak))
    rep.add(5, "separator cantilever ≤ max_cantilever", PASS if far < AREA_TOL else FAIL,
            beyond_max_cantilever_mm2=far)
    # no outline overhang at all (stacking.OUTLINE_TOL = 0.05 mm: facet differences of the r 4
    # corner arcs and float noise, 1/8 of a line width): a separator or plate edge past the plate
    # below cantilevers into air. Corner mismatches are removed by ordering + corner harmonization.
    rep.add(5, "separator within the outline below", PASS if out_sep < AREA_TOL else FAIL,
            outside_mm2=out_sep, tolerance_mm=tol)
    rep.add(5, "plate within the outline below", PASS if out_plate < AREA_TOL else FAIL,
            outside_mm2=out_plate, tolerance_mm=tol)

    # ---- 6. layer grid
    def on_grid(z):
        return abs(z / lh - round(z / lh)) * lh <= Z_TOL

    off_fail, off_warn = {}, {}
    slivers = 0
    for i, lv in enumerate(levels):
        for kind, m in (("plate", plates[i]), ("separator", seps[i]), ("props_pla", props_pla[i]),
                        ("props_petg", props_petg[i])):
            if m is None or m.is_empty():
                continue
            bb = _bbox(m)
            for z, ar in horizontal_faces(m).items():
                if on_grid(z):
                    continue
                interface = abs(z - bb[2]) < 1e-3 or abs(z - bb[5]) < 1e-3
                if kind == "plate" and not interface and ar < 1e-3:
                    slivers += 1  # degenerate CSG seam (e.g. lip removal vs cutter at z=0.7), no area
                    continue
                tgt = off_fail if (kind != "plate" or interface) else off_warn
                tgt.setdefault(f"level{i}_{kind}", []).append({"z": round(z, 6), "area_mm2": round(ar, 4)})
    rep.add(6, "separator/prop faces and plate bottom/top planes on k·lh", PASS if not off_fail else FAIL,
            off_grid=off_fail)
    if off_warn:
        worst = max(e["area_mm2"] for v in off_warn.values() for e in v)
        rep.add(6, "interior plate z-faces on k·lh (inside PLA-only layers; slicer rounds them)", WARN,
                max_face_area_mm2=worst, examples=dict(list(off_warn.items())[:2]))
    else:
        rep.add(6, "interior plate z-faces on k·lh (inside PLA-only layers; slicer rounds them)", PASS,
                ignored_zero_area_seams=slivers)
    flh_ok = abs(sp.first_layer_height / lh - round(sp.first_layer_height / lh)) < 1e-9
    rep.add(6, "first_layer_height multiple of layer_height", PASS if flh_ok else WARN,
            first_layer_height=sp.first_layer_height, layer_height=lh)
    roof_bad = []
    for i, lv in enumerate(levels):
        if not lv.plate.flipped:
            continue
        z0 = pbb[i][2]
        solid = plates[i].slice(z0 + 2 * lh - 1e-3)
        miss = area(Dm[i] - solid)
        if miss > AREA_TOL:
            roof_bad.append({"level": i, "land_not_solid_mm2": round(miss, 3)})
    rep.add(6, "land solid for ≥ 2 layers above the separator (hollow roof)", PASS if not roof_bad else FAIL,
            bad=roof_bad[:10])

    # ---- 7. separator-only layers
    clash = []
    petg_min_z = math.inf
    petg_bodies = [c for m in list(seps) + list(props_petg) if m is not None and not m.is_empty()
                   for c in m.decompose()]   # prop PETG bands are separate bodies: test each band
    for j, m in enumerate(petg_bodies):
        bb = _bbox(m)
        petg_min_z = min(petg_min_z, bb[2])
        for i, pb in enumerate(pbb):
            if bb[2] < pb[5] - Z_TOL and bb[5] > pb[2] + Z_TOL:
                clash.append({"petg_body": j, "plate_level": i})
    rep.add(7, "separator z-ranges disjoint from plate z-ranges (PETG-only layers)", PASS if not clash else FAIL,
            clashes=clash[:10])
    rep.add(7, "no PETG at z = 0", PASS if petg_min_z > Z_TOL else FAIL, min_petg_z=petg_min_z)

    # ---- 8. bed contact
    bed = levels[0]
    contact = area(Dm[0]) if abs(pbb[0][2]) < Z_TOL else 0.0
    if not bed.plate.flipped:
        contact = area(plates[0].slice(1e-3))
    rep.add(8, "bed plate contact area ≥ min_bed_contact", PASS if contact >= sp.min_bed_contact else WARN,
            contact_mm2=contact, footprint_mm2=area(plates[0].project()), min_bed_contact=sp.min_bed_contact)

    # ---- 9. height and footprint
    every = [m for m in plates + seps + props_pla + props_petg + anchors if m is not None and not m.is_empty()]
    allbb = np.array([_bbox(m) for m in every])
    lo, hi = allbb[:, :3].min(axis=0), allbb[:, 3:].max(axis=0)
    rep.add(9, "height ≤ max_height", PASS if hi[2] <= sp.max_height + Z_TOL else FAIL,
            height=float(hi[2]), max_height=sp.max_height)
    inside = (lo[0] >= sp.bed_margin - Z_TOL and lo[1] >= sp.bed_margin - Z_TOL
              and hi[0] <= sp.bed_size[0] - sp.bed_margin + Z_TOL and hi[1] <= sp.bed_size[1] - sp.bed_margin + Z_TOL)
    rep.add(9, "footprint within bed minus bed_margin", PASS if inside else FAIL,
            bbox=[round(float(v), 4) for v in (lo[0], lo[1], hi[0], hi[1])], bed=list(sp.bed_size), bed_margin=sp.bed_margin)
    # ---- 10. tower column
    t = st.tower
    if t is None:
        bpl = next((b for b in plan.build_plates if any(x.name == st.name for x in b.stacks)), None)
        ok = bpl is not None and bpl.tower is not None
        rep.add(10, "prime tower: hosted elsewhere on the build plate (see build-plate checks)", PASS if ok else FAIL,
                build_plate=None if bpl is None else bpl.index)
    else:
        proj_all = union2d([m.project() for m in every])
        hit = area(proj_all ^ t.keepout)
        rep.add(10, "proj(everything) ∩ tower keep-out = ∅", PASS if hit < 1e-6 else FAIL, overlap_mm2=hit)
        foot = max(t.width, t.depth) + 2 * t.brim
        need = foot + 2 * sp.tower_clearance
        tower_rect = mf.CrossSection.square((t.width + 2 * t.brim, t.depth + 2 * t.brim)).translate(
            (t.corner[0] - t.brim, t.corner[1] - t.brim))
        clear_rect = offset(tower_rect, sp.tower_clearance)
        hit2 = area(clear_rect ^ proj_all)
        rep.add(10, "tower incl. brim + clearance clear of every part", PASS if hit2 < 1e-6 else FAIL,
                tower_footprint=foot, needed_square=need, free_square=t.keepout_square, overlap_mm2=hit2)
        if t.inside:
            per_level = []
            for i, m in enumerate(plates):
                pr = m.project()
                pbx = pr.bounds()
                e = 1e-6
                surrounded = (pbx[0] <= t.centre[0] - 21 + e and pbx[2] >= t.centre[0] + 21 - e
                              and pbx[1] <= t.centre[1] - 21 + e and pbx[3] >= t.centre[1] + 21 - e)
                if not (surrounded and _enclosed_cell(pr, t.centre) and area(pr ^ t.keepout) < 1e-6):
                    per_level.append(i)
            rep.add(10, "tower cell is a free cell column on every level", PASS if not per_level else FAIL,
                    tower_centre=[round(v, 3) for v in t.centre], cell_index=t.cell_index, bad_levels=per_level)
        else:
            e = sp.tower_edge_margin
            in_bed = _tower_edge_gap(t, sp) >= e - Z_TOL
            rep.add(10, "tower beside the stack, ≥ tower_edge_margin from the bed edge", PASS if in_bed else FAIL,
                    tower_centre=[round(v, 3) for v in t.centre], edge_gap=_tower_edge_gap(t, sp), tower_edge_margin=e)
            brim_hit = area(tower_rect ^ _brim_zone(plates[0], sp))
            rep.add(10, "tower incl. brim clear of the stack's brim (+ 1 mm)", PASS if brim_hit < 1e-6 else FAIL,
                    overlap_mm2=brim_hit, brim_width=sp.brim_width)

    # ---- 11. manifolds valid, plates unchanged
    invalid = [i for i, m in enumerate(every) if m.status() != mf.Error.NoError or m.volume() <= 0]
    rep.add(11, "every part a valid manifold", PASS if not invalid else FAIL, invalid=invalid)
    bp = plan.build_params
    vdiff, xor, mirrored = 0.0, 0.0, []
    for i, lv in enumerate(levels):
        ref = plate_body(lv.plate.desc, bp, lh)
        vdiff = max(vdiff, abs(ref.volume() - plates[i].volume()))
        det = float(np.linalg.det(lv.plate.matrix[:3, :3]))
        if abs(det - 1.0) > 1e-9:
            mirrored.append(i)
        moved = apply_m(ref, lv.plate.matrix)
        if _FULL[0]:
            x = moved.volume() + plates[i].volume() - 2 * _vol_inter(moved, plates[i])
        else:
            # same body, same transform -> identical vertices (independent re-transform of the reference)
            va, _ = mesh_arrays(moved)
            vb, _ = mesh_arrays(plates[i])
            x = 0.0 if (va.shape == vb.shape and np.allclose(va, vb, atol=1e-9)) else math.inf
        xor = max(xor, x)
    rep.add(11, "plate volumes equal their unstacked build_segment volumes", PASS if vdiff < VOL_TOL else FAIL,
            max_volume_diff_mm3=vdiff)
    rep.add(11, "plates are rigid copies of build_segment (det = +1, XOR = 0)",
            PASS if (not mirrored and xor < VOL_TOL) else FAIL, max_xor_mm3=xor, mirrored_levels=mirrored)

    # ---- 14. anchors: PLA columns fused to solid PLA of both plates, at every interface
    if sp.anchors:
        missing, tiny, bad, counts = [], [], [], []
        corner_miss, corner_tiny, corner_d, corner_unprintable = [], [], [], []
        cmax = sp.corner_anchor_max
        ocache = {}
        for i in range(1, len(levels)):
            # every outer corner of the outline both plates share has an anchor (a column of this
            # interface's anchor body, checked below) within corner_anchor_max, from the meshes
            lo_p, up_p = levels[i - 1].plate, levels[i].plate
            okey = (lo_p.desc.key, lo_p.flipped, tuple(np.round(lo_p.matrix[:2, [0, 1, 3]], 6).ravel()),
                    up_p.desc.key, up_p.flipped, tuple(np.round(up_p.matrix[:2, [0, 1, 3]], 6).ravel()))
            if okey not in ocache:
                ocache[okey] = outline_corners(fill_holes(plates[i - 1].project()) ^ fill_holes(plates[i].project()))
            centres = []
            if anchors[i] is not None:
                for comp in anchors[i].decompose():
                    cb = _bbox(comp)
                    centres.append(((cb[0] + cb[3]) / 2, (cb[1] + cb[4]) / 2))
            small_if = any(max(levels[k].plate.desc.size) < ANCHOR_SMALL_PIECE for k in (i - 1, i))
            for (cx, cy) in ocache[okey]:
                d = min((math.hypot(x - cx, y - cy) for x, y in centres), default=math.inf)
                if d <= cmax + 1e-6:
                    corner_d.append(d)
                elif not corner_upper_printable(plates[i].slice(pbb[i][2] + lh / 2), (cx, cy), sp):
                    # the upper plate prints nothing near this corner in its first layer (hollow
                    # rounded drawer corner): no anchor can bond there. WARN, listed per corner
                    corner_unprintable.append({"stack": st.name, "interface": i, "corner": [round(cx, 3), round(cy, 3)]})
                else:
                    (corner_tiny if small_if else corner_miss).append(
                        {"interface": i, "corner": [round(cx, 3), round(cy, 3)],
                         "nearest_anchor_mm": None if d == math.inf else round(d, 2)})
            an = anchors[i]
            counts.append(len(levels[i].anchor_points))
            if an is None:
                # a piece under one full cell both ways (e.g. a 21.5 mm centred half cell: 0.7 mm
                # edge lands only) can have no site for even the 0.9 mm fallback; it barely curls:
                # warning. A long narrow strip (24.5 x 252) does curl: still a failure
                small = any(max(levels[k].plate.desc.size) < ANCHOR_SMALL_PIECE for k in (i - 1, i))
                (tiny if small else missing).append(i)
                continue
            lo_z1, up_z0 = pbb[i - 1][5], pbb[i][2]
            below = plates[i - 1].slice(lo_z1 - lh / 2)          # plate solid under the anchor
            above = plates[i].slice(up_z0 + lh / 2)              # plate solid over the anchor
            above_p, below_p = printable_region(above), printable_region(below)   # what the slicer prints
            for comp in an.decompose():
                cb = _bbox(comp)
                foot = comp.slice((cb[2] + cb[5]) / 2)
                a = area(foot)
                c = [round((cb[0] + cb[3]) / 2, 3), round((cb[1] + cb[4]) / 2, 3)]
                why = []
                # planned diameter of this column (reduced corner anchors: 0.9 mm)
                pts_i, dias_i = levels[i].anchor_points, levels[i].anchor_point_diameters
                if pts_i and len(dias_i) == len(pts_i):
                    j = min(range(len(pts_i)), key=lambda k: math.hypot(pts_i[k][0] - c[0], pts_i[k][1] - c[1]))
                    r = dias_i[j] / 2
                else:
                    r = (levels[i].anchor_diameter or sp.anchor_diameter) / 2
                if abs(cb[2] - lo_z1) > Z_TOL or abs(cb[5] - up_z0) > Z_TOL:
                    why.append(f"z {cb[2]:.3f}-{cb[5]:.3f} is not the separator band {lo_z1:.3f}-{up_z0:.3f}")
                if a < 0.9 * math.pi * r * r:
                    why.append(f"footprint {a:.2f} mm2")
                at_corner = any(math.hypot(c[0] - cx, c[1] - cy) <= cmax + 1e-6 for cx, cy in ocache[okey])
                lim = corner_rule_limits(2 * r, sp)
                for name, sol, sol_p in (("below", below, below_p), ("above", above, above_p)):
                    miss = area(foot - sol)
                    # a corner anchor may stand partly under the upper plate's cell opening or beside
                    # its rounded corner (stacking.CORNER_RULES): its top overlaps >= min_overlap
                    if name == "above" and at_corner and area(foot ^ sol_p) >= lim["min_overlap"] - 1e-3:
                        continue
                    # ... and its foot may overhang the lower plate by <= overhang (>= min_on_lower on it)
                    if (name == "below" and at_corner and area(foot ^ sol_p) >= lim["min_on_lower"] * a - 1e-3
                            and area(foot - offset(sol, lim["overhang"] + 0.01)) < 1e-3):
                        continue
                    if miss > 0.01 * a:
                        why.append(f"{miss:.2f} mm2 not on plate solid {name}")
                if why:
                    bad.append({"interface": i, "centre": c, "why": why})
        rep.add(14, "anchors: every interface has PLA anchors", FAIL if missing else (WARN if tiny else PASS),
                interfaces_without_anchors=missing[:20], small_piece_interfaces_without_anchors=tiny[:20], anchors_per_interface_min=min(counts) if counts else 0,
                anchors_per_interface_max=max(counts) if counts else 0, total=sum(counts))
        rep.add(14, "anchors: every outer corner of every interface has an anchor within corner_anchor_max",
                FAIL if corner_miss else (WARN if (corner_tiny or corner_unprintable) else PASS),
                corners=len(corner_d) + len(corner_miss) + len(corner_tiny) + len(corner_unprintable),
                corners_upper_unprintable=corner_unprintable[:20], n_corners_upper_unprintable=len(corner_unprintable),
                max_corner_distance_mm=round(max(corner_d), 3) if corner_d else None, corner_anchor_max=cmax,
                corners_without_anchor=corner_miss[:10], n_corners_without_anchor=len(corner_miss),
                small_piece_corners_without_anchor=corner_tiny[:10])
        rep.add(14, "anchors: each spans the separator band and stands on / under plate solid",
                PASS if not bad else FAIL, bad=bad[:10], n_bad=len(bad), diameter=sp.anchor_diameter)

    # ---- 13. stability: aspect (warning only)
    if sp.max_stack_aspect and sp.max_stack_aspect > 0:
        fb = union2d([m.project() for m in plates]).bounds()
        aspect = float(hi[2]) / max(min(fb[2] - fb[0], fb[3] - fb[1]), 1e-9)
        rep.add(13, "stack height / smallest footprint side ≤ max_stack_aspect",
                PASS if aspect <= sp.max_stack_aspect + 1e-9 else WARN,
                aspect=aspect, max_stack_aspect=sp.max_stack_aspect, stack=st.name)

    # ---- 12. report
    report = {
        "plates": st.n, "height": st.height, "swaps": st.swaps,
        "separator_volume_mm3": st.volumes.get("separators", 0.0) + st.volumes.get("props_petg", 0.0),
        "grams": {k: round(v, 2) for k, v in st.grams.items()},
        "props": any(lv.props_pla is not None or lv.props_petg is not None for lv in levels),
        "tower": None if t is None else {
            "inside_cell": t.inside, "centre": [round(v, 3) for v in t.centre],
            "corner": [round(v, 3) for v in t.corner], "width": t.width, "depth": t.depth, "brim": t.brim,
            "max_size_incl_brim": _r(t.max_tower_size)},
        "warnings": list(st.warnings),
    }
    return {"name": st.name, "status": rep.status, "checks": rep.items, "report": report}


def layer_tools(stacks) -> dict:
    """layer index -> set of filaments (0 plate PLA, 1 separator PETG) over all stacks of a build
    plate, re-derived from the meshes' z ranges."""
    from collections import defaultdict
    need = defaultdict(set)
    for st in stacks:
        lh = None
        for lv in st.levels:
            bb = _bbox(lv.plate.manifold)
            lh = (lv.plate.z1 - lv.plate.z0) / max(lv.plate.z1_layers - lv.plate.z0_layers, 1)
            for k in range(int(round(bb[2] / lh)), int(round(bb[5] / lh))):
                need[k].add(0)
            for m, tool in ((lv.separator, 1), (lv.props_petg, 1), (lv.props_pla, 0), (lv.anchors, 0)):
                if m is None or m.is_empty():
                    continue
                for comp in m.decompose():      # one z band per component
                    sb = _bbox(comp)
                    for k in range(int(round(sb[2] / lh)), int(round(sb[5] / lh))):
                        need[k].add(tool)
    return need


def check_build_plate(bpl, plan: StackPlan) -> dict:
    sp = plan.stack_params
    rep = _Report()
    stacks = bpl.stacks
    projs = [union2d([m.project() for m in (st.part("plates"), st.part("separator"), st.part("props")) if m is not None])
             for st in stacks]
    # stack vs stack clearance
    worst = math.inf
    for i in range(len(stacks)):
        for j in range(i + 1, len(stacks)):
            a = stacks[i].part("plates")
            b = stacks[j].part("plates")
            worst = min(worst, a.min_gap(b, max(sp.stack_spacing, sp.stack_gap) + 1.0))
            if area(projs[i] ^ projs[j]) > 0:
                worst = 0.0
    rep.add("B1", "stacks on the build plate keep stack_spacing between each other",
            PASS if (worst == math.inf or worst >= sp.stack_spacing - 1e-3) else FAIL,
            min_gap=worst, stack_spacing=sp.stack_spacing, n_stacks=len(stacks))
    if sp.brim_width > 0 and len(stacks) > 1:
        # the packer widens the gap to stack_gap unless that costs a build plate: then the brims of
        # the closest stacks merge into one band (printable, a warning)
        rep.add("B1", "stack brims apart: stacks keep stack_gap (2 x brim_width + 1 mm)",
                PASS if (worst == math.inf or worst >= sp.stack_gap - 1e-3) else WARN,
                min_gap=worst, stack_gap=sp.stack_gap, brim_width=sp.brim_width)
    # footprint
    bbs = np.array([_bbox(m) for st in stacks for m in (st.part("plates"), st.part("separator"), st.part("props"))
                    if m is not None])
    lo, hi = bbs[:, :3].min(axis=0), bbs[:, 3:].max(axis=0)
    inside = (lo[0] >= sp.bed_margin - Z_TOL and lo[1] >= sp.bed_margin - Z_TOL
              and hi[0] <= sp.bed_size[0] - sp.bed_margin + Z_TOL and hi[1] <= sp.bed_size[1] - sp.bed_margin + Z_TOL)
    rep.add("B2", "all stacks within bed minus bed_margin", PASS if inside else FAIL,
            bbox=[round(float(v), 4) for v in (lo[0], lo[1], hi[0], hi[1])])
    if sp.brim_width > 0:
        bw = sp.brim_width
        on_bed = (lo[0] - bw >= -Z_TOL and lo[1] - bw >= -Z_TOL
                  and hi[0] + bw <= sp.bed_size[0] + Z_TOL and hi[1] + bw <= sp.bed_size[1] + Z_TOL)
        rep.add("B2", "stack brims on the bed", PASS if on_bed else FAIL, brim_width=bw,
                edge_gap=float(min(lo[0], lo[1], sp.bed_size[0] - hi[0], sp.bed_size[1] - hi[1]) - bw))
    rep.add("B3", "build plate height ≤ max_height", PASS if hi[2] <= sp.max_height + Z_TOL else FAIL,
            height=float(hi[2]))
    # printer keep-out zones (bed_exclude_area, strips a nozzle cannot reach): no part, no tower
    zones = [tuple(float(v) for v in z) for z in sp.keepouts]
    if zones:
        zcs = union2d([mf.CrossSection.square((z[2] - z[0], z[3] - z[1])).translate((z[0], z[1])) for z in zones])
        hit_parts = area(union2d(projs + [_brim_zone(st.levels[0].plate.manifold, sp, gap=0.0) for st in stacks]) ^ zcs)
        hit_tower = 0.0
        if bpl.tower is not None:
            t = bpl.tower
            hit_tower = area(mf.CrossSection.square((t.width + 2 * t.brim, t.depth + 2 * t.brim)).translate(
                (t.corner[0] - t.brim, t.corner[1] - t.brim)) ^ zcs)
        rep.add("B7", "nothing in the printer's keep-out zones (stacks incl. their brim, prime tower incl. brim)",
                PASS if hit_parts < 1e-6 and hit_tower < 1e-6 else FAIL, zones=[list(z) for z in zones],
                parts_overlap_mm2=hit_parts, tower_overlap_mm2=hit_tower)
    # one tower, clear of every stack
    t = bpl.tower
    if t is None:
        rep.add("B4", "one prime tower, clear of every stack", FAIL, detail="no tower position")
    else:
        allp = union2d(projs)
        tower_rect = mf.CrossSection.square((t.width + 2 * t.brim, t.depth + 2 * t.brim)).translate(
            (t.corner[0] - t.brim, t.corner[1] - t.brim))
        hit = area(offset(tower_rect, sp.tower_clearance) ^ allp)
        hit_k = area(t.keepout ^ allp)
        edge = _tower_edge_gap(t, sp)
        # a tower in a cell column stands inside a plate (outer-only brims never reach it); beside
        # the stacks it keeps tower_edge_margin to the bed edge and stays off every stack's brim
        in_bed = edge >= (0.0 if t.inside else sp.tower_edge_margin) - Z_TOL
        brim_hit = 0.0 if t.inside else area(tower_rect ^ union2d([_brim_zone(st.levels[0].plate.manifold, sp)
                                                                   for st in stacks]))
        rep.add("B4", "one prime tower, clear of every stack and stack brim (incl. its brim + clearance), "
                "≥ tower_edge_margin from the bed edge when beside the stacks",
                PASS if (hit < 1e-6 and hit_k < 1e-6 and in_bed and brim_hit < 1e-6) else FAIL, overlap_mm2=hit,
                keepout_overlap_mm2=hit_k, brim_overlap_mm2=brim_hit, edge_gap=edge,
                inside_cell=t.inside, host=t.host, corner=[round(v, 3) for v in t.corner])
    # interfaces aligned: the only layers needing both filaments are the separator layers of anchored
    # interfaces (PLA anchors in the PETG); swaps from the union of layers
    need = layer_tools(stacks)
    mixed = sorted(k for k, v in need.items() if len(v) > 1)
    anchored = set()
    for st in stacks:
        for lv in st.levels[1:]:
            if lv.anchors is not None and not lv.anchors.is_empty():
                lo = st.levels[lv.index - 1].plate
                anchored |= set(range(lo.z1_layers, lv.plate.z0_layers))
    stray = [k for k in mixed if k not in anchored]
    rep.add("B5", "stacks share the layer grid: only anchored separator layers need both filaments",
            PASS if not stray and set(mixed) == anchored else FAIL,
            mixed_layers=len(mixed), anchored_layers=len(anchored), unexpected_mixed=stray[:10],
            anchored_without_pla=sorted(anchored - set(mixed))[:10])
    swaps = count_swaps(need)
    # closed form for the tallest stack: per interface 2 changes, with anchors in n separator layers
    # n + (n odd) (each layer starts with the loaded filament: 3 layers -> 4, 2 -> 2)
    tall = max(stacks, key=lambda st: st.n)
    formula = sum((lv.separator_layers + lv.separator_layers % 2)
                  if (lv.anchors is not None and not lv.anchors.is_empty()) else 2 for lv in tall.levels[1:])
    rep.add("B6", "swaps per build plate = Σ interfaces (2, anchored: n_sep + n_sep mod 2) (union of layer tools)",
            PASS if (swaps == formula and swaps == bpl.swaps) else FAIL,
            swaps=swaps, expected=formula, planned=bpl.swaps)
    return {"index": bpl.index, "status": rep.status, "stacks": [st.name for st in stacks], "checks": rep.items}


def _anchor_footprint(lv) -> mf.CrossSection:
    if lv.anchors is None or lv.anchors.is_empty():
        return mf.CrossSection()
    bb = _bbox(lv.anchors)
    return lv.anchors.slice((bb[2] + bb[5]) / 2)


def _tower_edge_gap(t, sp) -> float:
    """Smallest distance (mm) from the tower incl. its brim to a bed edge."""
    x0, y0 = t.corner[0] - t.brim, t.corner[1] - t.brim
    x1, y1 = t.corner[0] + t.width + t.brim, t.corner[1] + t.depth + t.brim
    return float(min(x0, y0, sp.bed_size[0] - x1, sp.bed_size[1] - y1))


def _brim_zone(bed_plate, sp, gap: float = 1.0) -> mf.CrossSection:
    """Bed area of a stack's first layer grown by its brim (brim_width) + ``gap``: an outer-only
    brim fills the outline's outside, so the zone is the hole-free outline grown."""
    proj = fill_holes(bed_plate.slice(1e-3)) if bed_plate is not None else None
    if proj is None or area(proj) <= 0:
        return mf.CrossSection()
    return offset(proj, sp.brim_width + gap) if sp.brim_width > 0 else proj


def check_plan(plan: StackPlan, full: bool = False) -> dict:
    """full=False (preview): booleans replaced by exact bounding-box / z-range / vertex arguments
    wherever they are equivalent for bodies built by the engine; full=True (export) also runs the
    3D booleans (plate ∩ separator volumes, XOR against the re-built segment)."""
    _FULL[0] = bool(full)
    stacks = [check_stack(st, plan) for st in plan.stacks]
    plates = [check_build_plate(b, plan) for b in plan.build_plates]
    s = [x["status"] for x in stacks] + [x["status"] for x in plates]
    overall = "FAIL" if "FAIL" in s else "PASS"
    return {"overall": overall, "with_warnings": "WARN" in s, "tip_slice": plan.tip_slice,
            "plate_height": plan.plate_height, "plan_warnings": list(plan.warnings), "stacks": stacks,
            "build_plates": plates, "mode": "full" if full else "fast"}
