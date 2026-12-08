"""Lightweight Gridfinity bins, split to fit the printer.

    from gridflock.bins import BinSpec, build_bin, split_bin
    spec = BinSpec(w=2, d=3, u=4, label=True, scoop=True)
    pieces = split_bin(spec, bed=(256, 256))     # [Piece(name, manifold, cells, ...)]

Design (numbers from kennetek/gridfinity-rebuilt-openscad unless noted):

- Footprint n*42 - 0.5, outer corner radius 3.75. Foot profile per cell, bottom up:
  35.6 square r0.8 at z0 -> 45 deg to z0.8 -> vertical to z2.6 -> 45 deg to 41.5 r3.75 at z4.75.
- Height 7*U including the foot; no stacking lip by default (optional lip adds 4.4 on top).
- Bins stand on the drawer floor (GridStack plates have no floor under the pockets, see
  lightweight.py), so a drawer with H mm of clearance takes U = floor((H - DRAWER_CLEARANCE) / 7).
- Flat interior floor: a FLOOR_T slab whose top is at z = 4.75 + FLOOR_T (lower than rebuilt's 7,
  so a 2U bin keeps 8 mm inside). The feet are solid (slicer infill) by default: the bed sees the
  whole foot. base="ribbed" makes each foot hollow instead: a FOOT_WALL shell following the foot
  profile, open on the bed side, with a RIB cross (Bambu Studio bridges each quadrant, longest
  bridge line 26 mm). It is ~20 % lighter, but printed bins lifted off the bed: only the shell
  and the ribs touch it.
- Walls WALL thick (two perimeters at 0.4 nozzle).
- Label: a horizontal shelf along the back wall, flush with the top, LABEL_DEPTH clear for 12 mm
  label-maker tape (Brother TZe / Dymo D1 12 mm), 45 deg underside so it prints without support.
  Read from above, the way a drawer is looked into.
- Scoop: a quarter-round fillet between the floor and the front wall.
- Compartments: cols x rows, split by evenly spaced DIVIDER walls as tall as the bin.

Splitting (bins larger than the bed): cut on grid lines into the fewest, most even pieces that
fit the bed (7 cells on a 6-cell bed -> 4 + 3), and every piece is a complete bin with its own
walls, label and scoop. No joints, glue or assembly: the pieces sit side by side in the baseplate.
The cost is one extra wall per seam (~1.8 mm of width, ~1 g). Printed seam clips lock the pieces
together: an upside-down U that snaps over the two touching walls at the rim, so the pieces lift
out of the drawer as one bin. They print in the same file, standing on their U profile. Only the back
row of pieces gets the label shelf and only the front row the scoop, so no seam wall carries either.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

import manifold3d as mf
import numpy as np

PITCH = 42.0
UNIT_H = 7.0
GAP = 0.5                         # bin outline = n*42 - GAP
OUTER_R = 3.75
# foot profile, bottom up: (inset from the cell's 41.5 outline, z)
FOOT = ((2.95, 0.0), (2.15, 0.8), (2.15, 2.6), (0.0, 4.75))
FOOT_H = FOOT[-1][1]
FN = 32                           # corner segments per full circle

WALL = 0.9
FLOOR_T = 1.0
FLOOR_TOP = FOOT_H + FLOOR_T      # 5.75
FOOT_WALL = 1.0                   # hollow-foot shell, measured horizontally
RIB = 0.9
LIP_H = 4.4
LIP = ((2.6, 0.0), (1.9, 0.7), (1.9, 2.5), (0.0, 4.4))   # (inset from the outline, z above 7U)
LIP_TIP = 0.4                     # the knife edge at the lip top is cut off flat this far down

LABEL_TAPE = 12.0                 # label-maker tape width
LABEL_DEPTH = 13.0                # clear shelf depth for it
LABEL_T = 1.2                     # shelf thickness at its front edge
SCOOP_R_MAX = 12.0
DIVIDER = 0.9                     # two perimeters
MIN_COMPARTMENT = 10.0            # narrowest compartment allowed

BED_MARGIN = 2.0                  # kept clear around pieces at the bed edge
PLATE_SPACING = 6.0               # between pieces on one build plate

MIN_U, MAX_U = 2, 20
MAX_CELLS = 12
DRAWER_CLEARANCE = 1.5            # mm left between the bin top and whatever is above the drawer


def max_units(drawer_height: float, lip: bool = False) -> int:
    """Tallest bin (in 7 mm units) for a drawer with this much clear height above its floor."""
    usable = drawer_height - DRAWER_CLEARANCE - (LIP_H - LIP_TIP if lip else 0.0)
    return int(math.floor(usable / UNIT_H + 1e-9))


@dataclass(frozen=True)
class BinSpec:
    w: int = 1                    # cells left-right
    d: int = 1                    # cells front-back
    u: int = 3                    # height units (7 mm)
    label: bool = True
    scoop: bool = False
    lip: bool = False
    base: str = "solid"           # "solid" | "ribbed" (hollow feet: lighter, but poor bed adhesion)
    cols: int = 1                 # compartments left-right (dividers run front-back)
    rows: int = 1                 # compartments front-back (dividers run left-right)

    def __post_init__(self):
        for k in ("w", "d"):
            v = getattr(self, k)
            if not isinstance(v, int) or not 1 <= v <= MAX_CELLS:
                raise ValueError(f"{k} must be a whole number of cells, 1..{MAX_CELLS}")
        if not isinstance(self.u, int) or not MIN_U <= self.u <= MAX_U:
            raise ValueError(f"u must be {MIN_U}..{MAX_U} units")
        if self.base not in ("ribbed", "solid"):
            raise ValueError("base must be 'ribbed' or 'solid'")
        W, D = self.size
        for k, inner in (("cols", W - 2 * WALL), ("rows", D - 2 * WALL)):
            n = getattr(self, k)
            if not isinstance(n, int) or n < 1:
                raise ValueError(f"{k} must be a whole number, at least 1")
            if (inner - (n - 1) * DIVIDER) / n < MIN_COMPARTMENT:
                raise ValueError(f"{n} compartments do not fit: each must be at least {MIN_COMPARTMENT:g} mm wide")

    @property
    def size(self) -> tuple:
        return (self.w * PITCH - GAP, self.d * PITCH - GAP)

    @property
    def height(self) -> float:
        return self.u * UNIT_H

    @property
    def total_height(self) -> float:
        return self.height + (LIP_H - LIP_TIP if self.lip else 0.0)

    @property
    def interior_height(self) -> float:
        return self.height - FLOOR_TOP

    @property
    def scoop_radius(self) -> float:
        if not self.scoop:
            return 0.0
        return max(0.0, min(SCOOP_R_MAX, self.interior_height - 2.0))


# ============================================================================ 2D / loft helpers
def rounded_rect(w: float, d: float, r: float, cx: float = 0.0, cy: float = 0.0, fn: int = FN) -> np.ndarray:
    """CCW ring of a w x d rectangle centred on (cx, cy) with corner radius r; always 4*(fn//4+1) points."""
    r = max(min(r, w / 2 - 1e-4, d / 2 - 1e-4), 0.05)
    q = max(fn // 4, 2)
    pts = []
    for sx, sy, a0 in ((1, 1, 0), (-1, 1, 90), (-1, -1, 180), (1, -1, 270)):
        ox, oy = cx + sx * (w / 2 - r), cy + sy * (d / 2 - r)
        for k in range(q + 1):
            a = math.radians(a0 + 90 * k / q)
            pts.append((ox + r * math.cos(a), oy + r * math.sin(a)))
    return np.asarray(pts)


def rr_prism(w, d, r, z0, z1, cx=0.0, cy=0.0) -> mf.Manifold:
    cs = mf.CrossSection([rounded_rect(w, d, r, cx, cy)])
    return mf.Manifold.extrude(cs, z1 - z0).translate((0, 0, z0))


def loft(rings) -> mf.Manifold:
    """Convex rings [(z, ring)] with equal point counts -> solid (rings must be convex, z increasing)."""
    from .scad import ring_stack
    return ring_stack(rings)


def box(x0, y0, z0, x1, y1, z1) -> mf.Manifold:
    return mf.Manifold.cube((x1 - x0, y1 - y0, z1 - z0)).translate((x0, y0, z0))


def _union(items) -> mf.Manifold:
    items = [m for m in items if m is not None and not m.is_empty()]
    if not items:
        return mf.Manifold()
    return items[0] if len(items) == 1 else mf.Manifold.batch_boolean(items, mf.OpType.Add)


def _yz_prism(poly_yz, x0, x1) -> mf.Manifold:
    """Extrude a (y, z) polygon along +x from x0 to x1."""
    pts = np.asarray(poly_yz, dtype=float)
    if _area(pts) < 0:
        pts = pts[::-1]
    cs = mf.CrossSection([pts])
    # extrude along z, then map (u, v, w) = (y, z, x) -> (x, y, z)
    m = mf.Manifold.extrude(cs, x1 - x0)
    mat = np.array([[0, 0, 1, x0], [1, 0, 0, 0], [0, 1, 0, 0]], dtype=float)
    return m.transform(mat)


def _area(p) -> float:
    x, y = p[:, 0], p[:, 1]
    return 0.5 * float(np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y))


# ============================================================================ bin solid
def cell_centers(spec: BinSpec):
    for i in range(spec.w):
        for j in range(spec.d):
            yield ((i - (spec.w - 1) / 2) * PITCH, (j - (spec.d - 1) / 2) * PITCH)


def _foot(cx, cy) -> mf.Manifold:
    c = PITCH - GAP
    return loft([(z, rounded_rect(c - 2 * s, c - 2 * s, OUTER_R - s, cx, cy)) for s, z in FOOT])


def _foot_cavity(cx, cy) -> mf.Manifold:
    """Inside of a hollow foot: the foot profile moved in by FOOT_WALL, open below z=0, roof at
    FOOT_H (the floor slab), minus a rib cross."""
    c = PITCH - GAP
    t = FOOT_WALL
    rings = [(-1.0, FOOT[0][0])] + list((z, s) for s, z in FOOT)
    rings = [(z, rounded_rect(c - 2 * (s + t), c - 2 * (s + t), max(OUTER_R - s - t, 0.3), cx, cy))
             for z, s in [(z, s) for z, s in rings]]
    cav = loft(rings)
    ribs = _union([box(cx - RIB / 2, cy - c, -2, cx + RIB / 2, cy + c, FOOT_H + 1),
                   box(cx - c, cy - RIB / 2, -2, cx + c, cy + RIB / 2, FOOT_H + 1)])
    return cav - ribs


def build_bin(spec: BinSpec) -> mf.Manifold:
    """The whole bin, centred on the origin in XY, bottom at z=0."""
    W, D = spec.size
    H = spec.height
    centers = list(cell_centers(spec))
    feet = _union([_foot(x, y) for x, y in centers])
    body = rr_prism(W, D, OUTER_R, FOOT_H, H)
    solid = feet + body
    iw, idp = W - 2 * WALL, D - 2 * WALL
    ir = OUTER_R - WALL
    cut = [rr_prism(iw, idp, ir, FLOOR_TOP, H + 1)]
    if spec.base == "ribbed":
        cut += [_foot_cavity(x, y) for x, y in centers]
    solid = mf.Manifold.batch_boolean([solid] + cut, mf.OpType.Subtract)

    adds = []
    yf, yb = -idp / 2, idp / 2          # inner front / back wall faces
    x0, x1 = -iw / 2, iw / 2
    if spec.label:
        adds.append(_label_shelf(spec, x0, x1, yb))
    if spec.scoop_radius > 0.5:
        adds.append(_scoop(spec, x0, x1, yf))
    if spec.lip:
        adds.append(_lip(spec))
    for k in range(1, spec.cols):          # dividers, evenly spaced, as tall as the bin
        x = x0 + (iw + DIVIDER) * k / spec.cols - DIVIDER
        adds.append(box(x, yf - 1, FLOOR_TOP - 0.01, x + DIVIDER, yb + 1, H))
    for k in range(1, spec.rows):
        y = yf + (idp + DIVIDER) * k / spec.rows - DIVIDER
        adds.append(box(x0 - 1, y, FLOOR_TOP - 0.01, x1 + 1, y + DIVIDER, H))
    if adds:
        # clip additions to the inside of the outer wall so their ends meet the rounded corners
        inner = rr_prism(W - 0.01, D - 0.01, OUTER_R, FLOOR_TOP - 0.01, spec.total_height)
        solid = solid + (_union(adds) ^ inner)
    return solid


def _label_shelf(spec, x0, x1, yb) -> mf.Manifold:
    H = spec.height
    y_front = yb - LABEL_DEPTH
    z_low = H - LABEL_T - LABEL_DEPTH     # 45 deg underside meets the back wall here
    pts = [(yb + 0.01, H), (y_front, H), (y_front, H - LABEL_T), (yb + 0.01, z_low)]
    if z_low < FLOOR_TOP:                 # short bin: the underside reaches the floor first
        y_hit = y_front + (H - LABEL_T - FLOOR_TOP)
        pts = [(yb + 0.01, H), (y_front, H), (y_front, H - LABEL_T), (y_hit, FLOOR_TOP - 0.01),
               (yb + 0.01, FLOOR_TOP - 0.01)]
    return _yz_prism(pts, x0 - 1, x1 + 1)


def _scoop(spec, x0, x1, yf) -> mf.Manifold:
    r = spec.scoop_radius
    z = FLOOR_TOP
    n = 16
    curve = [(yf + r - r * math.sin(a), z + r - r * math.cos(a)) for a in np.linspace(0, math.pi / 2, n)]
    pts = [(yf - 0.01, z - 0.01)] + curve[::1] + [(yf - 0.01, z + r)]
    return _yz_prism(pts, x0 - 1, x1 + 1)


def _lip(spec) -> mf.Manifold:
    W, D = spec.size
    H = spec.height
    outer = rr_prism(W, D, OUTER_R, H - 0.01, H + LIP_H - LIP_TIP)
    s_wall = WALL
    # the spec profile, continued 1 mm past the top at 45 deg so the cut is clean
    rings = [(H - (LIP[0][0] - s_wall) - 0.01, s_wall)] + [(H + z, s) for s, z in LIP] + [(H + LIP_H + 1.0, -1.0)]
    rings = [(z, rounded_rect(W - 2 * s, D - 2 * s, max(OUTER_R - s, 0.3))) for z, s in rings]
    support = rr_prism(W, D, OUTER_R, H - (LIP[0][0] - s_wall), H)
    return (outer + support) - loft(rings)


# ============================================================================ splitting
@dataclass
class Piece:
    name: str
    manifold: mf.Manifold         # in bin coordinates (centred on the whole bin)
    cells: tuple                  # (cells wide, cells deep)
    origin_cell: tuple            # (i, j) of its front-left cell in the bin
    bbox: tuple = field(default=())   # (x0, y0, z0, x1, y1, z1)

    @property
    def size(self) -> tuple:
        b = self.bbox
        return (b[3] - b[0], b[4] - b[1], b[5] - b[2])


def _even_split(n: int, k: int) -> list:
    base, extra = divmod(n, k)
    return [base + 1] * extra + [base] * (k - extra)


def max_cells_for(free: tuple) -> tuple:
    """Largest cell count per axis of a piece on a free bed rectangle (w, d)."""
    fw, fd = free
    return (int((fw - 2 * BED_MARGIN + GAP) // PITCH), int((fd - 2 * BED_MARGIN + GAP) // PITCH))


def plan_split(spec: BinSpec, free: tuple) -> tuple | None:
    """(splits_x, splits_y): cell counts per piece along each axis, fewest pieces first, pieces
    allowed to rotate 90 deg on the bed. None if not even a 1x1 fits."""
    mx, my = max_cells_for(free)
    if min(mx, my) < 1:
        return None
    best = None
    for kx in range(1, spec.w + 1):
        for ky in range(1, spec.d + 1):
            px, py = _even_split(spec.w, kx), _even_split(spec.d, ky)
            a, b = max(px), max(py)
            fits = (a <= mx and b <= my) or (a <= my and b <= mx)
            if not fits:
                continue
            key = (kx * ky, max(kx, ky))
            if best is None or key < best[0]:
                best = (key, px, py)
    return None if best is None else (best[1], best[2])


def split_bin(spec: BinSpec, free: tuple = (256.0, 256.0)) -> list:
    """Pieces of the bin, each fitting a free bed rectangle `free` (w, d), possibly rotated.
    Every piece is a complete bin of its own (walls, label, scoop): nothing to glue or assemble."""
    plan = plan_split(spec, free)
    if plan is None:
        raise ValueError("the printer bed is too small for even one Gridfinity cell")
    px, py = plan
    pieces = []
    multi = len(px) * len(py) > 1
    for a, cw in enumerate(px):
        for b, cd in enumerate(py):
            # one label shelf (back row) and one scoop (front row) per assembled bin: a shelf or
            # scoop on a seam wall would also block the clip there
            sub = replace(spec, w=cw, d=cd, label=spec.label and b == len(py) - 1, scoop=spec.scoop and b == 0,
                          cols=max(1, round(spec.cols * cw / spec.w)), rows=max(1, round(spec.rows * cd / spec.d)))
            ox, oy = sum(px[:a]), sum(py[:b])
            # centre of the piece in the coordinates of the whole (unsplit) bin
            cx = (ox + cw / 2 - spec.w / 2) * PITCH
            cy = (oy + cd / 2 - spec.d / 2) * PITCH
            m = build_bin(sub).translate((cx, cy, 0))
            name = f"{spec_name(spec)}_part{len(pieces) + 1}" if multi else spec_name(spec)
            pieces.append(Piece(name, m, (cw, cd), (ox, oy), tuple(m.bounding_box())))
    return pieces


def spec_name(spec: BinSpec) -> str:
    opts = "".join(s for s, on in (("L", spec.label), ("S", spec.scoop), ("P", spec.lip)) if on)
    comp = f"_c{spec.cols}x{spec.rows}" if spec.cols * spec.rows > 1 else ""
    return f"bin_{spec.w}x{spec.d}x{spec.u}u{comp}" + (f"_{opts}" if opts else "")


# ============================================================================ seam clips
CLIP_LEN = 12.0                  # along the seam
CLIP_LEG = 1.2
CLIP_DEPTH = 7.0                 # how far the legs reach down the walls
CLIP_TOP = 1.2
CLIP_SLOT = 2 * WALL + GAP + 0.15    # two walls + the gap between the bins, plus play
CLIP_SNAP = 0.15                 # inward nub at each leg tip


def clip_manifold() -> mf.Manifold:
    """One seam clip in print orientation: U profile in XY, extruded CLIP_LEN up (no overhangs).
    In use it is turned so the slot opens downward over the walls."""
    g, t, h = CLIP_SLOT, CLIP_LEG, CLIP_DEPTH
    x0, x1 = -g / 2 - t, g / 2 + t
    n = CLIP_SNAP
    prof = [(x0, 0), (-g / 2 + n, 0), (-g / 2 + n, 0.6), (-g / 2, 1.2), (-g / 2, h), (g / 2, h),
            (g / 2, 1.2), (g / 2 - n, 0.6), (g / 2 - n, 0), (x1, 0), (x1, h + CLIP_TOP), (x0, h + CLIP_TOP)]
    cs = mf.CrossSection([np.asarray(prof, float)])
    return mf.Manifold.extrude(cs, CLIP_LEN)


def seam_clips(spec: BinSpec, pieces: list) -> list:
    """Clip poses in whole-bin coordinates: [(x, y, along)] with along 'y' (a seam x=const, clip
    runs along y) or 'x'. Two per seam segment where it is long enough, kept clear of the label
    shelf and the rounded corners."""
    if len(pieces) < 2 or spec.lip:
        return []
    out = []
    for p in pieces:
        i, j = p.origin_cell
        cw, cd = p.cells
        x0 = (i - spec.w / 2) * PITCH
        y0 = (j - spec.d / 2) * PITCH
        if i + cw < spec.w:                    # seam on the right of this piece
            ya, yb = y0 + 8, y0 + cd * PITCH - 8 - (LABEL_DEPTH + 2 if spec.label and j + cd == spec.d else 0)
            out += [(x0 + cw * PITCH, y, "y") for y in _spots(ya, yb)]
        if j + cd < spec.d:                    # seam behind this piece
            xa, xb = x0 + 8, x0 + cw * PITCH - 8
            out += [(x, y0 + cd * PITCH, "x") for x in _spots(xa, xb)]
    return out


def _spots(a: float, b: float) -> list:
    L = b - a - CLIP_LEN
    if L < 0:
        return [(a + b) / 2] if b - a > CLIP_LEN * 0.6 else []
    n = 1 if L < 40 else 2
    return [a + CLIP_LEN / 2 + L * (k + 0.5) / n for k in range(n)] if n == 1 else \
           [a + CLIP_LEN / 2 + 4, b - CLIP_LEN / 2 - 4]


def clip_in_place(spec: BinSpec, pose) -> mf.Manifold:
    """A clip as it sits on the assembled bin (slot down over the walls), for the preview."""
    x, y, along = pose
    c = clip_manifold().translate((0, 0, -CLIP_LEN / 2))     # centred along its length
    # print frame: profile across = x, height = y, length = z -> use: across = seam normal, up = z
    m = c.transform(np.array([[1, 0, 0, 0], [0, 0, -1, 0], [0, 1, 0, 0]], float))  # leg tips down
    m = m.translate((0, 0, spec.height - CLIP_DEPTH))   # slot roof rests on the rim
    if along == "x":
        m = m.rotate((0, 0, 90))
    return m.translate((x, y, 0))



# ============================================================================ printer bed + export
def free_rect(printer) -> tuple:
    """(x0, y0, w, d): the largest rectangle of the printer's bed clear of its keep-outs."""
    x0, y0 = printer.bed_origin
    W, D = printer.bed_size
    rect = (x0, y0, x0 + W, y0 + D)
    for k in printer.keepouts():
        cands = []
        X0, Y0, X1, Y1 = rect
        for r in ((max(X0, k[2]), Y0, X1, Y1), (X0, Y0, min(X1, k[0]), Y1),
                  (X0, max(Y0, k[3]), X1, Y1), (X0, Y0, X1, min(Y1, k[1]))):
            if r[2] > r[0] and r[3] > r[1]:
                cands.append(r)
        if k[2] <= X0 or k[0] >= X1 or k[3] <= Y0 or k[1] >= Y1:
            continue                       # keep-out outside the current rectangle
        rect = max(cands, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))
    return (rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1])


def pack(sizes, free_wd) -> list:
    """Shelf-pack piece footprints [(w, d)] onto build plates of free_wd. Returns, per input,
    (plate, x, y, rotated) with (x, y) the min corner inside the free rectangle."""
    fw, fd = free_wd[0] - 2 * BED_MARGIN, free_wd[1] - 2 * BED_MARGIN
    order = sorted(range(len(sizes)), key=lambda i: -max(sizes[i]))
    out = [None] * len(sizes)
    plates = []                            # per plate: list of shelves [y, height, x_cursor]
    for i in order:
        w, d = sizes[i]
        if not ((w <= fw and d <= fd) or (d <= fw and w <= fd)):
            raise ValueError(f"piece {w:.1f} x {d:.1f} mm does not fit the bed")
        placed = False
        for pi, shelves in enumerate(plates):
            for sh in shelves:
                for rot in (False, True):
                    pw, pd = (d, w) if rot else (w, d)
                    if pd <= sh[1] + 1e-6 and sh[2] + pw <= fw + 1e-6:
                        out[i] = (pi, sh[2], sh[0], rot)
                        sh[2] += pw + PLATE_SPACING
                        placed = True
                        break
                if placed:
                    break
            if not placed:
                top = (shelves[-1][0] + shelves[-1][1] + PLATE_SPACING) if shelves else 0.0
                for rot in (False, True):
                    pw, pd = (d, w) if rot else (w, d)
                    if top + pd <= fd + 1e-6 and pw <= fw + 1e-6:
                        shelves.append([top, pd, pw + PLATE_SPACING])
                        out[i] = (pi, 0.0, top, rot)
                        placed = True
                        break
            if placed:
                break
        if not placed:
            rot = not (w <= fw and d <= fd)
            pw, pd = (d, w) if rot else (w, d)
            plates.append([[0.0, pd, pw + PLATE_SPACING]])
            out[i] = (len(plates) - 1, 0.0, 0.0, rot)
    return out


# Lean bin print settings (per object): two walls, the 1 mm floor is 5 layers of 0.2.
BIN_SETTINGS = {"wall_loops": 2, "top_shell_layers": 4, "bottom_shell_layers": 3,
                "sparse_infill_density": "10%"}


@dataclass
class BinPrint:
    spec: BinSpec
    count: int
    printer: object
    pieces: list                  # Piece of ONE bin
    clips: list                   # seam clip poses of ONE bin (whole-bin coordinates)
    placements: list              # [(copy, kind, index, plate, x, y, rotated)], kind "piece" | "clip"
    n_plates: int


def plan_bins(spec: BinSpec, count: int, printer) -> BinPrint:
    fx, fy, fw, fd = free_rect(printer)
    if spec.total_height > printer.max_height:
        raise ValueError(f"the bin is {spec.total_height:g} mm tall; the {printer.short_name} prints up to {printer.max_height:g} mm")
    pieces = split_bin(spec, (fw, fd))
    clips = seam_clips(spec, pieces)
    cb = clip_manifold().bounding_box()
    clip_wd = (cb[3] - cb[0], cb[4] - cb[1])
    items = [(c, "piece", k) for c in range(count) for k in range(len(pieces))]
    items += [(c, "clip", k) for c in range(count) for k in range(len(clips))]
    sizes = [pieces[k].size[:2] if kind == "piece" else clip_wd for _, kind, k in items]
    pl = pack(sizes, (fw, fd))
    placements = [(c, kind, k, plate, fx + BED_MARGIN + x, fy + BED_MARGIN + y, rot)
                  for (c, kind, k), (plate, x, y, rot) in zip(items, pl)]
    return BinPrint(spec, count, printer, pieces, clips, placements, 1 + max(p[3] for p in placements))


def placed_manifold(bp: BinPrint, placement) -> mf.Manifold:
    """A piece or clip moved to its bed position (min corner at x, y; bottom on the bed)."""
    c, kind, k, plate, x, y, rot = placement
    m = bp.pieces[k].manifold if kind == "piece" else clip_manifold()
    if rot:
        m = m.rotate((0, 0, 90))
    b = m.bounding_box()
    return m.translate((x - b[0], y - b[1], -b[2]))


def placement_name(bp: BinPrint, placement) -> str:
    c, kind, k = placement[:3]
    base = bp.pieces[k].name if kind == "piece" else f"{spec_name(bp.spec)}_clip{k + 1}"
    return base + (f"_{c + 1}" if bp.count > 1 else "")


def export_bins_3mf(bp: BinPrint, path) -> None:
    from . import export3mf as ex
    from .job import printer_export
    from .stacking import mesh_arrays
    pe = printer_export(bp.printer.id)
    plates = [[] for _ in range(bp.n_plates)]
    for pl in bp.placements:
        plate = pl[3]
        v, f = mesh_arrays(placed_manifold(bp, pl))
        name = placement_name(bp, pl)
        plates[plate].append(ex.StackObject(name, [ex.Part(name, v, f, 1)], settings=dict(BIN_SETTINGS),
                                            absolute_xy=True))
    ex.write_bambu_3mf(path, plates, filament_names=[pe["filaments"][0]], filament_colors=["#9AA6B2"],
                       printer=pe["printer"], process=pe["process"], bed_type=pe["bed_type"],
                       layer_height=0.2, material_defaults=None,
                       plate_names=[f"bins {i + 1}" for i in range(bp.n_plates)])
