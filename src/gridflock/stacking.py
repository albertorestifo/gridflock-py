"""Two-material stacked print (docs/stacking-design.md): PLA plates, PETG separators, one nozzle + AMS.

    sp = StackParams(sets=6)
    result = plan_stacks(params, sp)        # -> StackPlan (stacks -> levels, tower, estimates)

Everything is in bed coordinates (mm, bed origin at the front-left corner, z = 0 on the bed); every
stack is centred on the bed. Plates are the unmodified build_segment() bodies (with the tip slice
that puts their height on the layer grid), moved only by rigid motions: a 180 degree flip about Y
and a z rotation, never a mirror.

Separators are derived from mesh face normals (spec section 2):
    D_if  down-facing faces of the upper plate on its bottom plane     (needs support)
    T     up-facing faces of the lower plate on its top plane           (offers support)
    F     offset(D_if, margin) widened over unsupported spans, clipped to the plate outlines,
          minus the prime-tower keep-out, extruded over exactly the separator layers.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field, fields, replace
from functools import lru_cache

import manifold3d as mf
import numpy as np

from . import constants as C
from . import lightweight
from .geometry import build_segment, cell_center, cell_style, segment_rectangle
from .params import Params, check_supported
from .planning import SegmentDescriptor, plan, plan_layout

EPS = 1e-6
_CIRC = 24  # circular segments for 2D round offsets


# ============================================================================ parameters
@dataclass(frozen=True)
class StackParams:
    """Stacking knobs (spec section 8, with the user's overrides: 3 separator layers)."""
    layer_height: float = 0.2
    first_layer_height: float = 0.2
    group: str = "by_size"              # "by_size": one stack (or more, see caps) per segment size; "all"
    sets: int = 1                       # copies of the whole plate (drawers)
    max_plates_per_stack: int = 0       # 0 = only limited by max_height
    # bed plate upright: its flat underside on the bed (DoD: 8885 mm2 of bed contact instead of the
    # 2647 mm2 of crest lands a flipped plate has; a flipped bed plate's corner lifted on the adhoc
    # 480 x 504 print). Interface 1 is then crest on crest (separator kept on the crest). Not for
    # hollow plates (_placed_stack) and not when the bed piece cannot nest under the next one.
    first_plate_upright: bool = True
    tip_slice: float | None = None      # None = auto (smallest s >= min_edge_land putting H on the grid)
    min_edge_land: float = 0.4
    separator_material: str = "petg"    # "petg" | "support_pla" (informational; filament 2)
    separator_layers: int = 2           # 2 PETG layers: with anchors, 0 extra tool changes (3 cost +2 per interface); reviewed, see docs/stacking-design.md
    separator_layers_bridge: int = 3    # used where the separator bridges an open span
    separator_margin: float = 0.4
    # Breakaway PLA anchors (docs/stacking-design.md section 2a): PLA columns through every separator,
    # fused to the plate below and the plate above, so no plate floats on its PETG and curls loose
    # (adhoc 480 x 504 print 3: plate 2 curled, plate 3 detached). Sites are derived from the meshes:
    # where both plates are solid (>= 2 layers deep) and the separator is, near every outline corner
    # (on each adjacent edge) and every anchor_spacing along the edges.
    anchors: bool = True
    anchor_diameter: float = 1.6        # mm; ~2 mm2 of PLA layer bond: 40-60 N to snap, ~5 N of curl
    anchor_spacing: float = 120.0       # edges longer than this get intermediate anchors
    anchor_edge_clearance: float = 1.0  # anchor edge to the plate outline (edge T-junctions allow <= 1.5)
    anchor_clearance: float = 0.0       # extra gap cut around the anchor out of the PETG separator
    # corner anchors: every outer corner of the interface outline (both plates there) gets an anchor
    # within corner_anchor_max of the corner point, placed first so the spacing merge never drops it.
    # Edge clearance 0 there: an unpadded corner's solid wedge (outline corner to the rounded cell
    # pocket) takes a full 1.6 mm disc touching both outer walls, 1.13 mm from the corner.
    corner_anchors: bool = True
    corner_anchor_max: float = 6.0      # mm, anchor centre to the outline's corner point (check 14 FAIL beyond)
    # corners are where plates lift: a strict corner anchor grows into a pad of about this much PLA
    # (the 1.6 mm disc is 2.0 mm2): the solid under and over the separator around its site, out to
    # at most corner_pad_max_radius (an unpadded corner's wedge: ~4.4 mm2 within 2.5 mm of the corner)
    corner_pad_area: float = 4.5        # mm2; 0 = plain discs
    corner_pad_max_radius: float = 3.0  # mm from the anchor centre
    overhang_angle: float = 47.0        # from vertical; threshold n.z < -sin(angle)
    max_bridge: float = 6.0
    max_cantilever: float = 2.0
    prop_clearance: float = 0.6
    prop_min_width: float = 3.0
    reserve_tower_cell: bool = True
    prefer_tower_outside: bool = True   # tower beside the stacks when the bed has room for it
    tower_cell: tuple | None = None     # (ix, iy): column/row among the stack's common full cells
    tower_near: str = "rear_left"       # rear_left | rear_right | front_left | front_right | center
    tower_clearance: float = 1.5
    tower_width: float = 26.0           # Bambu prime_tower_width (global for the project)
    tower_depth: float | None = None    # slicer-computed; None = assume square (verify by slicing)
    tower_brim: float = 1.0
    tower_outside_margin: float = 8.0   # tower outside the stack: min distance to the stack (> brim_width) and the
                                        # bed edge (bed_margin if larger): tower_gap / tower_edge_margin
    stack_spacing: float = 5.0          # min gap between stacks sharing a build plate; stack_gap widens it to
                                        # 2 x brim_width + 1 unless that costs a build plate
    optimize_segments: bool = True      # segment_strategy="max": search the split for fewest build plates
    max_stack_aspect: float = 3.0       # stack height / smallest footprint side; taller stacks are split
                                        # into side-by-side siblings when that costs no build plate (0 = off)
    plate_print_profile: str = "lean"   # "lean": per-part plate settings verified in
                                        # docs/material-analysis.md (12 % crosshatch sparse infill,
                                        # 3 top layers, no ensure-vertical-shell); "slicer": process defaults
    flush_pla_to_petg: float = 230.0    # mm^3 flushed when switching plates -> separators (Bambu rule)
    flush_petg_to_pla: float = 700.0    # mm^3 flushed when switching separators -> plates (Bambu rule)
    # printer (gridflock.printers): the literal defaults below are the Bambu Lab P2S; use
    # StackParams.for_printer(id, ...) (or "printer" in from_dict) for another printer
    printer: str = "p2s"
    bed_size: tuple = (256.0, 256.0)
    # Kept free along every bed edge: the brim (brim_width) plus BRIM_GAP, so the brim stays 1 mm off
    # the edge (None = brim_width + BRIM_GAP: 6 mm with the 5 mm brim). Real prints (adhoc 480x504,
    # P2S) with plates 2 mm from the edge and no brim lifted at the corners.
    bed_margin: float | None = None
    brim_width: float = 5.0             # outer-only brim on each stack's first layer (0 = no brim)
    max_height: float = 256.0
    keepouts: tuple = ()                # bed rects (x0, y0, x1, y1) no stack / prime tower may touch
    keepout_clearance: float = 1.0      # gap kept to a keep-out zone
    tower_min_depth: tuple | None = None  # (height, min depth) table of the slicer; None = P2S (_TOWER_MIN_DEPTH)
    min_bed_contact: float = 1000.0     # mm^2 of first-layer contact (warning only)
    density_pla: float = 1.24
    density_petg: float = 1.27

    @classmethod
    def from_dict(cls, d: dict | None) -> "StackParams":
        """Keys are field names; "printer" (an id from gridflock.printers) fills bed size, height,
        keep-outs and tower rule from that printer, explicit keys still win."""
        d = dict(d or {})
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(d) - names)
        if unknown:
            raise KeyError(f"unknown stacking parameter(s): {', '.join(unknown)}")
        d = {k: _tuple(v) if isinstance(v, list) else v for k, v in d.items()}
        if "printer" in d:
            return cls.for_printer(d.pop("printer"), **d)
        return cls(**d)

    @classmethod
    def for_printer(cls, printer, **overrides) -> "StackParams":
        """StackParams for a printer (id, name or gridflock.printers.Printer): bed size, height limit
        (lowest nozzle), keep-out zones (bed_exclude_area + strips a nozzle cannot reach) and the
        measured prime-tower depth rule. ``overrides`` win."""
        from .printers import Printer, get_printer
        pr = printer if isinstance(printer, Printer) else get_printer(printer)
        if any(abs(v) > 1e-9 for v in pr.bed_origin):
            raise ValueError(f"{pr.name}: printable area does not start at 0,0 ({pr.bed_origin})")
        kw = {"printer": pr.id, "bed_size": tuple(float(v) for v in pr.bed_size),
              "max_height": float(pr.max_height), "keepouts": tuple(tuple(r) for r in pr.keepouts()),
              "tower_min_depth": tower_rule_for(pr.id)}
        kw.update({k: _tuple(v) if isinstance(v, list) else v for k, v in overrides.items()})
        return cls(**kw)

    def __post_init__(self):
        if self.bed_margin is None:
            object.__setattr__(self, "bed_margin", (self.brim_width if self.brim_width > 0 else 0.0) + BRIM_GAP)

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @property
    def down_threshold(self) -> float:
        return -math.sin(math.radians(self.overhang_angle))

    # Each stack's first layer gets an outer brim of brim_width (job.object_settings_for). Bambu
    # merges the brims of two objects closer than 2 x brim_width into one solid band (5 mm DoD gap:
    # 11 brim lines wall to wall), so the gaps below grow with the brim.
    @property
    def stack_gap(self) -> float:
        """Gap kept between the outlines of two stacks on a build plate (brims stay apart)."""
        return max(self.stack_spacing, 2 * self.brim_width + BRIM_GAP) if self.brim_width > 0 else self.stack_spacing

    @property
    def stack_keepout_clearance(self) -> float:
        """Gap kept between a stack outline and a printer keep-out zone (its brim stays out)."""
        return max(self.keepout_clearance, self.brim_width + BRIM_GAP) if self.brim_width > 0 else self.keepout_clearance

    @property
    def tower_gap(self) -> float:
        """Gap between an outside prime tower (incl. its brim) and a stack outline."""
        return max(self.tower_outside_margin, self.brim_width + BRIM_GAP) if self.brim_width > 0 else self.tower_outside_margin

    @property
    def tower_edge_margin(self) -> float:
        """Gap between an outside prime tower (incl. its brim) and the bed edge: bed_margin at least."""
        return max(self.tower_outside_margin, self.bed_margin)


BRIM_GAP = 1.0   # mm kept free between a stack's brim and a neighbouring brim, tower or keep-out zone


def _tuple(v):
    """JSON lists -> (nested) tuples, so StackParams stays hashable."""
    return tuple(_tuple(x) for x in v) if isinstance(v, (list, tuple)) else v


# ============================================================================ results
@dataclass
class PlacedPlate:
    desc: SegmentDescriptor
    set_index: int
    congruence_class: int
    flipped: bool
    rot: int                    # z rotation (degrees) applied after the flip
    matrix: np.ndarray          # 4x4 segment-local -> bed
    manifold: mf.Manifold
    z0: float
    z1: float
    z0_layers: int
    z1_layers: int
    padding_band: mf.Manifold | None = None   # slicer modifier volume over narrow edge padding (bed frame)

    @property
    def name(self) -> str:
        return f"seg{self.desc.segi[0]}-{self.desc.segi[1]}_set{self.set_index + 1}"


@dataclass
class Level:
    index: int
    plate: PlacedPlate
    separator: mf.Manifold | None = None        # separator under this plate (None for the bed plate)
    separator_footprint: mf.CrossSection | None = None
    separator_layers: int = 0
    sep_z0: float = 0.0
    sep_z1: float = 0.0
    props_pla: mf.Manifold | None = None        # props supporting this plate, PLA bands
    props_petg: mf.Manifold | None = None       # props supporting this plate, PETG bands
    anchors: mf.Manifold | None = None          # PLA anchor columns in the separator under this plate
    anchor_points: list = field(default_factory=list)   # bed xy of each anchor centre
    anchor_diameter: float = 0.0                # as built (smaller than StackParams' only on tiny pieces)
    anchor_corners: list = field(default_factory=list)  # [(outline corner xy, its anchor xy or None, rule, diameter)]
    anchor_point_diameters: list = field(default_factory=list)  # per anchor_points entry (reduced corner anchors: 0.9)
    info: dict = field(default_factory=dict)    # per-interface numbers (areas, warnings)


@dataclass
class Tower:
    inside: bool                 # in a free cell column of the stack (else beside the stack)
    centre: tuple                # bed xy
    corner: tuple                # bed xy of the tower's left-front corner (Bambu wipe_tower_x/y)
    width: float
    depth: float
    brim: float
    keepout: mf.CrossSection     # reserved column, bed to top
    keepout_square: float        # side of the free square around the centre (inside) / reserved size
    max_tower_size: float        # largest tower incl. brim that fits with the clearance
    cell_index: tuple | None = None
    host: str | None = None      # name of the stack whose cell column holds the tower (inside only)


@dataclass
class Stack:
    name: str
    levels: list
    tower: Tower | None
    lattice_step: tuple
    warnings: list = field(default_factory=list)
    height: float = 0.0
    swaps: int = 0
    volumes: dict = field(default_factory=dict)
    grams: dict = field(default_factory=dict)
    build_plate: int = 0                     # index of the Bambu build plate holding this stack
    stack_rotation: int = 0                  # whole-stack z rotation on the build plate (0 / 90)
    position: tuple = (0.0, 0.0)             # bed xy of the stack's bbox centre

    @property
    def n(self) -> int:
        return len(self.levels)

    def part(self, kind: str) -> mf.Manifold | None:
        """Combined body of one part kind: 'plates', 'separator' (incl. PETG prop bands), 'props',
        'padding_band' (slicer modifier volume, see padding_band())."""
        bodies = []
        for lv in self.levels:
            if kind == "plates":
                bodies.append(lv.plate.manifold)
                if lv.anchors is not None and not lv.anchors.is_empty():
                    bodies.append(lv.anchors)   # PLA columns, fused to the plates above and below
            elif kind == "padding_band":
                if lv.plate.padding_band is not None:
                    bodies.append(lv.plate.padding_band)
            elif kind == "separator":
                bodies += [m for m in (lv.separator, lv.props_petg) if m is not None and not m.is_empty()]
            elif kind == "props":
                if lv.props_pla is not None and not lv.props_pla.is_empty():
                    bodies.append(lv.props_pla)
        if not bodies:
            return None
        return mf.Manifold.batch_boolean(bodies, mf.OpType.Add)


@dataclass
class BuildPlate:
    """One Bambu build plate: one or more stacks on a shared layer grid and one prime tower.

    tower is the build plate's single tower (also set on its host stack's ``tower``)."""
    index: int
    stacks: list
    tower: Tower | None
    tower_host: int | None           # index into ``stacks`` of the stack holding the tower, None = beside
    separator_layers: int
    height: float = 0.0
    swaps: int = 0                   # from the union of all stacks' layers
    warnings: list = field(default_factory=list)


@dataclass
class StackPlan:
    params: Params               # gridflock params (as given)
    build_params: Params         # params the plates were built with (tip slice applied)
    stack_params: StackParams
    tip_slice: float
    plate_height: float
    plate_layers: int
    stacks: list
    warnings: list = field(default_factory=list)
    build_plates: list = field(default_factory=list)
    segmentation: dict = field(default_factory=dict)   # strategy and the plan_x / plan_y used
    search: list = field(default_factory=list)         # segmentation candidates (scored), when searched

    def summary(self) -> dict:
        out = {"tip_slice": self.tip_slice, "plate_height": self.plate_height, "plate_layers": self.plate_layers,
               "warnings": list(self.warnings), "stacks": [], "build_plates": [],
               "segmentation": dict(self.segmentation),
               "segmentation_search": [{k: v for k, v in c.items() if k != "packing"} | {"packing": c["packing"]}
                                       for c in self.search]}
        for bpl in self.build_plates:
            t = bpl.tower
            out["build_plates"].append({
                "index": bpl.index, "height": round(bpl.height, 4), "swaps": bpl.swaps,
                "separator_layers": bpl.separator_layers,
                "stacks": [{"name": st.name, "position": [round(v, 3) for v in st.position],
                            "rotation": st.stack_rotation, "plates": st.n, "height": round(st.height, 4)}
                           for st in bpl.stacks],
                "tower": None if t is None else {
                    "inside_cell": t.inside, "host_stack": t.host, "cell_index": t.cell_index,
                    "centre": [round(v, 3) for v in t.centre], "corner": [round(v, 3) for v in t.corner],
                    "width": t.width, "depth": t.depth, "brim": t.brim},
                "warnings": list(bpl.warnings),
            })
        for st in self.stacks:
            t = st.tower
            out["stacks"].append({
                "name": st.name, "plates": st.n, "height": round(st.height, 4), "swaps": st.swaps,
                "build_plate": st.build_plate, "position": [round(v, 3) for v in st.position],
                "aspect": round(st.height / max(min(st.levels[0].plate.desc.size), 1e-9), 3),
                "stack_rotation": st.stack_rotation,
                "segment_size": [round(v, 3) for v in st.levels[0].plate.desc.size],
                "segments": [lv.plate.name for lv in st.levels],
                "rotations": [lv.plate.rot for lv in st.levels],
                "separator_layers": [lv.separator_layers for lv in st.levels[1:]],
                # breakaway PLA anchors: centres (bed xy) per interface (index 0 = under level 1)
                "anchor_diameter": self.stack_params.anchor_diameter if self.stack_params.anchors else None,
                "anchor_diameters": [lv.anchor_diameter for lv in st.levels[1:]],
                "anchor_points": [[[round(v, 3) for v in q] for q in lv.anchor_points] for lv in st.levels[1:]],
                # per interface: [outline corner, its corner anchor (None: none within corner_anchor_max), distance, rule, diameter]
                "corner_anchors": [[[list(c), None if p is None else list(p),
                                     None if p is None else round(math.hypot(p[0] - c[0], p[1] - c[1]), 3), rule, dq]
                                    for c, p, rule, dq in lv.anchor_corners] for lv in st.levels[1:]],
                "anchor_point_diameters": [list(lv.anchor_point_diameters) for lv in st.levels[1:]],
                "grams": {k: round(v, 2) for k, v in st.grams.items()},
                "volumes_mm3": {k: round(v, 1) for k, v in st.volumes.items()},
                "tower": None if t is None else {
                    "inside_cell": t.inside, "cell_index": t.cell_index,
                    "centre": [round(v, 3) for v in t.centre], "corner": [round(v, 3) for v in t.corner],
                    "width": t.width, "depth": t.depth, "brim": t.brim,
                    "free_square": round(t.keepout_square, 3), "max_tower_incl_brim": round(t.max_tower_size, 3)},
                "warnings": list(st.warnings),
            })
        return out


# ============================================================================ small 2D / mesh helpers
def _empty2d() -> mf.CrossSection:
    return mf.CrossSection()


def area(cs: mf.CrossSection | None) -> float:
    return 0.0 if cs is None else float(cs.area())


def union2d(items) -> mf.CrossSection:
    items = [c for c in items if c is not None and not c.is_empty()]
    if not items:
        return _empty2d()
    if len(items) == 1:
        return items[0]
    return mf.CrossSection.batch_boolean(items, mf.OpType.Add)


def fill_holes(cs: mf.CrossSection) -> mf.CrossSection:
    """The region inside the outer contours of cs (holes filled): a plate's outline."""
    if cs is None or cs.is_empty():
        return _empty2d()
    outer = [c for c in cs.to_polygons() if len(c) > 2 and _signed_area(c) > 0]
    return mf.CrossSection(outer, mf.FillRule.Positive) if outer else _empty2d()


def _signed_area(c) -> float:
    a = np.asarray(c, dtype=float)
    return 0.5 * float(np.sum(a[:, 0] * np.roll(a[:, 1], -1) - np.roll(a[:, 0], -1) * a[:, 1]))


def offset(cs: mf.CrossSection, d: float) -> mf.CrossSection:
    if cs.is_empty() or d == 0:
        return cs
    if d < 0:
        # drop sub-micron slivers first: manifold's negative offset of 3e-9 mm wide slivers (left by
        # float32 mesh noise in F - T) returned a 1456 mm2 region instead of nothing (520 x 480
        # lattice at bed centre 199.8, 76.3: check 5 "separator support" failed on a clean stack)
        cs = cs.simplify(1e-6)
        if cs.is_empty():
            return cs
    return cs.offset(d, mf.JoinType.Round, 2.0, _CIRC)


def opening(cs, r):
    return offset(offset(cs, -r), r)


def closing(cs, r):
    return offset(offset(cs, r), -r)


def mat2d(m4: np.ndarray) -> np.ndarray:
    return np.array([[m4[0, 0], m4[0, 1], m4[0, 3]], [m4[1, 0], m4[1, 1], m4[1, 3]]], dtype=float)


def mesh_arrays(m: mf.Manifold):
    mesh = m.to_mesh64()  # double precision: float32 would put z = 33.6 off the layer grid by 2e-6
    return np.asarray(mesh.vert_properties, dtype=float)[:, :3], np.asarray(mesh.tri_verts, dtype=np.int64)


def face_regions(m: mf.Manifold, down_threshold: float, plane_tol: float = 0.01):
    """Classify faces by normal. Returns dict with 2D CrossSections (bed xy) and areas:

    down_bottom  faces with n.z < down_threshold on the body's min-z plane   (D_if, or bed contact)
    down_inner   area of such faces above that plane                         (D_int)
    up_top       faces with n.z > 0.99 on the max-z plane                     (T)
    """
    v, f = mesh_arrays(m)
    if len(f) == 0:
        e = _empty2d()
        return {"down_bottom": e, "down_inner_area": 0.0, "down_inner": e, "up_top": e, "zmin": 0.0, "zmax": 0.0}
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    n = np.cross(b - a, c - a)
    ln = np.linalg.norm(n, axis=1)
    ok = ln > 1e-12
    nz = np.zeros(len(f))
    nz[ok] = n[ok, 2] / ln[ok]
    zmin, zmax = float(v[:, 2].min()), float(v[:, 2].max())
    tz = np.stack([a[:, 2], b[:, 2], c[:, 2]], axis=1)
    on_min = np.all(np.abs(tz - zmin) <= plane_tol, axis=1)
    on_max = np.all(np.abs(tz - zmax) <= plane_tol, axis=1)
    down = ok & (nz < down_threshold)
    up = ok & (nz > 0.99)

    def to_cs(mask, flip):
        idx = np.nonzero(mask)[0]
        if len(idx) == 0:
            return _empty2d()
        tri = np.stack([a[idx, :2], b[idx, :2], c[idx, :2]], axis=1)
        if flip:  # down-facing triangles are clockwise seen from above
            tri = tri[:, ::-1, :]
        cs = mf.CrossSection([t for t in tri], mf.FillRule.Positive)
        # merge coplanar-triangle seams (closing by a tiny offset)
        return cs.offset(1e-4, mf.JoinType.Miter, 2.0).offset(-1e-4, mf.JoinType.Miter, 2.0)

    proj_area = 0.5 * np.abs(n[:, 2])
    inner = down & ~on_min
    return {
        "down_bottom": to_cs(down & on_min, True),
        "down_inner": to_cs(inner, True),
        "down_inner_area": float(proj_area[inner].sum()),
        "up_top": to_cs(up & on_max, False),
        "zmin": zmin, "zmax": zmax,
    }


def horizontal_faces(m: mf.Manifold) -> dict:
    """{z: projected area} of the horizontal faces (|n.z| > 0.99) of a body."""
    v, f = mesh_arrays(m)
    if len(f) == 0:
        return {}
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    n = np.cross(b - a, c - a)
    ln = np.linalg.norm(n, axis=1)
    hz = (ln > 1e-12) & (np.abs(n[:, 2]) > 0.99 * np.maximum(ln, 1e-300))
    out: dict = {}
    for z, ar in zip(np.round((a[hz, 2] + b[hz, 2] + c[hz, 2]) / 3, 9), 0.5 * np.abs(n[hz, 2])):
        out[float(z)] = out.get(float(z), 0.0) + float(ar)
    return out


def horizontal_face_zs(m: mf.Manifold) -> np.ndarray:
    return np.array(sorted(horizontal_faces(m)))


# ============================================================================ transforms
def m_flip_y() -> np.ndarray:
    """Rotation by 180 degrees about Y (x -> -x, z -> -z): a proper rotation, not a mirror."""
    return np.diag([-1.0, 1.0, -1.0, 1.0])


def m_rot_z(deg: int) -> np.ndarray:
    c, s = {0: (1.0, 0.0), 90: (0.0, 1.0), 180: (-1.0, 0.0), 270: (0.0, -1.0)}[deg % 360]
    m = np.eye(4)
    m[0, 0], m[0, 1], m[1, 0], m[1, 1] = c, -s, s, c
    return m


def m_translate(x, y, z) -> np.ndarray:
    m = np.eye(4)
    m[:3, 3] = (x, y, z)
    return m


def apply_m(man: mf.Manifold, m4: np.ndarray) -> mf.Manifold:
    return man.transform(m4[:3, :4])


def apply_m2(cs: mf.CrossSection, m4: np.ndarray) -> mf.CrossSection:
    return cs.transform(mat2d(m4))


# ============================================================================ tip slice
def auto_tip_slice(base_height: float, p: Params, sp: StackParams) -> tuple[float, list]:
    """Smallest s >= 0 with (base_height - s) on the layer grid and a tip cut of at least
    min_edge_land in total: a profile already cut lower (top_slice / plate_top / lattice) needs
    no further slice, so plate_top is the as-printed height. Hollow also needs
    hollow_wall - s >= 2 layers (else the largest s satisfying that, with a warning)."""
    lh = sp.layer_height
    warns = []
    already_cut = max(0.0, C.PROFILE_HEIGHT_RAW + p.extra_height - base_height)
    frac = math.fmod(base_height, lh)
    if abs(frac - lh) < 1e-9:
        frac = 0.0
    cands = [round(frac + k * lh, 9) for k in range(0, int(2.0 / lh) + 2)]
    cands = [s for s in cands if s < base_height - 1.0]

    def hollow_ok(s):
        return (not p.hollow) or (p.hollow_wall - s >= 2 * lh - 1e-9)

    for s in cands:
        if s + already_cut >= sp.min_edge_land - 1e-9 and hollow_ok(s):
            return s, warns
    ok = [s for s in cands if hollow_ok(s) and s > 1e-9]
    if not ok:
        raise ValueError("no tip slice satisfies the layer grid and the hollow roof constraint")
    s = max(ok)
    warns.append(f"tip_slice {s:.3f} < min_edge_land {sp.min_edge_land} (hollow roof constraint "
                 f"hollow_wall - s >= 2 layers wins); edge land is only {s:.3f} mm")
    return s, warns


# ============================================================================ plate bodies
_BODY_CACHE: dict = {}
_BODY_CACHE_MAX = 256

# Edge strips of a critical width (docs/material-analysis.md section 0, "Edge strips"). The solid strip
# between a padded outline edge and the first cell opening (standard: padding + half the 4.3 mm rib;
# hollow with a closed core: the padding, the core starts at the grid line) holds two wall loops on
# each side. When it is 2.6-2.9 mm wide (standard padding 0.48-0.72 mm, hollow 2.65-2.85 mm) the
# ~1 mm left between the inner walls gets 12 % crosshatch only where a line happens to cross it,
# and Bambu closes it under the top skin with one bridge line ALONG the slot: 10-41 mm unsupported
# on every bed position tried (tests/padding_matrix.py; 652 x 316 on A2L / H2S has 0.5 mm padding).
# Narrower strips are walls + gap fill, wider ones get infill lines. Such strips get a slicer
# modifier volume (job.PADDING_BAND_SETTINGS: solid infill), so the slot is filled. The risk window
# below is the failing one with >= 0.3 mm margin each side; outside it the plate is unchanged.
EDGE_STRIP_RIB = C.BASEPLATE_PROFILE[3][0] - C.BASEPLATE_PROFILE[1][0]   # 2.15, half rib beyond the grid line
EDGE_STRIP_RISK = (2.3, 3.2)       # strip widths (mm) that get the modifier; fails seen 2.62-2.88
# band depth beyond the strip. Standard: 0.35 into the cell opening (no material there). Hollow:
# 0.3 short of the core, whose closing skin the modifier must not touch (overlapping it by 0.35 made
# Bambu bridge that skin lengthwise, 34 mm); the slot is in the middle of the strip either way.
PADDING_BAND_MARGIN = {"standard": 0.35, "hollow": -0.3}


def edge_strip_widths(desc: SegmentDescriptor, bp: Params) -> list | None:
    """Solid edge-strip width (mm) of each side N, E, S, W (None: side without padding), or None for
    open-frame padding (lattice / open_frame_padding / hollow_padding = open frame: no solid strip)."""
    q = lightweight.effective_params(bp)
    if (q.lightweight_style == lightweight.STYLE_LATTICE or q.open_frame_padding
            or (q.hollow and q.hollow_padding == C.HOLLOW_PADDING_OPEN_FRAME)):
        return None
    beyond = 0.0 if q.hollow else EDGE_STRIP_RIB
    return [pad + beyond if pad > 0 else None for pad in desc.padding]


def padding_band(desc: SegmentDescriptor, bp: Params) -> mf.CrossSection | None:
    """Segment-local 2D region over every edge strip whose width is within EDGE_STRIP_RISK (strip
    + PADDING_BAND_MARGIN deep), clipped to the outline; None when there is none."""
    widths = edge_strip_widths(desc, bp)
    if widths is None:
        return None
    sx, sy = desc.size
    risky = [w is not None and EDGE_STRIP_RISK[0] <= w <= EDGE_STRIP_RISK[1] for w in widths]
    # a band ends where it meets a wider (not banded) padding strip of the next side: a modifier
    # boundary running through a wide solid region made Bambu bridge along it (Kallax 275 x 307:
    # 6.5 mm padding beside a 1 mm one, 6.5 mm span)
    cut = [w if (w is not None and not r) else 0.0 for w, r in zip(widths, risky)]
    strips = []
    for side, w in enumerate(widths):
        if not risky[side]:
            continue
        w += PADDING_BAND_MARGIN["hollow" if bp.hollow else "standard"]
        y0, y1 = -sy / 2 + cut[C.SOUTH], sy / 2 - cut[C.NORTH]
        x0, x1 = -sx / 2 + cut[C.WEST], sx / 2 - cut[C.EAST]
        if side == C.NORTH:
            strips.append(mf.CrossSection.square((x1 - x0, w)).translate((x0, sy / 2 - w)))
        elif side == C.SOUTH:
            strips.append(mf.CrossSection.square((x1 - x0, w)).translate((x0, -sy / 2)))
        elif side == C.EAST:
            strips.append(mf.CrossSection.square((w, y1 - y0)).translate((sx / 2 - w, y0)))
        else:
            strips.append(mf.CrossSection.square((w, y1 - y0)).translate((-sx / 2, y0)))
    if not strips:
        return None
    band = (segment_rectangle(desc.size, desc.connector, lightweight.effective_params(bp), desc.round_corners)
            ^ union2d(strips))
    return None if band.is_empty() else band


def plate_body(desc: SegmentDescriptor, bp: Params, layer_height: float) -> mf.Manifold:
    """The plate as stacked: build_segment(desc, bp) (segment-local frame, upright), cached.

    Hollow plates additionally get a 2-layer solid cap at the profile tip (the land the plate
    rests on when flipped): upstream's hollow core reaches the tip at the 4-way grid
    intersections, which would leave holes in the land right above the separator. The cap fills
    only the hollow core within 2 layers of the tip (the outer surface is unchanged)."""
    key = (desc.key, bp, round(layer_height, 9))
    m = _BODY_CACHE.get(key)
    if m is not None:
        return m
    m = build_segment(desc, bp)
    if bp.hollow:
        solid = build_segment(desc, bp.replace(hollow=False, remove_bottom_lip=True, hollow_bottom_skin=0))
        bb = m.bounding_box()
        cap_h = 2 * layer_height
        slab = mf.Manifold.cube((bb[3] - bb[0] + 2, bb[4] - bb[1] + 2, cap_h)).translate(
            (bb[0] - 1, bb[1] - 1, bb[5] - cap_h))
        m = mf.Manifold.batch_boolean([m, solid ^ slab], mf.OpType.Add)
    if len(_BODY_CACHE) >= _BODY_CACHE_MAX:
        _BODY_CACHE.pop(next(iter(_BODY_CACHE)))
    _BODY_CACHE[key] = m
    return m


# ============================================================================ local (segment) data
@dataclass
class _Local:
    """Per unique segment: its body in the stacking orientation, origin = segment-local xy, zmin = 0."""
    desc: SegmentDescriptor
    flipped: bool
    base: np.ndarray            # 4x4: segment-local -> this local frame (flip + z shift)
    body: mf.Manifold
    volume: float
    unstacked_volume: float
    proj: mf.CrossSection
    d_if: mf.CrossSection       # down faces on the bottom plane (bed contact for the bed plate)
    d_int_area: float
    top: mf.CrossSection        # up faces on the top plane (T)
    block: tuple                # cell block (xmin, ymin, xmax, ymax), local frame
    full_cells: list            # full 1x1 normal cell centres, local frame
    height: float


def _local(desc: SegmentDescriptor, bp: Params, flipped: bool, sp: StackParams) -> _Local:
    seg = plate_body(desc, bp, sp.layer_height)
    unstacked = seg.volume()
    bb = seg.bounding_box()
    base = m_flip_y() if flipped else np.eye(4)
    zmin = -bb[5] if flipped else bb[2]
    base = m_translate(0, 0, -zmin) @ base
    body = apply_m(seg, base)
    reg = face_regions(body, sp.down_threshold)
    sx, sy = desc.size
    pad = desc.padding
    corners = np.array([[-sx / 2 + pad[C.WEST], -sy / 2 + pad[C.SOUTH], 0, 1],
                        [sx / 2 - pad[C.EAST], sy / 2 - pad[C.NORTH], 0, 1]]).T
    cc = base @ corners
    block = (min(cc[0]), min(cc[1]), max(cc[0]), max(cc[1]))
    cells = []
    for ix in range(len(desc.trace[0])):
        for iy in range(len(desc.trace[1])):
            if desc.trace[0][ix] != 1 or desc.trace[1][iy] != 1:
                continue
            if cell_style(bp, (ix, iy), desc.global_cell_index, desc.global_cell_count) != C.CELL_STYLE_NORMAL:
                continue
            x, y = cell_center(desc.size, desc.trace, desc.padding, (ix, iy))
            q = base @ np.array([x, y, 0, 1.0])
            cells.append((float(q[0]), float(q[1])))
    return _Local(desc=desc, flipped=flipped, base=base, body=body, volume=body.volume(), unstacked_volume=unstacked,
                  proj=body.project(), d_if=reg["down_bottom"], d_int_area=reg["down_inner_area"], top=reg["up_top"],
                  block=block, full_cells=cells, height=reg["zmax"] - reg["zmin"])


def _congruent(a: _Local, b: _Local, rots) -> int | None:
    """Rotation (deg) mapping a onto b exactly (bbox-centred), or None."""
    va = a.body.volume()
    if abs(va - b.body.volume()) > 1e-6 * max(va, 1):
        return None
    bb_b = b.body.bounding_box()
    cb = ((bb_b[0] + bb_b[3]) / 2, (bb_b[1] + bb_b[4]) / 2)
    for r in rots:
        m = apply_m(a.body, m_rot_z(r))
        bb = m.bounding_box()
        if abs((bb[3] - bb[0]) - (bb_b[3] - bb_b[0])) > 1e-6 or abs((bb[4] - bb[1]) - (bb_b[4] - bb_b[1])) > 1e-6:
            continue
        dx, dy = cb[0] - (bb[0] + bb[3]) / 2, cb[1] - (bb[1] + bb[4]) / 2
        # cheap 2D rejection first: the footprints of congruent plates coincide (mirror images,
        # e.g. a rounded SW vs NW corner, differ here)
        pa = a.proj.rotate(float(r)).translate((dx, dy)) if r else a.proj.translate((dx, dy))
        if area(pa ^ b.proj) < area(b.proj) - 1e-6 * max(area(b.proj), 1):
            continue
        m = m.translate((dx, dy, 0))
        x = (m ^ b.body).volume()
        if abs(x - va) <= 1e-6 * max(va, 1):
            return r
    return None


# ============================================================================ planning
def _allowed_rots(local: _Local, ref_dims: tuple) -> list:
    """0/180 always; 90/270 when the cell block is square or the plate only matches the one below
    turned by 90 degrees (same size, swapped axes)."""
    bb = local.body.bounding_box()
    dx, dy = bb[3] - bb[0], bb[4] - bb[1]
    bw, bh = local.block[2] - local.block[0], local.block[3] - local.block[1]
    if abs(bw - bh) < 1e-6:
        return [0, 180, 90, 270]
    same = abs(dx - ref_dims[0]) < 1e-6 and abs(dy - ref_dims[1]) < 1e-6
    swapped = abs(dx - ref_dims[1]) < 1e-6 and abs(dy - ref_dims[0]) < 1e-6
    if swapped and not same:
        return [90, 270]
    return [0, 180]


def _block_after(local: _Local, rot: int):
    m = m_rot_z(rot)
    x0, y0, x1, y1 = local.block
    pts = m @ np.array([[x0, y0, 0, 1], [x1, y1, 0, 1]], dtype=float).T
    return (min(pts[0]), min(pts[1]), max(pts[0]), max(pts[1]))


def _tip_and_build_params(p: Params, sp: StackParams, descs) -> tuple:
    p0 = p.replace(stacked_print=False)
    # every segment spans the same z range: measure the smallest one
    d0 = min(descs, key=lambda d: d.size[0] * d.size[1])
    bb0 = build_segment(d0, p0).bounding_box()
    base_h = bb0[5] - bb0[2]
    warns = []
    if sp.tip_slice is None:
        s, warns = auto_tip_slice(base_h, p0, sp)
    else:
        s = float(sp.tip_slice)
    bp = p0.replace(stacked_print=True, stacked_print_slice=s)
    bb1 = build_segment(d0, bp).bounding_box()
    h = bb1[5] - bb1[2]
    if abs(h - (base_h - s)) > 1e-6:
        raise ValueError(f"tip slice {s} did not change the plate height as expected ({base_h} -> {h}); "
                         "a geometry option overrides stacked_print_slice")
    layers = h / sp.layer_height
    if abs(layers - round(layers)) > 1e-6:
        warns.append(f"plate height {h:.4f} is not a multiple of the layer height {sp.layer_height}; "
                     "the separator above each plate absorbs the remainder")
    return s, bp, h, warns


def outline_violations(plan: StackPlan) -> int:
    """Interfaces where a plate stands past the outline of the plate below (props or not)."""
    return sum(1 for st in plan.stacks for lv in st.levels[1:]
               if lv.info.get("outside_lower_outline_area", 0.0) > 1e-3)


def plan_stacks(params, sp: StackParams | dict | None = None) -> StackPlan:
    """Plan every stack and pack the stacks onto as few build plates as possible.

    segment_strategy="max" without an explicit segment_plan_x/y: the segmentation is searched
    (planning.axis_split_options per axis) and the candidate with the fewest build plates wins,
    then the fewest stacks / segments, then the lowest max stack height / fewest swaps.

    Padding side (segment_strategy="max"): with the padding split over both sides of an axis,
    same-size pieces from opposite ends carry it on mirrored sides, and rotations 0 / 180 cannot
    line them up: the upper one's padding strip stands past the plate below (outline_violations).
    Then the grid is also tried at alignment 0 and 1 on that axis (all padding on one side: where
    the grid sits within the drawer's margin does not matter), and the plan with the fewest build
    plates, then outline violations, then aspect violations wins; ties keep the given alignment.
    """
    p = params if isinstance(params, Params) else Params.from_dict(params)
    sp = sp if isinstance(sp, StackParams) else StackParams.from_dict(sp)
    searchable = p.segment_strategy == "max" and not p.segment_plan_x and not p.segment_plan_y
    try:
        best, err = _plan_stacks_once(p, sp), None
    except ValueError as e:     # e.g. the props a mirrored padding needs push a stack off the bed
        if not searchable:
            raise
        best, err = None, e
    if not searchable or (best is not None and outline_violations(best) == 0):
        return best

    def key(pl):
        # outline violations before aspect warnings: a violation is propped, and the prop's 0.6 mm
        # channel beside the plate below got a 90 mm lengthwise PETG bridge (A1 mini 352 x 176,
        # bed_margin 10: slice FAIL), while an aspect a little over max_stack_aspect only warns
        n_aspect = sum(1 for w in pl.warnings if "max_stack_aspect" in w)
        return (len(pl.build_plates), outline_violations(pl), n_aspect)

    al = tuple(p.alignment)
    lay = plan_layout(p.replace(stacked_print=False))
    pad = lay.plate_padding
    axes = [[al[0]] + ([0.0, 1.0] if pad[C.WEST] > 0 and pad[C.EAST] > 0 else []),
            [al[1]] + ([0.0, 1.0] if pad[C.SOUTH] > 0 and pad[C.NORTH] > 0 else [])]
    best_key = key(best) if best is not None else (math.inf,)
    for ax in axes[0]:
        for ay in axes[1]:
            if (ax, ay) == al:
                continue
            try:
                pl = _plan_stacks_once(p.replace(alignment=(ax, ay)), sp)
            except ValueError:
                continue
            k = key(pl)
            if k < best_key:
                best, best_key = pl, k
                best.warnings.append(f"alignment {list(al)} -> {[ax, ay]}: padding on one side so same-size "
                                     "pieces nest (no plate edge past the plate below)")
    if best is None:
        raise err
    return best


def _plan_stacks_once(p: Params, sp: StackParams) -> StackPlan:
    check_supported(p)
    if sp.sets < 1:
        raise ValueError("sets must be >= 1")
    lh = sp.layer_height
    p_plan = p.replace(stacked_print=False)
    if p.segment_strategy == "max":
        # segments must fit what the packer allows: the stacking bed minus bed_margin on each side
        p_plan = p_plan.replace(bed_size=tuple(sp.bed_size),
                                segment_bed_margin=max(p.segment_bed_margin, 2 * sp.bed_margin))
    try:
        descs = plan(p_plan)
    except ValueError as e:
        raise ValueError(f"no segmentation fits the {sp.bed_size[0]:g} x {sp.bed_size[1]:g} mm bed "
                         f"(bed_margin {sp.bed_margin:g}): {e}") from e
    # lightweight hook: hollow plates get a closed bottom skin (flipped, it becomes the top the
    # next separator rests on); a no-op for every other style
    s, bp, H, warns = _tip_and_build_params(lightweight.for_stacking(p), sp, descs)
    H_layers = int(math.ceil(H / lh - 1e-6))
    cap = _height_cap(sp, H_layers)

    search = []
    chosen = None
    if (p.segment_strategy == "max" and sp.optimize_segments and not p.segment_plan_x and not p.segment_plan_y):
        search = search_segmentation(p_plan, sp, H_layers, cap)
        chosen = next(c for c in search if c["chosen"])
        p_plan = p_plan.replace(segment_plan_x=tuple(chosen["plan_x"]), segment_plan_y=tuple(chosen["plan_y"]))
        descs = plan(p_plan)
        bp = bp.replace(segment_plan_x=p_plan.segment_plan_x, segment_plan_y=p_plan.segment_plan_y)
    lay = plan_layout(p_plan)

    # unique local bodies (both orientations used: flipped always, upright for the bed plate on request)
    cache: dict = {}

    def local(d, flipped):
        k = (d.key, flipped)
        if k not in cache:
            cache[k] = _local(d, bp, flipped, sp)
        return cache[k]

    # ---- congruence classes (rigid motion only)
    classes: list = []
    cls_of: dict = {}
    for d in descs:
        L = local(d, True)
        bb = L.body.bounding_box()
        dims = (bb[3] - bb[0], bb[4] - bb[1])
        rots = [0, 180] + ([90, 270] if abs(dims[0] - dims[1]) < 1e-6 else [])
        for ci, rep in enumerate(classes):
            if _congruent(L, rep, rots) is not None:
                cls_of[d.key] = ci
                break
        else:
            cls_of[d.key] = len(classes)
            classes.append(L)

    # ---- grouping into stacks
    preps = []
    chunks, _r, _b, violations = chunk_and_pack(descs, sp, cap, H_layers)
    for v in violations:
        warns.append(f"stack of {v['plates']} x {v['size'][0]:g}x{v['size'][1]:g} mm is {v['height']:g} mm tall: "
                     f"aspect {v['aspect']:.2f} > max_stack_aspect {sp.max_stack_aspect:g} (splitting it would "
                     "need another build plate); PLA/PETG interfaces hold by friction only")
    for key, chunk in chunks:
        # containment first: the larger outline (fewer rounded drawer corners) lower, so a square
        # corner never stands on a rounded one; then the existing order (more material lower)
        items = sorted(chunk, key=lambda it: (-round(area(outline2d(it[0], bp)), 3),
                                              -round(local(it[0], True).proj.area(), 3), cls_of[it[0].key], it[1]))
        name = f"stack{len(preps) + 1}" + ("" if key == "all" else f"_{items[0][0].size[0]:g}x{items[0][0].size[1]:g}")
        preps.append(_prepare_stack(name, items, local, sp, bp))

    # ---- pack stacks onto build plates
    rects = [(pr["dims"][0], pr["dims"][1], bool(pr["has_cell"]), pr["n"], _stack_height(pr["n"], H_layers, sp))
             for pr in preps]
    bins = pack_stacks(rects, sp)
    stacks, plates = [], []
    for bi, b in enumerate(bins):
        members = []
        for (idx, cx, cy, rot) in b["items"]:
            members.append((preps[idx], cx, cy, rot))
        bplate = _build_plate(bi, members, local, cls_of, bp, sp, H_layers)
        plates.append(bplate)
        stacks += bplate.stacks
    return StackPlan(params=p, build_params=bp, stack_params=sp, tip_slice=s, plate_height=H,
                     plate_layers=H_layers, stacks=stacks, warnings=warns, build_plates=plates,
                     segmentation={"strategy": p.segment_strategy, "plan_x": list(lay.plan_x),
                                   "plan_y": list(lay.plans_y[0]), "searched": bool(search)},
                     search=search)


def plan_custom_stack(pieces, params, sp: StackParams | dict | None = None, name: str = "custom") -> StackPlan:
    """One stack of explicitly listed pieces, bottom to top, on one build plate.

    pieces: [(SegmentDescriptor, count), ...] in stacking order (bottom first). Descriptors come
    from plan(params) and may be modified (e.g. dataclasses.replace(desc, connector=...) to round
    extra outline corners). Every piece is flipped, tip-sliced and lattice-aligned on the piece
    below exactly as plan_stacks does (rotation / anchoring with the least unsupported land);
    separators, props, prime tower and checks are the generic ones. sp.sets is ignored."""
    p = params if isinstance(params, Params) else Params.from_dict(params)
    sp = sp if isinstance(sp, StackParams) else StackParams.from_dict(sp)
    check_supported(p)
    lh = sp.layer_height
    descs = []
    for d, n in pieces:
        if n < 1:
            raise ValueError("piece counts must be >= 1")
        if d not in descs:
            descs.append(d)
    s, bp, H, warns = _tip_and_build_params(lightweight.for_stacking(p.replace(stacked_print=False)), sp, descs)
    H_layers = int(math.ceil(H / lh - 1e-6))
    n_total = sum(n for _, n in pieces)
    if n_total > _height_cap(sp, H_layers):
        raise ValueError(f"{n_total} plates exceed max_height {sp.max_height:g} mm")
    cache: dict = {}

    def local(d, flipped):
        k = (d.key, flipped)
        if k not in cache:
            cache[k] = _local(d, bp, flipped, sp)
        return cache[k]

    cls_of, classes = {}, []
    for d in descs:
        L = local(d, True)
        for ci, rep in enumerate(classes):
            if _congruent(L, rep, [0, 180]) is not None:
                cls_of[d.key] = ci
                break
        else:
            cls_of[d.key] = len(classes)
            classes.append(L)
    items = [(d, si) for d, n in pieces for si in range(n)]
    pr = _prepare_stack(name, items, local, sp, bp, reorder=False)   # the listed order is kept
    rect = (pr["dims"][0], pr["dims"][1], bool(pr["has_cell"]), pr["n"], _stack_height(pr["n"], H_layers, sp))
    bins = pack_stacks([rect], sp)
    (idx, cx, cy, rot), = bins[0]["items"]
    bplate = _build_plate(0, [(pr, cx, cy, rot)], local, cls_of, bp, sp, H_layers)
    aspect = stack_aspect(rect)
    if sp.max_stack_aspect and aspect > sp.max_stack_aspect:
        warns.append(f"custom stack aspect {aspect:.2f} > max_stack_aspect {sp.max_stack_aspect:g}")
    return StackPlan(params=p, build_params=bp, stack_params=sp, tip_slice=s, plate_height=H,
                     plate_layers=H_layers, stacks=list(bplate.stacks), warnings=warns, build_plates=[bplate],
                     segmentation={"strategy": "custom", "pieces": [
                         {"segi": list(d.segi), "size": [round(v, 3) for v in d.size],
                          "connector": list(d.connector), "count": n} for d, n in pieces]})


def _height_cap(sp: StackParams, H_layers: int) -> int:
    lh = sp.layer_height
    n = max(sp.separator_layers_bridge, sp.separator_layers)
    n_height = int((sp.max_height + n * lh + 1e-9) // (H_layers * lh + n * lh))
    cap = n_height if sp.max_plates_per_stack <= 0 else min(n_height, sp.max_plates_per_stack)
    if cap < 1:
        raise ValueError("a single plate does not fit max_height")
    return cap


def _stack_chunks(descs, sp: StackParams, cap: int):
    """[(group key, [(desc, set_index), ...]), ...]: one stack per size (x sets), split by the cap."""
    groups: dict = {}
    for d in descs:
        key = "all" if sp.group == "all" else tuple(sorted((round(d.size[0], 3), round(d.size[1], 3)), reverse=True))
        groups.setdefault(key, []).append(d)
    out = []
    for key, gdescs in sorted(groups.items(), key=lambda kv: -max(d.size[0] * d.size[1] for d in kv[1])):
        items = [(d, si) for d in gdescs for si in range(sp.sets)]
        k = -(-len(items) // cap)
        sizes = [len(items) // k + (1 if i < len(items) % k else 0) for i in range(k)]
        pos = 0
        for n in sizes:
            out.append((key, items[pos:pos + n]))
            pos += n
    return out


def _chunk_rects(chunks, sp, H_layers):
    rects = []
    for key, items in chunks:
        w = max(it[0].size[0] for it in items)
        h = max(it[0].size[1] for it in items)
        rects.append((w, h, any(_has_full_cell(it[0]) for it in items), len(items),
                      _stack_height(len(items), H_layers, sp)))
    return rects


def stack_aspect(rect) -> float:
    """height / smallest footprint side of a (w, h, has_cell, n, height) stack rect."""
    return rect[4] / max(min(rect[0], rect[1]), 1e-9)


def _split_chunk(chunk, k):
    key, items = chunk
    n = len(items)
    sizes = [n // k + (1 if i < n % k else 0) for i in range(k)]
    out, pos = [], 0
    for c in sizes:
        if c:
            out.append((key, items[pos:pos + c]))
        pos += c
    return out


def chunk_and_pack(descs, sp: StackParams, cap: int, H_layers: int):
    """Stacks (chunks of (desc, set)) for these segments and their packing onto build plates.

    Stacks taller than max_stack_aspect x their smallest footprint side are split into k shorter
    siblings (same segments, same layer grid) when that does not add a build plate; otherwise they
    stay and are returned as aspect violations. Footprints are the segment bboxes (no geometry).
    Returns (chunks, rects, bins, violations). Raises ValueError if a stack cannot be packed."""
    chunks = _stack_chunks(descs, sp, cap)
    rects = _chunk_rects(chunks, sp, H_layers)
    bins = pack_stacks(rects, sp)
    a_max = sp.max_stack_aspect
    if a_max and a_max > 0:
        def k_needed(ch):
            n = len(ch[1])
            r = _chunk_rects([ch], sp, H_layers)[0]
            for k in range(2, n + 1):
                m = -(-n // k)
                if stack_aspect(r[:3] + (m, _stack_height(m, H_layers, sp))) <= a_max + 1e-9:
                    return k
            return n

        def try_split(cur, which):
            new = []
            for i, ch in enumerate(cur):
                new += _split_chunk(ch, k_needed(ch)) if i in which else [ch]
            nr = _chunk_rects(new, sp, H_layers)
            try:
                nb = pack_stacks(nr, sp)
            except ValueError:
                return None
            return new, nr, nb

        bad = [i for i, r in enumerate(rects) if stack_aspect(r) > a_max + 1e-9]
        if bad:
            res = try_split(chunks, set(bad))
            if res is not None and len(res[2]) <= len(bins):
                chunks, rects, bins = res
            else:   # one stack at a time, worst first
                tried = set()
                while True:
                    cand = [i for i, r in enumerate(rects)
                            if stack_aspect(r) > a_max + 1e-9 and id(chunks[i]) not in tried]
                    if not cand:
                        break
                    i = max(cand, key=lambda i: stack_aspect(rects[i]))
                    tried.add(id(chunks[i]))
                    res = try_split(chunks, {i})
                    if res is not None and len(res[2]) <= len(bins):
                        chunks, rects, bins = res
    violations = [{"size": [round(r[0], 3), round(r[1], 3)], "plates": r[3], "height": round(r[4], 3),
                   "aspect": round(stack_aspect(r), 3)}
                  for r in rects if a_max and a_max > 0 and stack_aspect(r) > a_max + 1e-9]
    return chunks, rects, bins, violations


def _stack_height(n: int, H_layers: int, sp: StackParams) -> float:
    """Planned height of an n-plate stack (separators at the larger of the two layer counts)."""
    nsep = max(sp.separator_layers, sp.separator_layers_bridge)
    return round((n * H_layers + (n - 1) * nsep) * sp.layer_height, 9)


def _has_full_cell(d: SegmentDescriptor) -> bool:
    return any(t == 1 for t in d.trace[0]) and any(t == 1 for t in d.trace[1])


# ============================================================================ segmentation search
def search_segmentation(p: Params, sp: StackParams, H_layers: int, cap: int) -> list:
    """Every candidate split (both axes), scored by packing its stacks onto build plates.

    Score (lower is better): (build plates, aspect violations, -largest segment area, -(largest
    x size + largest y size), segments, stacks, max stack height, swaps).
    Stack footprints are the segment bboxes; heights N*H + (N-1)*n*lh. Cheap: no geometry.
    """
    from .planning import axis_split_options
    from . import constants as _C
    lay = plan_layout(p)
    gt = lay.global_trace
    pad = lay.plate_padding
    DIMS = _C.BASEPLATE_DIMENSIONS
    cm = max(_C.INTERSECTION_PUZZLE_MARGIN if p.connector_intersection_puzzle else 0,
             p.edge_puzzle_dim_c[1] + p.edge_puzzle_dim[1] if p.connector_edge_puzzle else 0)
    usable = ((p.bed_size[0] - cm - p.segment_bed_margin) / DIMS[0], (p.bed_size[1] - cm - p.segment_bed_margin) / DIMS[1])
    xs = axis_split_options(list(gt[0]), usable[0], pad[_C.WEST] / DIMS[0], pad[_C.EAST] / DIMS[0])
    ys = axis_split_options(list(gt[1]), usable[1], pad[_C.SOUTH] / DIMS[1], pad[_C.NORTH] / DIMS[1])
    lh = sp.layer_height
    n_sep = sp.separator_layers
    cands = []
    for px in xs:
        for py in ys:
            q = p.replace(segment_plan_x=tuple(px), segment_plan_y=tuple(py))
            try:
                descs = plan(q)
            except ValueError:
                continue
            try:
                chunks, rects, bins, violations = chunk_and_pack(descs, sp, cap, H_layers)
            except ValueError:
                continue   # a stack does not fit the bed: candidate scored out
            heights = [r[3] * H_layers * lh + (r[3] - 1) * n_sep * lh for r in rects]
            swaps = sum(2 * (max(rects[i][3] for (i, *_r) in b["items"]) - 1) for b in bins)
            short, long_ = sorted(sp.bed_size)
            fits = all(min(r[0], r[1]) <= short - 2 * sp.bed_margin + 1e-9 and max(r[0], r[1]) <= long_ - 2 * sp.bed_margin + 1e-9
                       for r in rects)
            biggest = max(d.size[0] * d.size[1] for d in descs)
            # user priorities: fewest build plates, then the biggest pieces that fit the bed
            axes = max(d.size[0] for d in descs) + max(d.size[1] for d in descs)
            score = (len(bins), len(violations), -round(biggest, 3), -round(axes, 3), len(descs), len(rects),
                     round(max(heights), 4), swaps)
            cands.append({
                "plan_x": list(px), "plan_y": list(py), "segments": len(descs),
                "segment_sizes": sorted({(round(d.size[0], 3), round(d.size[1], 3)) for d in descs}, reverse=True),
                "stacks": [{"size": [round(r[0], 3), round(r[1], 3)], "plates": r[3]} for r in rects],
                "build_plates": len(bins), "max_height": round(max(heights), 4), "swaps": swaps,
                "max_aspect": round(max(stack_aspect(r) for r in rects), 3), "aspect_violations": len(violations),
                "packing": [[{"stack": i, "centre": [round(cx, 3), round(cy, 3)], "rotation": rot}
                             for (i, cx, cy, rot) in b["items"]] for b in bins],
                "score": list(score), "valid": fits and all(len(b["items"]) for b in bins), "chosen": False,
            })
    cands.sort(key=lambda c: (not c["valid"], c["score"]))
    if not cands or not any(c["valid"] for c in cands):
        raise ValueError(f"no segmentation fits the {sp.bed_size[0]:g} x {sp.bed_size[1]:g} mm bed "
                         f"(bed_margin {sp.bed_margin:g}, stack_spacing {sp.stack_spacing:g}); "
                         "check plate_size / bed_size")
    cands[0]["chosen"] = True
    for i, c in enumerate(cands):
        c["rank"] = i + 1
    return cands


# ============================================================================ build-plate packing
# Bambu Studio enlarges the prime tower's depth (Y) with the print height for stability. Measured
# on P2S / Bambu Studio 02.0x with this exporter (width 26, brim 1): depth 26 up to 143 mm, 29.6 mm
# at 172 mm, 35.4 mm at 215 mm -> a minimum depth of 20 mm at 100 mm rising linearly to 40 mm at
# 250 mm (Bambu's min-depth-per-height table); beyond the measured range the last slope is kept.
_TOWER_MIN_DEPTH = ((0.0, 0.0), (5.0, 5.0), (100.0, 20.0), (250.0, 40.0), (350.0, 60.0))
# free square of a cell column (r 1.15 corners, with lip): what the packer assumes before geometry
CELL_FREE_SQUARE = 35.6


# Per-printer tables; a printer not listed uses the P2S table. Re-measured by slicing 126 x 126 mm
# stacks of 21 / 36 / 45 plates (100.2 / 172.2 / 215.4 mm; README "Printers"): tower body depth
# 25.8 / 29.4 / 35.2 mm on A1, A1 mini (to 172 mm), A2L, X1 Carbon and H2S, the same as on P2S (H2S
# is shallower, 21.3 mm, below 100 mm), so every single-nozzle printer uses the P2S rule:
# the slicer's table (WipeTower::min_depth_per_height) is not per printer. X1 / P1 G-code is shifted
# by their extruder_offset (0, 2); job.analyse_gcode adds it back, the tower itself is not offset.
TOWER_RULES: dict = {}


def tower_rule_for(printer_id: str):
    """Measured (height, min depth) table for a printer, None = the P2S table."""
    return TOWER_RULES.get(printer_id)


def bambu_min_tower_depth(height: float, table=None) -> float:
    pts = table or _TOWER_MIN_DEPTH
    for (h0, d0), (h1, d1) in zip(pts, pts[1:]):
        if height <= h1:
            return d0 + (d1 - d0) * (height - h0) / (h1 - h0)
    (h0, d0), (h1, d1) = pts[-2], pts[-1]
    return d1 + (d1 - d0) * (height - h1) / (h1 - h0)


def tower_size(sp: StackParams, height: float) -> tuple:
    """(width, depth) of the prime tower body the slicer will print for a plate this tall."""
    w = sp.tower_width
    d = sp.tower_depth if sp.tower_depth is not None else w
    return w, max(d, bambu_min_tower_depth(height, sp.tower_min_depth))


def _tower_box(sp: StackParams, height: float = 0.0):
    w, d = tower_size(sp, height)
    return w + 2 * sp.tower_brim, d + 2 * sp.tower_brim


def tower_fits_cell(sp: StackParams, height: float, free_square: float = CELL_FREE_SQUARE) -> bool:
    w, d = tower_size(sp, height)
    return max(w, d) + 2 * sp.tower_brim + 2 * sp.tower_clearance <= free_square + 1e-9


def pack_stacks(rects, sp: StackParams) -> list:
    """First-fit-decreasing bottom-left packing of stack footprints onto build plates.

    rects: [(w, h, has_full_cell, n_plates, height_mm)]. A stack may turn by 90 degrees. Stacks keep
    StackParams.stack_gap between each other (stack_spacing, widened so neighbouring brims stay
    apart) and bed_margin to the bed edge. When the wider gap costs a build plate, stack_spacing is
    used instead (fewest build plates first; the brims of close stacks then merge, check B1 warns).
    A plate where no stack offers a full cell column also needs free space for the prime tower
    (tower_gap to the stacks, tower_edge_margin to the bed edge).
    Returns [{"items": [(rect index, centre x, centre y, rotation)], "tower_box": (x0, y0, x1, y1)|None,
    "gap": stack gap used}]. The arrangement is centred on the bed.
    """
    wide = _pack_stacks(rects, sp, sp.stack_gap)
    if sp.stack_gap > sp.stack_spacing + 1e-9:
        try:
            narrow = _pack_stacks(rects, sp, sp.stack_spacing)
        except ValueError:
            narrow = None
        if narrow is not None and len(narrow) < len(wide):
            return narrow
    return wide


def _pack_stacks(rects, sp: StackParams, gap: float) -> list:
    W, D = sp.bed_size
    m = sp.bed_margin
    tm, te = sp.tower_gap, sp.tower_edge_margin
    zones = [tuple(float(v) for v in z) for z in sp.keepouts]   # printer keep-outs (empty on P2S)
    zc, zcs = sp.keepout_clearance, sp.stack_keepout_clearance   # tower / stack (+ brim) to a zone

    def in_zone(r, c):
        return any(overlaps(r, z, c) for z in zones)

    def bin_height(boxes):
        return max((rects[b[0]][4] if len(rects[b[0]]) > 4 else 0.0) for b in boxes) if boxes else 0.0

    def has_host(boxes):
        # a stack with a full cell column can host the tower only while the slicer's tower
        # (which deepens with the plate height) still fits a cell
        return any(rects[b[0]][2] for b in boxes) and tower_fits_cell(sp, bin_height(boxes))
    order = sorted(range(len(rects)), key=lambda i: (-(rects[i][0] * rects[i][1]), i))
    bins = []   # each: {"boxes": [(i, x0, y0, x1, y1, rot)]}

    def overlaps(a, b, g):
        return not (a[2] + g <= b[0] + 1e-9 or b[2] + g <= a[0] + 1e-9 or a[3] + g <= b[1] + 1e-9 or b[3] + g <= a[1] + 1e-9)

    def place(boxes, w, h, g, edge):
        pts = {(edge, edge)}
        for b in boxes:
            pts |= {(b[2] + g, b[1]), (b[0], b[3] + g), (b[2] + g, edge), (edge, b[3] + g)}
        for z in zones:
            xs = {edge} | {b[0] for b in boxes} | {b[2] + g for b in boxes}
            ys = {edge} | {b[1] for b in boxes} | {b[3] + g for b in boxes}
            pts |= {(z[2] + zcs, y) for y in ys} | {(x, z[3] + zcs) for x in xs}
        for (x, y) in sorted(pts, key=lambda t: (t[1], t[0])):
            r = (x, y, x + w, y + h)
            if r[0] < edge - 1e-9 or r[1] < edge - 1e-9 or r[2] > W - edge + 1e-9 or r[3] > D - edge + 1e-9:
                continue
            if all(not overlaps(r, b, g) for b in boxes) and not in_zone(r, zcs):
                return r
        return None

    def tower_spot(boxes):
        tw, td = _tower_box(sp, bin_height(boxes))
        rs = [b[1:5] for b in boxes]
        pts = {(te, te), (W - te - tw, te), (te, D - te - td), (W - te - tw, D - te - td)}
        for b in rs:
            pts |= {(b[2] + tm, b[1]), (b[0], b[3] + tm), (b[0] - tm - tw, b[1]), (b[0], b[1] - tm - td),
                    (b[2] + tm, te), (te, b[3] + tm)}
        for z in zones:
            pts |= {(z[2] + zc, te), (te, z[3] + zc), (z[2] + zc, z[1]), (z[0], z[3] + zc),
                    (z[0] - zc - tw, te), (te, z[1] - zc - td)}
            for b in rs:
                pts |= {(z[2] + zc, b[3] + tm), (b[2] + tm, z[3] + zc)}
        for (x, y) in sorted(pts, key=lambda t: (t[1], t[0])):
            r = (x, y, x + tw, y + td)
            if r[0] < te - 1e-9 or r[1] < te - 1e-9 or r[2] > W - te + 1e-9 or r[3] > D - te + 1e-9:
                continue
            if all(not overlaps(r, b, tm) for b in rs) and not in_zone(r, zc):
                return r
        return None

    def feasible(boxes):
        if has_host(boxes):
            return True
        return tower_spot(boxes) is not None

    for i in order:
        w, h = rects[i][0], rects[i][1]
        done = False
        for b in bins + [{"boxes": []}]:
            for rot, (ww, hh) in ((0, (w, h)), (90, (h, w))):
                if rot == 90 and abs(w - h) < 1e-9:
                    continue
                r = place([x[1:5] for x in b["boxes"]], ww, hh, gap, m)
                if r is None:
                    continue
                cand = b["boxes"] + [(i, *r, rot)]
                if feasible(cand):
                    if not b["boxes"]:
                        bins.append(b)
                    b["boxes"] = cand
                    done = True
                    break
            if done:
                break
        if not done:
            raise ValueError(f"stack footprint {w:.1f} x {h:.1f} does not fit the bed")

    out = []
    for b in bins:
        boxes = b["boxes"]
        host = has_host(boxes)
        # prefer_tower_outside: keep a spot beside the stacks free when the bed has one (centring
        # the stacks alone could leave too little room on every side); a host cell is the fallback
        tb = tower_spot(boxes) if (not host or (sp.prefer_tower_outside and sp.tower_cell is None)) else None
        allb = [x[1:5] for x in boxes] + ([tb] if tb else [])
        x0 = min(r[0] for r in allb); y0 = min(r[1] for r in allb)
        x1 = max(r[2] for r in allb); y1 = max(r[3] for r in allb)
        dx, dy = W / 2 - (x0 + x1) / 2, D / 2 - (y0 + y1) / 2
        if zones or tb is not None:
            dx, dy = _clear_shift(boxes, tb, dx, dy, W, D, m, te, zones, zcs, zc, overlaps)
        # float noise off the centres (a fractional _clear_shift left 199.80000000074506); a coarser
        # grid moved stacks by 0.005 mm, below stack_spacing (275.5 x 307.5: B1 gap 4.995)
        items = [(x[0], round((x[1] + x[3]) / 2 + dx, 6), round((x[2] + x[4]) / 2 + dy, 6), x[5]) for x in boxes]
        out.append({"items": items, "tower_box": None if tb is None else (tb[0] + dx, tb[1] + dy, tb[2] + dx, tb[3] + dy),
                    "gap": gap})
    return out


def _clear_shift(boxes, tb, dx, dy, W, D, m, te, zones, zcs, zc, overlaps):
    """The shift of a packed arrangement closest to (dx, dy) (centred on the bed) that keeps every
    stack (bed_margin m, zone clearance zcs) and the tower (edge margin te, zone clearance zc) in the
    bed and out of the keep-out zones. (0, 0), the packer's own placement, is always valid."""
    def ok(sx, sy):
        for b in boxes:
            r = (b[1] + sx, b[2] + sy, b[3] + sx, b[4] + sy)
            if r[0] < m - 1e-9 or r[1] < m - 1e-9 or r[2] > W - m + 1e-9 or r[3] > D - m + 1e-9:
                return False
            if any(overlaps(r, z, zcs) for z in zones):
                return False
        if tb is not None:
            r = (tb[0] + sx, tb[1] + sy, tb[2] + sx, tb[3] + sy)
            if r[0] < te - 1e-9 or r[1] < te - 1e-9 or r[2] > W - te + 1e-9 or r[3] > D - te + 1e-9:
                return False
            if any(overlaps(r, z, zc) for z in zones):
                return False
        return True
    if ok(dx, dy):
        return dx, dy
    n = 40
    best = (0.0, 0.0)
    bd = dx * dx + dy * dy
    for i in range(n + 1):
        for j in range(n + 1):
            sx, sy = dx * i / n, dy * j / n
            d = (dx - sx) ** 2 + (dy - sy) ** 2
            if d < bd - 1e-12 and ok(sx, sy):
                best, bd = (sx, sy), d
    return best


# ============================================================================ one stack
def outline2d(desc: SegmentDescriptor, bp: Params) -> mf.CrossSection:
    """Segment-local outer outline of a plate (outline corners rounded as built)."""
    return segment_rectangle(desc.size, desc.connector, lightweight.effective_params(bp), desc.round_corners)


_OUTLINE_CORNERS = {"SW": (-1, -1), "NW": (-1, 1), "SE": (1, -1), "NE": (1, 1)}
_CORNER_SIDES = {"SW": (C.SOUTH, C.WEST), "NW": (C.NORTH, C.WEST), "SE": (C.SOUTH, C.EAST), "NE": (C.NORTH, C.EAST)}
OUTLINE_TOL = 0.05   # mm: outline excess tolerated (polygon facets of the r = 4 arcs differ by < 0.01)


def _harmonize_corners(placed, local, bp):
    """Bottom-up: every plate's outline must lie within the outline of the plate below. Where it
    does not because the lower plate has a rounded drawer corner under a square corner of the
    upper one (mirror-image pieces that cannot nest by ordering alone), the upper corner is rounded
    too (desc.round_corners, same radius). Only corners on the drawer perimeter (at least one side
    without a connector) are rounded: they lie in the padding at the drawer wall, so this leaves a
    <= 4 mm notch at the wall and no cell's locating band is touched (tests/test_stacking.py)."""
    r = lightweight.effective_params(bp).plate_corner_radius
    out = list(placed)
    below = None
    for i, (d, si, fl, rot, M, L) in enumerate(out):
        O = apply_m2(apply_m2(outline2d(d, bp), L.base), M)
        if below is not None:
            excess = O - offset(below, OUTLINE_TOL)
            if area(excess) > 1e-4:
                add = []
                sx, sy = d.size
                for name, (ux, uy) in _OUTLINE_CORNERS.items():
                    if name in d.round_corners:
                        continue
                    if all(d.connector[sd] for sd in _CORNER_SIDES[name]):
                        continue   # interior seam corner: rounding would open a hole between pieces
                    q = M @ L.base @ np.array([ux * sx / 2, uy * sy / 2, 0.0, 1.0])
                    near = excess ^ mf.CrossSection.circle(r * 1.5, 32).translate((float(q[0]), float(q[1])))
                    if area(near) <= 1e-4:
                        continue
                    # only a corner mismatch: rounding this corner must remove all the excess near it
                    trial = replace(d, round_corners=tuple(sorted(set(d.round_corners) | {name})))
                    Ot = apply_m2(apply_m2(outline2d(trial, bp), L.base), M)
                    if area((Ot - offset(below, OUTLINE_TOL)) ^ near) <= 1e-4:
                        add.append(name)
                if add:
                    d = replace(d, round_corners=tuple(sorted(set(d.round_corners) | set(add))))
                    L = local(d, fl)
                    out[i] = (d, si, fl, rot, M, L)
                    O = apply_m2(apply_m2(outline2d(d, bp), L.base), M)
        below = O
    return out


def _outside_lower(placed) -> list:
    """Per interface: land of the upper plate outside the lower plate's outline (mm2)."""
    return [area(apply_m2(placed[k][5].d_if, placed[k][4])
                 - offset(fill_holes(apply_m2(placed[k - 1][5].top, placed[k - 1][4])), OUTLINE_TOL))
            for k in range(1, len(placed))]


def _placed_stack(items, local, sp, bp, reorder=True):
    """Placement + corner harmonization. With first_plate_upright the bed plate is a mirror image
    of the flipped plates above (the flip swaps its padding sides), so a piece with padding on two
    adjacent sides cannot nest under the next one: then another piece of the stack goes to the bed
    (one whose upright outline contains the plate above), else the bed plate is flipped too."""
    if sp.first_plate_upright and bp.hollow:
        # an upright hollow plate's top (crest side, core cap) bridged its 1.8-2.0 mm edge strips
        # lengthwise (36-43 mm, tests/padding_matrix.py --full): hollow bed plates stay flipped
        sp = replace(sp, first_plate_upright=False)
    placed = _harmonize_corners(_place(items, local, None, sp), local, bp)
    if not sp.first_plate_upright or len(placed) < 2 or max(_outside_lower(placed)) <= 1e-3:
        return placed
    seen = {items[0][0].piece_key}
    for j, it in enumerate(items if reorder else []):
        if it[0].piece_key in seen:
            continue
        seen.add(it[0].piece_key)
        alt = _harmonize_corners(_place([it] + items[:j] + items[j + 1:], local, None, sp), local, bp)
        if max(_outside_lower(alt)) <= 1e-3:
            return alt
    return _harmonize_corners(_place(items, local, None, replace(sp, first_plate_upright=False)), local, bp)


def _prepare_stack(name, items, local, sp, bp, reorder=True):
    """xy placement of the plates of one stack in a stack-local frame centred on its bbox."""
    placed = _placed_stack(items, local, sp, bp, reorder)
    projs = [apply_m2(L.proj, M) for (_, _, _, _, M, L) in placed]
    # props (built per build plate later) may stand past the plates: reserve their largest
    # possible foot (offset(R, prop_min_width + prop_clearance), _build_props) in the stack's bbox
    reach = []
    for k in range(1, len(placed)):
        R = needs_prop(apply_m2(placed[k][5].d_if, placed[k][4]), apply_m2(placed[k - 1][5].top, placed[k - 1][4]), sp)
        if area(R) >= 1e-3:
            reach.append(offset(R, sp.prop_min_width + sp.prop_clearance))
    x0, y0, x1, y1 = union2d(projs + reach).bounds()
    c = m_translate(-(x0 + x1) / 2, -(y0 + y1) / 2, 0)
    placed = [(d, si, fl, rot, c @ M, L) for (d, si, fl, rot, M, L) in placed]
    has_cell = any(L.full_cells for (*_, L) in placed)
    return {"name": name, "placed": placed, "dims": (x1 - x0, y1 - y0), "has_cell": has_cell, "n": len(placed)}


def _build_plate(bi, members, local, cls_of, bp, sp, H_layers) -> "BuildPlate":
    """Place the stacks of one build plate, choose its single prime tower, build separators with
    one shared separator layer count (all interfaces of all stacks on the same z)."""
    lh = sp.layer_height
    sts = []
    for pr, cx, cy, rot in members:
        G = m_translate(cx, cy, 0) @ m_rot_z(rot)
        placed = [(d, si, fl, r, G @ M, L) for (d, si, fl, r, M, L) in pr["placed"]]
        projs = [apply_m2(L.proj, M) for (_, _, _, _, M, L) in placed]
        sts.append({"name": pr["name"], "placed": placed, "projs": projs, "rot": rot, "centre": (cx, cy),
                    "D": [apply_m2(L.d_if, M) for (_, _, _, _, M, L) in placed],
                    "T": [apply_m2(L.top, M) for (_, _, _, _, M, L) in placed], "warnings": []})
    plate_warn = []
    plate_h = max(_stack_height(len(s_["placed"]), H_layers, sp) for s_ in sts)
    tower, host = _choose_tower(sts, sp, plate_warn, plate_h)
    for k, s_ in enumerate(sts):
        s_["keepout"] = tower.keepout if (tower is not None and tower.inside and host == k) else _empty2d()

    # pass 1: footprints; one separator layer count for the whole build plate
    n_plate = sp.separator_layers
    for s_ in sts:
        s_["feet"], s_["infos"] = [None], [{}]
        D, T, projs = s_["D"], s_["T"], s_["projs"]
        for i in range(1, len(s_["placed"])):
            F, u_area = _interface_footprint(D[i], T[i - 1], projs[i], projs[i - 1], s_["keepout"], sp,
                                             lower_upright=not s_["placed"][i - 1][2])
            if u_area > 0:
                n_plate = max(n_plate, sp.separator_layers_bridge)
            R = needs_prop(D[i], T[i - 1], sp)
            over = F - T[i - 1]
            beyond = area(over - offset(T[i - 1], 0.5))
            # past the lower plate's outline (not over its cell openings, which the separator bridges)
            outside = area(F - offset(fill_holes(T[i - 1]), OUTLINE_TOL))
            s_["infos"].append({"D_if_area": area(D[i]), "T_area": area(T[i - 1]), "F_area": area(F),
                                "unsupported_span_area": u_area, "overhang_area": area(over),
                                "overhang_beyond_0.5_area": beyond, "outside_lower_outline_area": outside,
                                "needs_prop_area": area(R)})
            if beyond > 1e-3 and area(R) < 1e-3 and u_area > 0 and area(D[i] - offset(T[i - 1], 0.5)) > 10.0:
                s_["warnings"].append(f"interface {i}: separator bridges open spans of the lower plate "
                                      f"({beyond:.1f} mm2 more than 0.5 mm from support)")
            s_["feet"].append(F)

    stacks = []
    for k, s_ in enumerate(sts):
        levels = []
        for i, (d, si, fl, rot, M, L) in enumerate(s_["placed"]):
            z0l = i * (H_layers + n_plate)
            z1l = z0l + H_layers
            M3 = m_translate(0, 0, round(z0l * lh, 9)) @ M @ L.base
            body = plate_body(d, bp, lh)
            man = apply_m(body, M3)
            band = padding_band(d, bp)
            if band is not None:
                bb = body.bounding_box()
                band = apply_m(mf.Manifold.extrude(band, bb[5] - bb[2]).translate((0, 0, bb[2])), M3)
            pp = PlacedPlate(desc=d, set_index=si, congruence_class=cls_of.get(d.key, cls_of.get(d.piece_key, -1)), flipped=fl, rot=rot, matrix=M3,
                             manifold=man, z0=round(z0l * lh, 9), z1=round(z1l * lh, 9), z0_layers=z0l, z1_layers=z1l,
                             padding_band=band)
            lv = Level(index=i, plate=pp, info=s_["infos"][i])
            if i > 0:
                lo = levels[i - 1].plate
                F = s_["feet"][i]
                lv.separator_footprint = F
                lv.separator_layers = n_plate
                lv.sep_z0, lv.sep_z1 = lo.z1, pp.z0
                if not F.is_empty():
                    Fs = F
                    if sp.anchors:
                        pts, dia, note, corners, dias, pads = _interface_anchors(lo, pp, s_["T"][i - 1], s_["D"][i], F, sp)
                        if note:
                            s_["warnings"].append(f"interface {i}: {note}")
                        lv.anchor_corners, lv.anchor_point_diameters = corners, dias
                        nc = [c for c, p, _, _ in corners if p is None]
                        if nc:
                            up_first = pp.manifold.slice(pp.z0 + sp.layer_height / 2)
                            un = [c for c in nc if not corner_upper_printable(up_first, c, sp)]
                            if un:
                                s_["warnings"].append(f"interface {i}: corner(s) {un} unanchored: the upper plate "
                                                      f"prints nothing within {sp.corner_anchor_max:g} mm in its first "
                                                      "layer (crest land < 0.4 mm)")
                            if len(un) < len(nc):
                                s_["warnings"].append(f"interface {i}: no anchor within {sp.corner_anchor_max:g} mm of "
                                                      f"corner(s) {[c for c in nc if c not in un]}")
                        if pts:
                            discs = union2d([anchor_disc(q, dq) for q, dq in zip(pts, dias)] + list(pads))
                            Fs = F - offset(discs, sp.anchor_clearance)
                            # a corner anchor partly outside F leaves PETG slivers between its disc
                            # and F's edge: they become part of the anchor (PLA) instead
                            sliv = [c for c in Fs.decompose()
                                    if area(c) < ANCHOR_SLIVER and area(offset(c, 0.05) ^ discs) > 0]
                            if sliv:
                                Fs = Fs - union2d(sliv)
                                if sp.anchor_clearance <= 0:
                                    discs = union2d([discs] + sliv)
                            # hairline remnants (a pad's edge against a rounded outline): no column, no PETG
                            discs = union2d([c for c in discs.decompose() if area(c) > 0.05])
                            Fs = union2d([c for c in Fs.decompose() if area(c) > 0.01])
                            lv.anchor_points, lv.anchor_diameter = pts, dia
                            lv.anchors = mf.Manifold.extrude(discs, pp.z0 - lo.z1).translate((0, 0, lo.z1))
                        else:
                            s_["warnings"].append(f"interface {i}: no anchor site (no solid PLA under and over "
                                                  f"the separator {sp.anchor_diameter:g} mm wide)")
                    lv.separator = mf.Manifold.extrude(Fs, pp.z0 - lo.z1).translate((0, 0, lo.z1))
            levels.append(lv)
        for i in range(1, len(levels)):
            R = needs_prop(s_["D"][i], s_["T"][i - 1], sp)
            if area(R) >= 1e-3:
                _build_props(levels, i, R, s_["T"], s_["projs"], sp, s_["warnings"])
        st = Stack(name=s_["name"], levels=levels, tower=tower if host == k else None,
                   lattice_step=C.BASEPLATE_DIMENSIONS,
                   warnings=s_["warnings"] + (plate_warn if k == (host if host is not None else 0) else []),
                   build_plate=bi, stack_rotation=s_["rot"], position=tuple(float(v) for v in s_["centre"]))
        _estimate(st, sp)
        stacks.append(st)
    bpl = BuildPlate(index=bi, stacks=stacks, tower=tower, tower_host=host, separator_layers=n_plate,
                     warnings=plate_warn)
    bpl.height = max(st.height for st in stacks)
    bpl.swaps = plate_swaps(stacks)
    return bpl


def count_swaps(need: dict) -> int:
    """Tool changes for {layer: set of tools}, in layer order, the way Bambu Studio orders them
    (measured, docs/stacking-design.md section 4): each layer starts with the filament already loaded
    and changes once per other filament. A plate / 3 anchored separator layers / plate sequence is
    {0} {0,1} {1,0} {0,1} {0}: 4 changes per interface (2 without anchors, 2 with 2 anchored layers)."""
    swaps, cur = 0, None
    for k in sorted(need):
        tools = sorted(need[k])
        if not tools:
            continue
        order = ([cur] if cur in tools else []) + [t for t in tools if t != cur]
        swaps += (len(order) - 1) + (1 if cur is not None and order[0] != cur else 0)
        cur = order[-1]
    return swaps


def plan_layer_tools(stacks) -> dict:
    """{layer: tools} from the plan: 0 in plate layers, 1 in separator layers, 0 too in the separator
    layers of an interface with anchors."""
    need = defaultdict(set)
    for st in stacks:
        for lv in st.levels:
            for k in range(lv.plate.z0_layers, lv.plate.z1_layers):
                need[k].add(0)
            if lv.index > 0:
                for k in range(st.levels[lv.index - 1].plate.z1_layers, lv.plate.z0_layers):
                    need[k].add(1)
                    if lv.anchors is not None and not lv.anchors.is_empty():
                        need[k].add(0)
    return need


def plate_swaps(stacks) -> int:
    """Filament swaps of a build plate from the union of every stack's layers (T0 plate / T1 separator)."""
    return count_swaps(plan_layer_tools(stacks))


def _place(chunk, local, cls_of, sp):
    """xy placement (rotation + lattice-anchored translation), temporary frame.

    Per plate, among the allowed rotations and the four lattice anchorings, pick the one that
    leaves the least of its land without support: first the area needing a prop (beyond
    max_cantilever), then the land outside the lower plate's outline, then the area beyond 0.5 mm
    of the lower top, then the largest overlap.
    (Overlap alone ties for segments whose paddings sit on different sides.)"""
    placed = []  # (desc, set, flipped, rot, M_xy (4x4 without z), L)
    prev = None
    memo = {}
    for i, (d, si) in enumerate(chunk):
        flipped = not (i == 0 and sp.first_plate_upright)
        L = local(d, flipped)
        if prev is None:
            placed.append((d, si, flipped, 0, np.eye(4), L))
            prev = (L, np.eye(4), _block_after(L, 0))
            continue
        pL, pM, pblock = prev
        key = (pL.desc.key, pL.flipped, L.desc.key, flipped)
        if key not in memo:
            # evaluate relative to the lower plate at identity (cached per pair of segments)
            pproj = pL.proj
            pT = pL.top
            pT_c = offset(pT, sp.max_cantilever)
            pT_h = offset(pT, 0.5)
            pT_o = offset(fill_holes(pT), OUTLINE_TOL)
            pb = _block_after(pL, 0)
            rb = pproj.bounds()
            ref_dims = (rb[2] - rb[0], rb[3] - rb[1])
            best = None
            for rot in _allowed_rots(L, ref_dims):
                b = _block_after(L, rot)
                anchors = [(pb[0] - b[0] if ax == "min" else pb[2] - b[2], pb[1] - b[1] if ay == "min" else pb[3] - b[3])
                           for ax in ("min", "max") for ay in ("min", "max")]
                for tx, ty in anchors:
                    M = m_translate(tx, ty, 0) @ m_rot_z(rot)
                    Dm = apply_m2(L.d_if, M)
                    score = (round(area(Dm - pT_c), 3), round(area(Dm - pT_o), 3), round(area(Dm - pT_h), 3),
                             -round(area(apply_m2(L.proj, M) ^ pproj), 3))
                    if best is None or score < best[0]:
                        best = (score, rot, M)
            memo[key] = best
        _, rot, Mrel = memo[key]
        M = pM @ Mrel
        placed.append((d, si, flipped, _rot_of(M), M, L))
        prev = (L, M, None)
    return placed


def _rot_of(M) -> int:
    c, s_ = M[0, 0], M[1, 0]
    return {(1, 0): 0, (0, 1): 90, (-1, 0): 180, (0, -1): 270}[(int(round(c)), int(round(s_)))]


def _interface_footprint(D_if, T, proj_up, proj_lo, keepout, sp, lower_upright=False):
    """Spec section 2 steps 1-4. Returns (F, U_area, info).

    lower_upright (first_plate_upright, interface 1): the lower top is the narrow profile crest,
    land on land; the separator margin would hang ~0.4 mm off both sides of it and its outer
    PETG wall printed in air (interface gate, 34 mm stretches on DoD). There the margin is kept
    within 0.1 mm of the crest."""
    m, b = sp.separator_margin, sp.max_bridge
    F0 = offset(D_if, m)
    if lower_upright:
        F0 = union2d([F0 ^ offset(T, 0.1), D_if])
    U = (F0 - T) - offset(T, 0.5)
    u_area = area(U)
    if u_area < 1e-3:
        F = F0
        U = _empty2d()
    else:
        A = T ^ offset(U, b)
        F = F0 + (closing(U + A, b / 2) ^ offset(U, b))
    clip = (proj_up + proj_lo) - keepout
    F = F ^ clip
    F = _min_feature(F, clip, sp)
    return F, (0.0 if U.is_empty() else u_area)


def _min_feature(F, clip, sp, w_open=0.4, w_min=0.84, min_area=4.0, merge_dist=2.0):
    if F.is_empty():
        return F
    comps = F.decompose()
    out = []
    for c in comps:
        if offset(c, -w_open / 2).is_empty():   # thinner than one line: widen to two lines
            c = c + (offset(c, w_min / 2) ^ clip)
        out.append(c)
    F = union2d(out)
    comps = F.decompose()
    small = [c for c in comps if area(c) < min_area]
    if not small:
        return F
    big = union2d([c for c in comps if area(c) >= min_area])
    extra = []
    for c in small:
        near = offset(c, merge_dist) ^ big
        if not near.is_empty():
            extra.append((c + near).hull() ^ clip)
        else:
            r = 0.2
            g = c
            while area(g) < min_area and r < 3:
                g = offset(c, r) ^ clip
                r += 0.2
            extra.append(g)
    return union2d([F] + extra)


# ============================================================================ anchors
ANCHOR_TOL = 0.02        # mm: the anchor disc stays this far inside the solid / separator regions
ANCHOR_MIN_SEP = 10.0    # mm: two picked sites closer than this are one anchor
ANCHOR_SLIVER = 0.5      # mm2: separator pieces this small left beside an anchor join the anchor
_ANCHOR_CACHE: dict = {}


def _to_shapely(cs: mf.CrossSection):
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    outer, holes = [], []
    for c in cs.to_polygons():
        if len(c) < 3:
            continue
        (outer if _signed_area(c) > 0 else holes).append(Polygon(c).buffer(0))
    g = unary_union(outer) if outer else Polygon()
    return g.difference(unary_union(holes)) if holes else g


def anchor_solids(lo: mf.Manifold, up: mf.Manifold, lo_top: mf.CrossSection, up_bottom: mf.CrossSection,
                  lh: float) -> tuple:
    """(lower, upper): the lower plate's top face solid for at least 2 layers down, and the upper
    plate's bottom face solid for at least 2 layers up (hollow / lattice plates: not a thin skin over a void)."""
    z1, z0 = lo.bounding_box()[5], up.bounding_box()[2]
    return lo_top ^ lo.slice(z1 - 2 * lh + 1e-3), up_bottom ^ up.slice(z0 + 2 * lh - 1e-3)


def anchor_solid(lo: mf.Manifold, up: mf.Manifold, lo_top: mf.CrossSection, up_bottom: mf.CrossSection,
                 lh: float) -> mf.CrossSection:
    """Where an anchor may stand: the lower plate's top face under the upper plate's bottom face,
    solid for at least 2 layers into each plate (anchor_solids)."""
    a, b = anchor_solids(lo, up, lo_top, up_bottom, lh)
    return a ^ b


def outline_corners(outline: mf.CrossSection) -> list:
    """The outer corner points of an interface outline (both plates there): the corners of its
    bounding rectangle (plates are rectangles; a rounded corner's point is the virtual sharp corner)."""
    if outline.is_empty():
        return []
    x0, y0, x1, y1 = outline.bounds()
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


CORNER_NEAR = 3.0          # mm: a relaxed site with good_overlap this close beats a nearer weaker one
# Corner rules after the strict one, tried in order (stacking.corner_anchor_sites):
#   relaxed: full diameter; >= 90 % of the foot on the lower plate's solid, <= 0.3 mm past it; top
#            overlaps the upper plate's solid >= 0.5 mm2 (hollow plates; a rounded upper corner over
#            a flipped plate's wide underside)
#   reduced: 0.9 mm (one wall loop); >= 45 % on the lower solid, <= 0.5 mm past it (over the cell
#            pocket's 45 deg wall); top overlap >= 0.3 mm2.
#            Interface 1, crest on crest, where both plates have a rounded drawer corner: there is
#            only the 0.45 mm crest land, so the column straddles it (weak: ~0.4 mm2 of bond).
CORNER_RULES = (
    {"rule": "relaxed", "dia": None, "min_on_lower": 0.9, "overhang": 0.3, "min_overlap": 0.5, "good_overlap": 1.0},
    {"rule": "reduced", "dia": 0.9, "min_on_lower": 0.45, "overhang": 0.5, "min_overlap": 0.3, "good_overlap": 0.3},
)
CORNER_MIN_OVERLAP = min(r_["min_overlap"] for r_ in CORNER_RULES)
# Every fallback disc stays inside the outline of the two plates (their union: the stack footprint
# never grows), and the solids it is measured against count only where the slicer prints them:
# printable_region (opening by PRINTABLE_WIDTH / 2: a hollow plate's 0.25 mm crest land vanishes,
# a 0.45 mm land stays).
PRINTABLE_WIDTH = 0.4


def printable_region(cs: mf.CrossSection, width: float = PRINTABLE_WIDTH) -> mf.CrossSection:
    """``cs`` without the parts narrower than ``width`` (a morphological opening)."""
    return offset(offset(cs, -width / 2), width / 2)


def corner_upper_printable(up_first: mf.CrossSection, corner, sp: StackParams) -> bool:
    """Does the upper plate print anything in its first layer (``up_first``: its slice half a layer
    up) within corner_anchor_max of ``corner``? When not (hollow plates' rounded drawer corners:
    only the 0.25 mm crest land, which the slicer drops, nearest printable land ~38 mm away) no
    anchor can bond there: check 14 and the G-code corner gate WARN instead of FAIL, per corner."""
    cx, cy = corner
    m = sp.corner_anchor_max
    box_ = mf.CrossSection.square((2 * m, 2 * m)).translate((cx - m, cy - m))
    reg = printable_region(up_first ^ box_)
    if reg.is_empty():
        return False
    from shapely.geometry import Point
    g = _to_shapely(reg)
    return (not g.is_empty) and g.distance(Point(cx, cy)) <= m


def corner_rule_limits(dia: float, sp: StackParams) -> dict:
    """The loosest corner rule a corner anchor of diameter ``dia`` may have been placed by (check 14)."""
    for r_ in reversed(CORNER_RULES):
        if abs((r_["dia"] or sp.anchor_diameter) - dia) < 1e-6:
            return r_
    return CORNER_RULES[0]


def corner_anchor_sites(solid: mf.CrossSection, F: mf.CrossSection, outline: mf.CrossSection,
                        sp: StackParams, lo_solid: mf.CrossSection | None = None,
                        up_solid: mf.CrossSection | None = None, union_outline: mf.CrossSection | None = None) -> list:
    """[(corner, anchor centre or None, rule, diameter)] for every outer corner of ``outline``.

    Strict rule first: the feasible centre nearest to the corner point with the disc inside
    ``solid`` (both plates) and F as for anchor_sites, edge clearance 0. Where that is farther than
    corner_anchor_max, the CORNER_RULES in order: the disc stands on the lower plate's solid
    (``lo_solid``; at least min_on_lower of the foot, at most ``overhang`` past it, inside ``union_outline``, the
    outline of both plates), and its top overlaps the upper plate's solid
    (``up_solid``) by >= min_overlap mm2. The rest of the top ends as a nub under the upper plate's
    cell opening or beside its rounded outline corner; the separator is cut around the whole disc.
    Per rule: the nearest site with >= good_overlap within CORNER_NEAR, else the nearest.
    None when no rule has a site within corner_anchor_max."""
    from shapely import prepared
    from shapely.geometry import Point
    from shapely.ops import nearest_points
    r = sp.anchor_diameter / 2
    C = offset(solid, -(r + ANCHOR_TOL)) ^ offset(F, -(r + ANCHOR_TOL)) ^ offset(outline, -(r + ANCHOR_TOL))
    Cg = _to_shapely(C) if not C.is_empty() else None
    if Cg is not None and not Cg.is_empty:
        Cin = Cg.buffer(-0.005)
        Cg = Cin if not Cin.is_empty else Cg
    geo = {}
    out = []
    for (cx, cy) in outline_corners(outline):
        p, rule, dia = None, None, sp.anchor_diameter
        if Cg is not None and not Cg.is_empty:
            q = nearest_points(Cg, Point(cx, cy))[0]
            p = (round(float(q.x), 4), round(float(q.y), 4))
            if math.hypot(p[0] - cx, p[1] - cy) > sp.corner_anchor_max or not Cg.buffer(1e-3).contains(Point(p)):
                p = None
            else:
                rule = "strict"
        for R in (CORNER_RULES if lo_solid is not None and up_solid is not None else ()):
            if p is not None:
                break
            d_ = min(R["dia"] or sp.anchor_diameter, sp.anchor_diameter)
            rr = d_ / 2
            k = (d_, R["overhang"])
            if k not in geo:
                L = offset(offset(lo_solid, R["overhang"]), -(rr + ANCHOR_TOL))
                if union_outline is not None:   # (0.005 mm: the footprint does not grow)
                    L = L ^ offset(union_outline, -(rr + 0.005))
                geo[k] = _to_shapely(L) if not L.is_empty() else None
            if "Ug" not in geo:
                geo["Ug"], geo["Sg"] = _to_shapely(printable_region(up_solid)), _to_shapely(printable_region(lo_solid))
            Lg = geo[k]
            if Lg is None or Lg.is_empty:
                continue
            zone = Point(cx, cy).buffer(sp.corner_anchor_max)
            Lz = Lg.intersection(zone).buffer(-0.005)
            if Lz.is_empty:
                continue
            # the solids clipped to the corner's zone: every disc test below stays local
            zone2 = Point(cx, cy).buffer(sp.corner_anchor_max + 2.0)
            Sz, Uz = geo["Sg"].intersection(zone2), geo["Ug"].intersection(zone2)
            Lp = prepared.prep(Lz)
            # candidate centres: a grid over the feasible region's bounds, finer when it is a sliver
            # (a 0.9 mm disc between a rounded outline corner and the cell pocket: ~0.1 mm2)
            step = 0.1 if Lz.area > 1.0 else 0.02
            bx0, by0, bx1, by1 = Lz.bounds
            cands = []
            for ix in range(int(math.floor(bx0 / step)), int(math.ceil(bx1 / step)) + 1):
                for iy in range(int(math.floor(by0 / step)), int(math.ceil(by1 / step)) + 1):
                    x, y = ix * step, iy * step
                    d = math.hypot(x - cx, y - cy)
                    if d <= sp.corner_anchor_max and Lp.contains(Point(x, y)):
                        cands.append((d, x, y))
            cands.sort()
            best = None
            a_disc = math.pi * rr * rr
            for d, x, y in cands:
                if best is not None and d > CORNER_NEAR:
                    break
                disc = Point(x, y).buffer(rr, 24)
                if disc.intersection(Sz).area < R["min_on_lower"] * a_disc:
                    continue
                ov = disc.intersection(Uz).area
                if ov >= R["good_overlap"] and d <= CORNER_NEAR:
                    best = (x, y)
                    break
                if ov >= R["min_overlap"] and best is None:
                    best = (x, y)
            if best is not None:
                p, rule, dia = (round(best[0], 4), round(best[1], 4)), R["rule"], d_
        out.append(((round(cx, 4), round(cy, 4)), p, rule, dia if p is not None else None))
    return out


def anchor_sites(solid: mf.CrossSection, F: mf.CrossSection, outline: mf.CrossSection, sp: StackParams,
                 first: list | None = None) -> list:
    """Anchor centres (bed xy) for one interface.

    ``first``: sites placed before any other (the corner anchors, corner_anchor_sites); the spacing
    merge below never drops them. Feasible centres C: the anchor disc lies inside ``solid``
    (anchor_solid), inside the separator
    footprint F and anchor_edge_clearance inside the plate outline. Targets: for every outline corner,
    the feasible point nearest to it along each of its two edges (a padded side has a site right at
    the corner; an unpadded edge only at the T-junctions of the crest lands, 42 mm along), plus
    points every anchor_spacing along edges longer than that. Sites closer than ANCHOR_MIN_SEP merge."""
    from shapely.geometry import Point, box
    from shapely.ops import nearest_points
    r = sp.anchor_diameter / 2
    out = list(first or [])
    C = (offset(solid, -(r + ANCHOR_TOL)) ^ offset(F, -(r + ANCHOR_TOL))
         ^ offset(outline, -(r + sp.anchor_edge_clearance)))
    if C.is_empty() or area(C) < 1e-6:
        return out
    Cg = _to_shapely(C)
    if Cg.is_empty:
        return out
    # search a hair inside C: a nearest point on C's boundary, rounded, could fall outside it
    Cin = Cg.buffer(-0.005)
    Cg = Cin if not Cin.is_empty else Cg
    x0, y0, x1, y1 = outline.bounds()
    band = r + sp.anchor_edge_clearance + 3.0
    edges = {"S": box(x0, y0, x1, y0 + band), "N": box(x0, y1 - band, x1, y1),
             "W": box(x0, y0, x0 + band, y1), "E": box(x1 - band, y0, x1, y1)}
    targets = []   # (point, region to search)
    for cx, ex in ((x0, "W"), (x1, "E")):
        for cy, ey in ((y0, "S"), (y1, "N")):
            targets += [((cx, cy), edges[ex]), ((cx, cy), edges[ey])]
    for name, (a, b, horiz) in {"S": ((x0, y0), (x1, y0), True), "N": ((x0, y1), (x1, y1), True),
                                "W": ((x0, y0), (x0, y1), False), "E": ((x1, y0), (x1, y1), False)}.items():
        L = (b[0] - a[0]) if horiz else (b[1] - a[1])
        k = int(math.ceil(L / sp.anchor_spacing - 1e-9)) if sp.anchor_spacing > 0 else 1
        for j in range(1, k):
            t = j / k
            targets.append(((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])), edges[name]))
    for (tx, ty), reg in targets:
        g = Cg.intersection(reg)
        if g.is_empty:
            g = Cg   # no site along this edge: the nearest one anywhere
        q = nearest_points(g, Point(tx, ty))[0]
        p = (round(float(q.x), 4), round(float(q.y), 4))
        if not Cg.buffer(1e-3).contains(Point(p)):
            continue
        if all(math.hypot(p[0] - o[0], p[1] - o[1]) >= ANCHOR_MIN_SEP for o in out):
            out.append(p)
    return out


def corner_pad(region: mf.CrossSection, p, d: float, sp: StackParams) -> mf.CrossSection | None:
    """The PLA pad of a strict corner anchor at ``p``: ``region`` (solid under and over the separator,
    inside F and the outline) within a radius of ``p`` chosen so the pad is about corner_pad_area
    (at most corner_pad_max_radius), opened by PRINTABLE_WIDTH so it has no slivers, and joined to
    the anchor's own disc. None when the disc alone is already that big."""
    disc = anchor_disc(p, d)
    if sp.corner_pad_area <= area(disc) + 1e-6 or sp.corner_pad_max_radius <= d / 2:
        return None

    def pad(rad):
        c = mf.CrossSection.circle(rad, 48).translate((float(p[0]), float(p[1])))
        g = printable_region(region ^ c)
        if g.is_empty():
            return disc
        # only the part connected to the disc; no hairline remnants
        keep = [k for k in g.decompose() if area(k) > 0.05 and area(k ^ offset(disc, 0.01)) > 1e-3]
        out = union2d(keep + [disc])
        return out.simplify(0.005)
    lo_r, hi_r = d / 2, sp.corner_pad_max_radius
    best = pad(hi_r)
    if area(best) <= sp.corner_pad_area:
        return best
    for _ in range(12):
        mid = (lo_r + hi_r) / 2
        g = pad(mid)
        if area(g) >= sp.corner_pad_area:
            hi_r, best = mid, g
        else:
            lo_r = mid
    return best


def anchor_disc(p, d: float) -> mf.CrossSection:
    return mf.CrossSection.circle(d / 2, 24).translate((float(p[0]), float(p[1])))


# Tried in order when an interface has no site: partial-cell pieces (21.5 x 21.5 mm on A2L, 42 x 21.5
# on H2S) have only the 0.45 mm edge lands, no land crossing or T-junction. (edge clearance, diameter)
ANCHOR_FALLBACKS = ((0.0, None), (0.0, 1.2), (0.0, 0.9))


def _interface_anchors(lo: "PlacedPlate", up: "PlacedPlate", T_lo, D_up, F, sp: StackParams) -> tuple:
    """(anchor centres, diameter, fallback note, corner_anchor_sites(...), per-anchor diameters) of one interface,
    cached per (pieces, xy placement): corner anchors first (corner_anchor_sites).
    every interface of a stack of identical pieces has the same sites. Without a site at
    anchor_edge_clearance / anchor_diameter, ANCHOR_FALLBACKS are tried (and reported)."""
    key = (lo.desc.key, lo.flipped, tuple(np.round(lo.matrix[:2, [0, 1, 3]], 6).ravel()),
           up.desc.key, up.flipped, tuple(np.round(up.matrix[:2, [0, 1, 3]], 6).ravel()),
           round(lo.z1 - lo.z0, 6), sp, round(area(F), 4))
    if key in _ANCHOR_CACHE:
        return _ANCHOR_CACHE[key]
    lo_s, up_s = anchor_solids(lo.manifold, up.manifold, T_lo, D_up, sp.layer_height)
    solid = lo_s ^ up_s
    outline = fill_holes(lo.manifold.project()) ^ fill_holes(up.manifold.project())

    both_out = fill_holes(lo.manifold.project()) + fill_holes(up.manifold.project())

    def corners_for(sp_):
        if not sp.corner_anchors:
            return [], [], {}
        cs = corner_anchor_sites(solid, F, outline, sp_, lo_s, up_s, both_out)
        first, dias = [], {}
        for _, p, _r, d in cs:
            if p is not None and all(math.hypot(p[0] - o[0], p[1] - o[1]) > 1e-6 for o in first):
                first.append(p)
                dias[p] = d
        return cs, first, dias

    region = solid ^ F ^ outline

    def result(pts, dia, note, cs, dias):
        pads = [corner_pad(region, p, dias.get(p, dia), sp) for _, p, rule, _ in cs
                if p is not None and rule == "strict" and p in pts]
        return (pts, dia, note, cs, [dias.get(q, dia) for q in pts], [q for q in pads if q is not None])
    corners, first, dias = corners_for(sp)
    res = result(anchor_sites(solid, F, outline, sp, first), sp.anchor_diameter, None, corners, dias)
    if not res[0]:
        for clr, dia in ANCHOR_FALLBACKS:
            dia = sp.anchor_diameter if dia is None else min(dia, sp.anchor_diameter)
            sp2 = replace(sp, anchor_edge_clearance=clr, anchor_diameter=dia)
            c2, f2, d2 = corners_for(sp2)
            pts = anchor_sites(solid, F, outline, sp2, f2)
            if pts:
                res = result(pts, dia, f"no {sp.anchor_diameter:g} mm site {sp.anchor_edge_clearance:g} mm inside the "
                                       f"outline: {len(pts)} anchors of {dia:g} mm at the plate edge", c2, d2)
                break
    if len(_ANCHOR_CACHE) > 512:
        _ANCHOR_CACHE.clear()
    _ANCHOR_CACHE[key] = res
    return res


def needs_prop(D, T, sp) -> mf.CrossSection:
    """Land of the upper plate that needs a prop: farther than max_cantilever from the lower top,
    or outside the lower plate's outline at all (beyond OUTLINE_TOL: a separator edge past the plate
    below cantilevers into air; e.g. a mirrored open-frame padding wall 1.6 mm past it)."""
    return union2d([D - offset(T, sp.max_cantilever), D - offset(fill_holes(T), OUTLINE_TOL)])


def _build_props(levels, i, R, T, projs, sp, warnings):
    # at least prop_min_width wide: R is often a thin wall (e.g. the 0.8 mm outer wall of an
    # open-frame padding hanging past the plate below), which a margin-only offset would leave
    # narrower than the opening below and drop (lattice 520x480, 2 sets: mirrored corner pieces)
    P = offset(R, max(sp.separator_margin, sp.prop_min_width / 2))
    if opening(P - union2d([offset(pr, sp.prop_clearance + 0.02) for pr in projs[:i]]),
               sp.prop_min_width / 2 - 1e-3).is_empty():
        # a narrow overhang (< prop_min_width + clearance past the plates below): widen outward
        P = offset(R, sp.prop_min_width + sp.prop_clearance)
    stand = None
    for j in range(i - 1, -1, -1):
        if area(R ^ T[j]) >= 0.5 * area(R):   # the overhang itself (not the widened foot) is over T[j]
            stand = j
            break
    passed = range(stand + 1 if stand is not None else 0, i)
    # (+0.02: the round-join offset is a polygon whose chords come up to 0.013 mm closer)
    foot = P - union2d([offset(projs[k], sp.prop_clearance + 0.02) for k in passed])
    if stand is not None:
        foot = foot ^ T[stand]
    foot = opening(foot, sp.prop_min_width / 2 - 1e-3)
    if foot.is_empty():
        warnings.append(f"level {i}: region of {area(R):.1f} mm2 needs a prop but none fits "
                        f"(min width {sp.prop_min_width})")
        levels[i].info["prop_failed_area"] = area(R)
        return
    pla, petg = [], []
    k0 = stand + 1 if stand is not None else 0
    for k in range(k0, i):
        pk = levels[k].plate
        pla.append(mf.Manifold.extrude(foot, pk.z1 - pk.z0).translate((0, 0, pk.z0)))
    for k in range(stand if stand is not None else 0, i):
        lo, up = levels[k].plate, levels[k + 1].plate
        petg.append(mf.Manifold.extrude(foot, up.z0 - lo.z1).translate((0, 0, lo.z1)))
    lv = levels[i]
    lv.props_pla = mf.Manifold.batch_boolean(pla, mf.OpType.Add) if pla else None
    lv.props_petg = mf.Manifold.batch_boolean(petg, mf.OpType.Add) if petg else None
    lv.info["prop_area"] = area(foot)
    lv.info["prop_stands_on"] = "bed" if stand is None else f"level {stand}"


# ============================================================================ prime tower
_CORNERS = {"rear_left": (0, 1), "rear_right": (1, 1), "front_left": (0, 0), "front_right": (1, 0),
            "center": (0.5, 0.5)}


def _inscribed_square(free: mf.CrossSection, c, hi=42.0) -> float:
    lo_s, hi_s = 0.0, hi
    for _ in range(30):
        mid = (lo_s + hi_s) / 2
        sq = mf.CrossSection.square((mid, mid)).translate((c[0] - mid / 2, c[1] - mid / 2))
        if area(sq - free) < 1e-6:
            lo_s = mid
        else:
            hi_s = mid
    return lo_s


def _choose_tower(sts, sp, warnings, height=0.0):
    """One prime tower per build plate: in a free full-cell column of one of its stacks (nearest
    tower_near), else beside the stacks. Returns (Tower | None, index of the host stack | None).
    The tower depth follows the slicer's height rule (tower_size)."""
    w, dpt = tower_size(sp, height)
    need = max(w, dpt) + 2 * sp.tower_brim + 2 * sp.tower_clearance
    nx, ny = _CORNERS[sp.tower_near]
    target = (nx * sp.bed_size[0], ny * sp.bed_size[1])
    occupied = union2d([pr for s_ in sts for pr in s_["projs"]])

    def _outside():
        fx, fy = w + 2 * sp.tower_brim, dpt + 2 * sp.tower_brim
        m, e = sp.tower_gap, sp.tower_edge_margin   # to the stacks (past their brim) / to the bed edge
        # candidate spots tested against every stack's bounding box grown by the margin (fast), the
        # winner against the exact projections
        boxes = []
        for s_ in sts:
            b = union2d(s_["projs"]).bounds()
            boxes.append((b[0] - m, b[1] - m, b[2] + m, b[3] + m))
        blocked = offset(occupied, m)
        zc = sp.keepout_clearance
        for z in sp.keepouts:   # printer keep-out zones (none on P2S)
            zr = (z[0] - zc, z[1] - zc, z[2] + zc, z[3] + zc)
            boxes.append(zr)
            blocked = blocked + mf.CrossSection.square((zr[2] - zr[0], zr[3] - zr[1])).translate((zr[0], zr[1]))
        xs = np.arange(e, sp.bed_size[0] - e - fx + 1e-9, 1.0)
        ys = np.arange(e, sp.bed_size[1] - e - fy + 1e-9, 1.0)
        cand = []
        for x in xs:
            for y in ys:
                if any(not (x + fx <= b[0] or b[2] <= x or y + fy <= b[1] or b[3] <= y) for b in boxes):
                    continue
                cx, cy = float(x + fx / 2), float(y + fy / 2)
                cand.append(((cx - target[0]) ** 2 + (cy - target[1]) ** 2, (cx, cy), (x, y)))
        best = None
        for dist, c, (x, y) in sorted(cand):
            r = mf.CrossSection.square((fx, fy)).translate((x, y))
            if area(r ^ blocked) < 1e-9:
                best = (dist, c)
                break
        if best is None:
            return None
        cx, cy = best[1]
        keep = mf.CrossSection.square((fx + 2 * sp.tower_clearance, fy + 2 * sp.tower_clearance)).translate(
            (cx - fx / 2 - sp.tower_clearance, cy - fy / 2 - sp.tower_clearance))
        return (Tower(inside=False, centre=(cx, cy), corner=(cx - w / 2, cy - dpt / 2), width=w, depth=dpt,
                      brim=sp.tower_brim, keepout=keep, keepout_square=max(fx, fy) + 2 * sp.tower_clearance,
                      max_tower_size=float("inf")), None)

    # prefer_tower_outside: beside the stacks when the bed has room (no cell column is blocked and
    # the tower stands on the bed, not on a plate), else in a free cell column; an explicit
    # tower_cell always takes the cell
    if sp.prefer_tower_outside and sp.tower_cell is None:
        r = _outside()
        if r is not None:
            return r
    if sp.reserve_tower_cell:
        cands = []   # (centre, free side, stack index, cell index)
        for k, s_ in enumerate(sts):
            common = None
            for (_, _, _, _, M, L) in s_["placed"]:
                pts = [tuple(float(v) for v in (M @ np.array([x, y, 0, 1.0]))[:2]) for x, y in L.full_cells]
                if common is None:
                    common = pts
                else:
                    common = [c for c in common
                              if any(abs(c[0] - q[0]) < 0.05 and abs(c[1] - q[1]) < 0.05 for q in pts)]
            common = common or []
            if not common:
                continue
            xs = sorted({round(c[0], 2) for c in common})
            ys = sorted({round(c[1], 2) for c in common})
            for c in common:
                sq = mf.CrossSection.square((42.0, 42.0)).translate((c[0] - 21.0, c[1] - 21.0))
                side = _inscribed_square(sq - occupied, c)
                cands.append((c, side, k, (xs.index(round(c[0], 2)), ys.index(round(c[1], 2)))))
        if cands:
            fitting = [c for c in cands if c[1] >= need - 1e-9]
            if sp.tower_cell is not None:
                pick = [c for c in cands if c[3] == tuple(sp.tower_cell)]
                if not pick:
                    raise ValueError(f"tower_cell {sp.tower_cell} is not a full cell on every level")
                c, side, k, ci = pick[0]
            elif fitting:
                c, side, k, ci = min(fitting, key=lambda t: (t[0][0] - target[0]) ** 2 + (t[0][1] - target[1]) ** 2)
            else:
                c = None
                warnings.append(f"no cell column fits the {w:g} x {dpt:.1f} mm tower (+ brim + clearance = "
                                f"{need:.1f} mm; largest free square {max(t[1] for t in cands):.2f}): "
                                "prime tower placed beside the stacks")
            if c is not None:
                keep = mf.CrossSection.square((side, side)).translate((c[0] - side / 2, c[1] - side / 2))
                return (Tower(inside=True, centre=c, corner=(c[0] - w / 2, c[1] - dpt / 2), width=w, depth=dpt,
                              brim=sp.tower_brim, keepout=keep, keepout_square=side,
                              max_tower_size=side - 2 * sp.tower_clearance, cell_index=ci, host=sts[k]["name"]), k)
        else:
            warnings.append("no stack on this build plate has a full cell free on every level: "
                        "prime tower placed beside the stacks")

    r = _outside()
    if r is None:
        warnings.append("no free bed space for the prime tower")
        return None, None
    return r


# ============================================================================ estimates
def _estimate(st: Stack, sp: StackParams):
    vp = sum(lv.plate.manifold.volume() for lv in st.levels)
    vs = sum(lv.separator.volume() for lv in st.levels if lv.separator is not None)
    vpp = sum(lv.props_pla.volume() for lv in st.levels if lv.props_pla is not None)
    vpg = sum(lv.props_petg.volume() for lv in st.levels if lv.props_petg is not None)
    va = sum(lv.anchors.volume() for lv in st.levels if lv.anchors is not None)
    st.volumes = {"plates": vp, "separators": vs, "props_pla": vpp, "props_petg": vpg, "anchors": va}
    st.grams = {"pla": (vp + vpp + va) * sp.density_pla / 1000.0, "petg": (vs + vpg) * sp.density_petg / 1000.0}
    st.height = max(lv.plate.z1 for lv in st.levels)
    # plate layers PLA, separator layers PETG (+ PLA anchors), props follow z: count_swaps
    st.swaps = plate_swaps([st])
