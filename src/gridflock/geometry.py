"""Segment geometry, in the segment-local frame (centered in xy; z from -extra_height to profile_height).

Mirrors the upstream modules segment(), cell(), cutter(), cell_core(), segment_core(),
padding_void(), segment_rectangle() and baseplate_cutter() (gridfinity-rebuilt) for the ported
feature set. The CSG is restated in an equivalent but cheaper form:

    segment = extrude(segment_rectangle ∩ (padding rects ∪ non-empty cell rects))
              − cutters of normal cells − chamfers − hollow core − open-frame padding void

which equals upstream's intersection(extrude(rect), union(padding cubes, cube−cutter per cell))
because every cutter lies inside its own cell footprint and all cubes share the same z-range.
"""
from __future__ import annotations

from functools import lru_cache

import manifold3d as mf

from . import constants as C
from . import scad
from .params import Params, check_supported
from .planning import SegmentDescriptor, cumulate

DIM = C.BASEPLATE_DIMENSIONS
N, E, S, W = C.NORTH, C.EAST, C.SOUTH, C.WEST


# ---------------------------------------------------------------------------- navigation
def cell_axis_position(dimension, size, trace, padding_start, index):
    cumulated = cumulate(trace)
    if index < 0:
        start_pos_norm = index
    elif index >= len(trace):
        start_pos_norm = cumulated[len(trace)] + (index - len(trace))
    else:
        start_pos_norm = cumulated[index]
    own_size_norm = 1 if index < 0 or index >= len(trace) else trace[index]
    return -size / 2 + padding_start + (start_pos_norm + own_size_norm / 2) * dimension


def cell_center(size, trace, padding, index):
    """navigate_cell()"""
    return (cell_axis_position(DIM[0], size[0], trace[0], padding[W], index[0]),
            cell_axis_position(DIM[1], size[1], trace[1], padding[S], index[1]))


def cell_style(p: Params, index, global_cell_index, global_cell_count):
    seq_index = (index[1] + global_cell_index[1]) * int(-(-global_cell_count[0] // 1)) + (index[0] + global_cell_index[0])
    return p.cell_override[seq_index] if len(p.cell_override) > seq_index else C.CELL_STYLE_NORMAL


# ---------------------------------------------------------------------------- 2D outlines
@lru_cache(maxsize=64)
def _corner_punch_unit(fn: int) -> mf.CrossSection:
    """corner_punch() before scale: square([1,1]) − translate([1,1]) circle(r=1)."""
    return scad.difference2d(scad.square((1, 1)), [scad.circle(1, fn).translate((1.0, 1.0))])


def corner_punch(size, fn) -> mf.CrossSection:
    if size[0] != 0 and size[1] != 0:
        return _corner_punch_unit(fn).scale((float(size[0]), float(size[1])))
    return mf.CrossSection()


def segment_rectangle(size, connector, p: Params, round_corners=()) -> mf.CrossSection:
    """segment_rectangle(size, connector, include_wall=false) with plate walls = 0.
    round_corners (port addition): corners ("SW", "NW", "SE", "NE") rounded even next to a connector."""
    sx, sy = size
    rect = scad.square((sx, sy)).translate((-sx / 2, -sy / 2))
    r = p.plate_corner_radius
    bmin = (-sx / 2, -sy / 2)
    bmax = (sx / 2, sy / 2)
    punches = []
    if (not connector[S] and not connector[W]) or "SW" in round_corners:
        punches.append(scad.apply2d(corner_punch((r, r), p.fn), scad.m_translate(bmin)))
    if (not connector[N] and not connector[W]) or "NW" in round_corners:
        punches.append(scad.apply2d(corner_punch((r, r), p.fn), scad.m_translate((bmin[0], bmax[1])) @ scad.m_rotate(-90)))
    if (not connector[S] and not connector[E]) or "SE" in round_corners:
        punches.append(scad.apply2d(corner_punch((r, r), p.fn), scad.m_translate((bmax[0], bmin[1])) @ scad.m_rotate(90)))
    if (not connector[N] and not connector[E]) or "NE" in round_corners:
        punches.append(scad.apply2d(corner_punch((r, r), p.fn), scad.m_translate(bmax) @ scad.m_rotate(180)))
    return scad.difference2d(rect, punches)


# ---------------------------------------------------------------------------- baseplate cutter
def _rounded_ring(half, radius, frags):
    """Path rectangle (±half) offset by radius; corner arcs as rotate_extrude(angle=90) places them."""
    pts = []
    for ci, (cx, cy) in enumerate(((half[0], half[1]), (-half[0], half[1]), (-half[0], -half[1]), (half[0], -half[1]))):
        base = 90.0 * ci
        for k in range(frags + 1):
            a = base + 90.0 * k / frags
            pts.append((cx + radius * scad.cos_degrees(a), cy + radius * scad.sin_degrees(a)))
    return pts


@lru_cache(maxsize=256)
def baseplate_cutter(size: tuple, height: float, fn: int) -> mf.Manifold:
    """gridfinity-rebuilt baseplate_cutter(size, height).

    sweep_rounded() of _baseplate_cutter_polygon(height) along the path rectangle (size - 8), unioned
    with the inner cube. Pointwise this is a stack of rounded rings at the profile vertex heights,
    each with ceil(fn/4) segments per corner (rotate_extrude(angle=90)), lofted with planar quads.
    """
    if not (size[0] > C.BASEPLATE_OUTER_DIAMETER and size[1] > C.BASEPLATE_OUTER_DIAMETER):
        raise ValueError("baseplate_cutter: argument 'dimensions' less than BASEPLATE_OUTER_DIAMETER.")
    if not height >= C.BASEPLATE_HEIGHT:
        raise ValueError("baseplate_cutter: height may not be less than BASEPLATE_HEIGHT")
    clearance = height - C.BASEPLATE_PROFILE[3][1]
    line = [(pt[0] + C.BASEPLATE_INNER_RADIUS, pt[1] + clearance) for pt in C.BASEPLATE_PROFILE]
    max_x = max(pt[0] for pt in line)
    frags = int(-(-max(scad.get_fragments_from_r(max_x, fn) * 90 / 360, 1) // 1))
    half = ((size[0] + -C.BASEPLATE_OUTER_DIAMETER) / 2, (size[1] + -C.BASEPLATE_OUTER_DIAMETER) / 2)
    rings = [(0.0, _rounded_ring(half, line[0][0], frags))]
    rings += [(z, _rounded_ring(half, x, frags)) for x, z in line]
    return scad.ring_stack(rings)


@lru_cache(maxsize=256)
def cutter(size: tuple, below: float, p: Params) -> tuple:
    """upstream cutter(size, below); returns its pieces (to be subtracted)."""
    cutter_height = C.PROFILE_HEIGHT_RAW + below + C.CUTTER_EPS
    z0 = C.PROFILE_HEIGHT_RAW - cutter_height
    if cutter_height >= C.BASEPLATE_HEIGHT:
        m = baseplate_cutter(size, cutter_height, p.fn)
    elif cutter_height >= p.total_height:
        m = baseplate_cutter(size, C.BASEPLATE_HEIGHT, p.fn).translate((0, 0, cutter_height - C.BASEPLATE_HEIGHT))
    else:
        m = baseplate_cutter(size, C.BASEPLATE_HEIGHT, p.fn).translate((0, 0, cutter_height - C.BASEPLATE_HEIGHT))
        m = m ^ scad.cube((size[0], size[1], cutter_height), (-size[0] / 2, -size[1] / 2, 0))
    pieces = [m.translate((0, 0, z0))]
    if p.remove_lip:
        floor = -below - C.CUTTER_EPS
        outline = scad.offset(scad.square((size[0] - C.BASEPLATE_OUTER_DIAMETER, size[1] - C.BASEPLATE_OUTER_DIAMETER),
                                          center=True), r=C.PROFILE_WAIST_OFFSET, fn=p.fn)
        pieces.append(scad.linear_extrude(outline, C.PROFILE_LIP_HEIGHT - floor).translate((0, 0, floor)))
    return tuple(pieces)


@lru_cache(maxsize=256)
def cell_core(unit_size_mm: tuple, p: Params) -> mf.Manifold:
    """cell_core(): interior volume that hollow mode removes."""
    sx, sy = unit_size_mm
    box = scad.cube((sx, sy, p.total_height + 2 * C.CORE_EPS), (-sx / 2, -sy / 2, -C.CORE_EPS))
    return scad.batch([box, *cutter((sx + p.hollow_wall * 2, sy + p.hollow_wall * 2), 0, p)], mf.OpType.Subtract)


# ---------------------------------------------------------------------------- chamfers
def _chamfer_prism(c, length) -> mf.Manifold:
    e = C.CHAMFER_TRIANGLE_EXTEND
    tri = scad.polygon([(-e, -e), (1 + e, -e), (-e, 1 + e)]).scale((float(c), float(c)))
    return scad.linear_extrude(tri, length)


def chamfers(size, connector, p: Params) -> list:
    sx, sy = size
    ext = C.CHAMFER_EXTEND
    eh, ph = p.extra_height, p.profile_height
    T, R = scad.m_translate, scad.m_rotate
    out = []
    bc, tc = p.bottom_chamfer, p.top_chamfer
    lx, ly = sx + ext * 2, sy + ext * 2
    specs = [
        (bc[S], S, T((-sx / 2 - ext, -sy / 2, -eh)) @ R((0, 90, 0)) @ R((0, 0, 90)), lx),
        (bc[W], W, T((-sx / 2, -sy / 2 - ext, -eh)) @ R((-90, 0, 0)) @ R((0, 0, -90)), ly),
        (bc[N], N, T((sx / 2 + ext, sy / 2, -eh)) @ R((0, -90, 0)) @ R((0, 0, -90)), lx),
        (bc[E], E, T((sx / 2, sy / 2 + ext, -eh)) @ R((90, 0, 0)) @ R((0, 0, 90)), ly),
        (tc[S], S, T((-sx / 2 - ext, -sy / 2, ph)) @ R((0, 90, 0)), lx),
        (tc[W], W, T((-sx / 2, -sy / 2 - ext, ph)) @ R((-90, 0, 0)), ly),
        # upstream quirk kept: the north top chamfer starts at -size.x/2 (no -extend)
        (tc[N], N, T((-sx / 2, sy / 2, ph)) @ R((0, 90, 0)) @ R((0, 0, -90)), lx),
        (tc[E], E, T((sx / 2, sy / 2 + ext, ph)) @ R((90, -90, 0)) @ R((0, 0, 90)), ly),
    ]
    for amount, side, m, length in specs:
        if amount > 0 and not connector[side]:
            out.append(scad.apply(_chamfer_prism(amount, length), m))
    return out


# ---------------------------------------------------------------------------- hollow mode
def padding_void(size, trace, padding, connector, rect, p: Params) -> mf.CrossSection:
    """padding_void() (2D) for hollow_padding = open frame. No connectors/screws in the ported scope."""
    sx, sy = size
    hw = p.hollow_wall
    grid_min = (-sx / 2 + padding[W], -sy / 2 + padding[S])
    grid_max = (sx / 2 - padding[E], sy / 2 - padding[N])
    lines = (cumulate(trace[0]), cumulate(trace[1]))

    def chamfer(side):
        return 0 if connector[side] else max(p.bottom_chamfer[side], p.top_chamfer[side])

    cuts = [scad.square(((grid_max[0] - grid_min[0]) + 2 * hw, (grid_max[1] - grid_min[1]) + 2 * hw))
            .translate((grid_min[0] - hw, grid_min[1] - hw))]
    for x in lines[0]:
        cuts.append(scad.square((hw, 2 * sy)).translate((grid_min[0] + x * DIM[0] - hw / 2, -sy)))
    for y in lines[1]:
        cuts.append(scad.square((2 * sx, hw)).translate((-sx, grid_min[1] + y * DIM[1] - hw / 2)))
    if chamfer(N) > 0:
        cuts.append(scad.square((2 * sx, sy)).translate((-sx, sy / 2 - hw - chamfer(N))))
    if chamfer(E) > 0:
        cuts.append(scad.square((sx, 2 * sy)).translate((sx / 2 - hw - chamfer(E), -sy)))
    if chamfer(S) > 0:
        cuts.append(scad.square((2 * sx, sy)).translate((-sx, -sy * 1.5 + hw + chamfer(S))))
    if chamfer(W) > 0:
        cuts.append(scad.square((sx, 2 * sy)).translate((-sx * 1.5 + hw + chamfer(W), -sy)))
    body = scad.difference2d(scad.offset(rect, r=-hw, fn=p.fn), cuts)
    half = C.HOLLOW_MIN_OPENING / 2
    return scad.offset(scad.offset(body, delta=-half, fn=p.fn), r=half, fn=p.fn)


# ---------------------------------------------------------------------------- segment
def segment_parts(desc: SegmentDescriptor, p: Params) -> dict:
    """The CSG pieces of upstream segment(): footprint solid, things to subtract, hollow cores.

    Returns dict(rect, solid, subtract, cores, normal_cells, solid_cells). `cores` is the hollow
    core (already clipped to the wall offset of the outline) or None; `subtract` holds the cell
    cutters and chamfers. Shared by build_segment() and lightweight.build_lightweight_segment().
    """
    size, trace, padding, conn = desc.size, desc.trace, desc.padding, desc.connector
    sx, sy = size
    eh, th = p.extra_height, p.total_height

    rect = segment_rectangle(size, conn, p, getattr(desc, "round_corners", ()))

    boxes = []
    if padding[N] > 0:
        boxes.append(scad.square((sx, padding[N])).translate((-sx / 2, sy / 2 - padding[N])))
    if padding[E] > 0:
        boxes.append(scad.square((padding[E], sy)).translate((sx / 2 - padding[E], -sy / 2)))
    if padding[S] > 0:
        boxes.append(scad.square((sx, padding[S])).translate((-sx / 2, -sy / 2)))
    if padding[W] > 0:
        boxes.append(scad.square((padding[W], sy)).translate((-sx / 2, -sy / 2)))

    cutters = []
    normal_cells = []
    solid_cells = []
    below = eh - p.solid_base  # cell(): cutter(size, below=_extra_height - solid_base)
    for ix in range(len(trace[0])):
        for iy in range(len(trace[1])):
            cx, cy = cell_center(size, trace, padding, (ix, iy))
            dim = (DIM[0] * trace[0][ix], DIM[1] * trace[1][iy])
            style = cell_style(p, (ix, iy), desc.global_cell_index, desc.global_cell_count)
            if style == C.CELL_STYLE_EMPTY:
                continue
            if style not in (C.CELL_STYLE_NORMAL, C.CELL_STYLE_SOLID):
                raise ValueError(f"Unknown cell style: '{style}'")
            boxes.append(scad.square(dim).translate((-dim[0] / 2 + cx, -dim[1] / 2 + cy)))
            if style == C.CELL_STYLE_NORMAL:
                normal_cells.append(((cx, cy), dim))
                cutters += [c.translate((cx, cy, 0)) for c in cutter(dim, below, p)]
            else:
                solid_cells.append(((cx, cy), dim))

    footprint = rect ^ scad.union2d(boxes)
    solid = scad.linear_extrude(footprint, th).translate((0, 0, -eh))

    cores = None
    if p.hollow and normal_cells:
        clip = scad.linear_extrude(scad.offset(rect, r=-p.hollow_wall, fn=p.fn), th).translate((0, 0, -eh))
        cores = clip ^ scad.batch([cell_core(dim, p).translate((cx, cy, 0)) for (cx, cy), dim in normal_cells],
                                  mf.OpType.Add)

    return dict(rect=rect, solid=solid, subtract=cutters + chamfers(size, conn, p), cores=cores,
                normal_cells=normal_cells, solid_cells=solid_cells)


def open_frame_void(desc: SegmentDescriptor, rect, p: Params) -> mf.Manifold:
    """padding_void() extruded through the full segment height."""
    v = padding_void(desc.size, desc.trace, desc.padding, desc.connector, rect, p)
    return scad.linear_extrude(v, p.total_height + 2 * C.VOID_EPS).translate((0, 0, -p.extra_height - C.VOID_EPS))


def build_segment(desc: SegmentDescriptor, params) -> mf.Manifold:
    """upstream segment(trace, padding, connector, ...) in the segment-local frame."""
    p = params if isinstance(params, Params) else Params.from_dict(params)
    check_supported(p)
    from . import lightweight
    if lightweight.is_active(p):
        return lightweight.build_lightweight_segment(desc, p)

    parts = segment_parts(desc, p)
    subtract = parts["subtract"]
    if p.hollow:
        if parts["cores"] is not None:
            subtract.append(parts["cores"])
        if p.hollow_padding == C.HOLLOW_PADDING_OPEN_FRAME:
            subtract.append(open_frame_void(desc, parts["rect"], p))

    return scad.batch([parts["solid"]] + subtract, mf.OpType.Subtract)
