"""Lightweight baseplate styles (port additions; every default reproduces upstream exactly).

Bins stand on the drawer floor, not on the plate: the plate only locates them laterally through
the vertical 1.8 mm band of the profile at z 0.7..2.5 (about 0.26 mm play per side). Everything
above 2.5 and the bottom lip are therefore optional, and so is most of each grid line as long
as the band survives where a bin needs it.

Options (Params, "# --- lightweight ---" block):

- ``plate_top``: absolute plate top (mm above the profile bottom). 0 = off (upstream height).
  A generalised top_slice: the segment is built with ``profile_height = min(plate_top, 4.65 -
  top_slice) - stacked slice`` so solids, chamfers and hollow cores follow. Clamped so that
  nothing cuts below 2.5 (the clamp only applies when plate_top or lattice is active). Hollow cores are capped at ``plate_top - 0.6`` (closed 0.6 mm roof).
- ``hollow_bottom_skin``: hollow core starts at this z instead of 0 (closed floor). Needed when
  hollow plates are stacked flipped: the open core would leave the next plate's land unsupported.
  A closed core also keeps a solid ``HOLLOW_NODE_PLUG`` square at every grid intersection so the
  skin that closes it is bridgeable (straight channels only).
  ``for_stacking(p)`` forces ``STACKING_HOLLOW_SKIN`` for hollow plates.
- ``lightweight_style = LATTICE``: lipless plate ∩ keep-mask, where the keep-mask is a square post
  (``lattice_post``) at every grid intersection, a ``lattice_rib`` strip along every grid line
  out to the segment outline, the band of width ``lattice_rim`` inside the grid outline and
  everything outside it (padding, solid cells). Low profile (default top 3.0) and open-frame
  padding are part of the style.
- ``open_frame_padding``: upstream's hollow_padding=1 open-frame padding void for any style.

Layout/stacking code that needs the real segment height must use ``effective_height(p)`` (or
``effective_params(p).total_height``), not ``p.total_height``.
"""
from __future__ import annotations

import manifold3d as mf

from . import constants as C
from . import scad
from .geometry import open_frame_void, segment_parts
from .params import Params
from .planning import SegmentDescriptor, cumulate

STYLE_STANDARD = 0
STYLE_LATTICE = 1
STYLES = (STYLE_STANDARD, STYLE_LATTICE)

# end of the vertical locating band of the profile; nothing may cut below it
MIN_TOP = C.BASEPLATE_PROFILE[2][1]  # 2.5
PLATE_TOP_RANGE = (2.6, C.PROFILE_HEIGHT_RAW)
LATTICE_DEFAULT_TOP = 3.0
HOLLOW_CAP = 0.6
HOLLOW_SKIN_MAX = 1.0
STACKING_HOLLOW_SKIN = 0.4
# closed hollow cores (hollow_bottom_skin > 0, i.e. stacked prints) keep a solid square of this side at
# every grid intersection: the core is then a set of straight channels (<= 2.7 mm wide) whose closing
# skin a 45° bridge crosses in < 4 mm. Without it the four rounded cell-corner fillets make the node
# void ~9 mm across on the diagonal (and Bambu bridges the channels lengthwise, 166 mm unanchored).
HOLLOW_NODE_PLUG = 2 * C.BASEPLATE_OUTER_RADIUS  # 8 (6.6 is the minimum; it slices 9 % slower on DoD)
# corner radius of the cell opening at the band: posts narrower than 2*this hold nothing
POST_MIN = 2 * C.BASEPLATE_OUTER_RADIUS  # 8
POST_MAX = 30.0
RIB_RANGE = (0.4, 6.0)
RIM_RANGE = (0.0, 10.0)

_BIG = 1e4


def is_active(p: Params) -> bool:
    """True when any lightweight option differs from its (upstream) default."""
    return (p.lightweight_style != STYLE_STANDARD or p.plate_top != 0 or p.hollow_bottom_skin != 0
            or bool(p.open_frame_padding))


def requested_top(p: Params) -> float | None:
    """The plate_top asked for (lattice implies LATTICE_DEFAULT_TOP), or None for upstream height."""
    if p.plate_top:
        return float(p.plate_top)
    if p.lightweight_style == STYLE_LATTICE:
        return LATTICE_DEFAULT_TOP
    return None


def effective_top(p: Params) -> float:
    """Top of the profile part (z>0) of the built segment."""
    req = requested_top(p)
    if req is None:
        return p.profile_height
    stacked = p.stacked_print_slice if p.stacked_print else 0
    # plate_top replaces top_slice when lower; the stacked slice still cuts from the result
    return max(MIN_TOP, min(req, C.PROFILE_HEIGHT_RAW - p.top_slice) - stacked)


def validate(p: Params) -> None:
    if p.lightweight_style not in STYLES:
        raise ValueError(f"lightweight_style must be one of {STYLES}")
    if p.plate_top != 0 and not (PLATE_TOP_RANGE[0] <= p.plate_top <= PLATE_TOP_RANGE[1]):
        raise ValueError(f"plate_top must be 0 (off) or within {PLATE_TOP_RANGE}")
    if not 0 <= p.hollow_bottom_skin <= HOLLOW_SKIN_MAX:
        raise ValueError(f"hollow_bottom_skin must be within [0, {HOLLOW_SKIN_MAX}]")
    if p.hollow_bottom_skin and not p.hollow:
        raise ValueError("hollow_bottom_skin needs hollow=True")
    if p.hollow and requested_top(p) is not None and effective_top(p) - HOLLOW_CAP <= p.hollow_bottom_skin:
        raise ValueError("plate_top too low for the hollow core (cap 0.6 above the bottom skin)")
    if p.lightweight_style == STYLE_LATTICE:
        if p.hollow:
            raise ValueError("lattice style cannot be combined with hollow")
        if not POST_MIN < p.lattice_post <= POST_MAX:
            raise ValueError(f"lattice_post must be in ({POST_MIN}, {POST_MAX}]")
        if not RIB_RANGE[0] <= p.lattice_rib <= RIB_RANGE[1]:
            raise ValueError(f"lattice_rib must be within {RIB_RANGE}")
        if not RIM_RANGE[0] <= p.lattice_rim <= RIM_RANGE[1]:
            raise ValueError(f"lattice_rim must be within {RIM_RANGE}")
        if effective_top(p) > C.PROFILE_HEIGHT_RAW - p.lattice_rib / 2 + 1e-9:
            # above this the rib is wider than the profile ridge and its top becomes a bridge when flipped
            raise ValueError("lattice needs plate_top <= 4.65 - lattice_rib/2")


def effective_params(p: Params) -> Params:
    """Params to build with: top_slice re-expressed from plate_top, lip removed for lattice.

    Returns p unchanged when no lightweight option is active.
    """
    if not is_active(p):
        return p
    kw = {}
    if requested_top(p) is not None:
        stacked = p.stacked_print_slice if p.stacked_print else 0
        kw["top_slice"] = C.PROFILE_HEIGHT_RAW - effective_top(p) - stacked
    if p.lightweight_style == STYLE_LATTICE:
        kw["remove_bottom_lip"] = True
    return p.replace(**kw) if kw else p


def effective_height(p: Params) -> float:
    """Real total height of a segment built with p (use instead of p.total_height)."""
    return effective_params(p).total_height


def for_stacking(p: Params) -> Params:
    """Params for a flipped stacked print: hollow plates get a closed bottom skin."""
    if p.hollow and p.hollow_bottom_skin < STACKING_HOLLOW_SKIN:
        return p.replace(hollow_bottom_skin=STACKING_HOLLOW_SKIN)
    return p


def grid_lines(desc: SegmentDescriptor) -> tuple:
    """Segment-local x and y coordinates of every grid line (cell edges), as padding_void() places them."""
    sx, sy = desc.size
    gx0 = -sx / 2 + desc.padding[C.WEST]
    gy0 = -sy / 2 + desc.padding[C.SOUTH]
    xs = [gx0 + v * C.BASEPLATE_DIMENSIONS[0] for v in cumulate(desc.trace[0])]
    ys = [gy0 + v * C.BASEPLATE_DIMENSIONS[1] for v in cumulate(desc.trace[1])]
    return xs, ys


def lattice_keep_mask(desc: SegmentDescriptor, p: Params, solid_cells=()) -> mf.CrossSection:
    """2D region the lattice style keeps (intersected with the lipless plate)."""
    xs, ys = grid_lines(desc)
    P, w, rim = p.lattice_post, p.lattice_rib, p.lattice_rim
    keep = []
    for x in xs:
        keep.append(scad.square((w, _BIG), center=True).translate((x, 0)))
        for y in ys:
            keep.append(scad.square((P, P), center=True).translate((x, y)))
    for y in ys:
        keep.append(scad.square((_BIG, w), center=True).translate((0, y)))
    inner = (xs[-1] - xs[0] - 2 * rim, ys[-1] - ys[0] - 2 * rim)
    outside = scad.square((_BIG, _BIG), center=True)
    if inner[0] > 0 and inner[1] > 0:
        outside = scad.difference2d(outside, [scad.square(inner).translate((xs[0] + rim, ys[0] + rim))])
    keep.append(outside)
    for (cx, cy), dim in solid_cells:
        keep.append(scad.square(dim, center=True).translate((cx, cy)))
    return scad.union2d(keep)


def build_lightweight_segment(desc: SegmentDescriptor, p: Params) -> mf.Manifold:
    validate(p)
    q = effective_params(p)
    parts = segment_parts(desc, q)
    subtract = parts["subtract"]
    th, eh = q.total_height, q.extra_height

    if q.hollow and parts["cores"] is not None:
        core = parts["cores"]
        z0 = q.hollow_bottom_skin if q.hollow_bottom_skin > 0 else -eh - 1
        z1 = th - eh - HOLLOW_CAP if requested_top(p) is not None else th + 1
        if q.hollow_bottom_skin > 0 or requested_top(p) is not None:
            core = core ^ scad.cube((_BIG, _BIG, z1 - z0), (-_BIG / 2, -_BIG / 2, z0))
        if q.hollow_bottom_skin > 0:
            xs, ys = grid_lines(desc)
            plugs = scad.union2d([scad.square((HOLLOW_NODE_PLUG, HOLLOW_NODE_PLUG), center=True).translate((x, y))
                                  for x in xs for y in ys])
            core = core - scad.linear_extrude(plugs, th + 2).translate((0, 0, -eh - 1))
        subtract.append(core)

    open_padding = ((q.hollow and q.hollow_padding == C.HOLLOW_PADDING_OPEN_FRAME) or q.open_frame_padding
                    or q.lightweight_style == STYLE_LATTICE)
    if open_padding:
        subtract.append(open_frame_void(desc, parts["rect"], q))

    m = scad.batch([parts["solid"]] + subtract, mf.OpType.Subtract)
    if q.lightweight_style == STYLE_LATTICE:
        mask = lattice_keep_mask(desc, q, parts["solid_cells"])
        m = m ^ scad.linear_extrude(mask, th + 2).translate((0, 0, -eh - 1))
    return m
