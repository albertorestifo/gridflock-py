"""Minimal OpenSCAD-semantics primitives on top of manifold3d.

Curve discretisation follows OpenSCAD 2026 exactly:
- get_fragments_from_r() for $fn/$fa/$fs,
- circle(): vertices at 360*i/n starting at angle 0,
- rotate_extrude(angle=a): ceil(n*a/360) fragments, vertices at a*k/fragments,
- offset(r=...) / offset(delta=...): Clipper2 ClipperOffset (round joins step 360/n from the
  incoming edge normal, ceil(steps) points, then the outgoing normal; concave corners get the
  3-point treatment; result is a Positive-fill union).
"""
from __future__ import annotations

import math

import manifold3d as mf
import numpy as np

GRID_FINE = 0.00000095367431640625


def get_fragments_from_r(r: float, fn: float, fs: float = 2.0, fa: float = 12.0) -> int:
    if r < GRID_FINE:
        return 3
    if fn > 0.0:
        return int(fn) if fn >= 3 else 3
    return int(math.ceil(max(min(360.0 / fa, r * 2 * math.pi / fs), 5)))


# ---------------------------------------------------------------------------- trig / transforms
def sin_degrees(x: float) -> float:
    """OpenSCAD sin_degrees: exact for multiples of 90."""
    m = math.fmod(x, 360.0)
    if m < 0:
        m += 360.0
    if m == 0 or m == 180:
        return 0.0
    if m == 90:
        return 1.0
    if m == 270:
        return -1.0
    return math.sin(math.radians(x))


def cos_degrees(x: float) -> float:
    return sin_degrees(x + 90.0)


def m_translate(v) -> np.ndarray:
    m = np.eye(4)
    m[0, 3], m[1, 3] = v[0], v[1]
    if len(v) > 2:
        m[2, 3] = v[2]
    return m


def m_rotate(a) -> np.ndarray:
    """OpenSCAD rotate([x, y, z]) (or rotate(z) for a scalar): Rz * Ry * Rx."""
    if not hasattr(a, "__len__"):
        a = (0, 0, a)
    cx, sx = cos_degrees(a[0]), sin_degrees(a[0])
    cy, sy = cos_degrees(a[1]), sin_degrees(a[1])
    cz, sz = cos_degrees(a[2]), sin_degrees(a[2])
    rx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]])
    ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
    rz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]])
    m = np.eye(4)
    m[:3, :3] = rz @ ry @ rx
    return m


def m_scale(v) -> np.ndarray:
    m = np.eye(4)
    m[0, 0], m[1, 1] = v[0], v[1]
    if len(v) > 2:
        m[2, 2] = v[2]
    return m


def apply(man: mf.Manifold, m: np.ndarray) -> mf.Manifold:
    return man.transform(np.asarray(m[:3, :], dtype=np.float64))


def apply2d(cs: mf.CrossSection, m: np.ndarray) -> mf.CrossSection:
    """Apply the xy part of a 4x4 matrix to a CrossSection."""
    return cs.transform(np.array([[m[0, 0], m[0, 1], m[0, 3]], [m[1, 0], m[1, 1], m[1, 3]]], dtype=np.float64))


# ---------------------------------------------------------------------------- 2D primitives
def cs_from_paths(paths, fillrule=mf.FillRule.Positive) -> mf.CrossSection:
    paths = [np.asarray(p, dtype=np.float64) for p in paths if len(p) >= 3]
    if not paths:
        return mf.CrossSection()
    return mf.CrossSection(paths, fillrule)


def square(size, center=False) -> mf.CrossSection:
    sx, sy = (size, size) if not hasattr(size, "__len__") else size
    if sx <= 0 or sy <= 0:
        return mf.CrossSection()
    x0, y0 = (-sx / 2, -sy / 2) if center else (0.0, 0.0)
    return cs_from_paths([[(x0, y0), (x0 + sx, y0), (x0 + sx, y0 + sy), (x0, y0 + sy)]])


def circle_points(r: float, fn: int) -> np.ndarray:
    n = get_fragments_from_r(r, fn)
    return np.array([(r * cos_degrees(360.0 * i / n), r * sin_degrees(360.0 * i / n)) for i in range(n)])


def circle(r: float, fn: int) -> mf.CrossSection:
    if r <= 0:
        return mf.CrossSection()
    return cs_from_paths([circle_points(r, fn)])


def polygon(points) -> mf.CrossSection:
    return cs_from_paths([points], mf.FillRule.NonZero)


def union2d(items) -> mf.CrossSection:
    items = [c for c in items if not c.is_empty()]
    if not items:
        return mf.CrossSection()
    return mf.CrossSection.batch_boolean(items, mf.OpType.Add) if len(items) > 1 else items[0]


def difference2d(a: mf.CrossSection, items) -> mf.CrossSection:
    items = [c for c in items if not c.is_empty()]
    if not items or a.is_empty():
        return a
    return mf.CrossSection.batch_boolean([a] + items, mf.OpType.Subtract)


# ---------------------------------------------------------------------------- offset (Clipper2 semantics)
def _offset_path(path: np.ndarray, delta: float, join: str, fn: int, miter_limit: float) -> list:
    pts = [tuple(p) for p in path]
    # drop consecutive duplicates (Clipper strips them)
    clean = []
    for p in pts:
        if not clean or p != clean[-1]:
            clean.append(p)
    if len(clean) > 1 and clean[0] == clean[-1]:
        clean.pop()
    n = len(clean)
    if n < 3:
        return []
    P = np.array(clean, dtype=np.float64)
    norms = []
    for j in range(n):
        d = P[(j + 1) % n] - P[j]
        h = math.hypot(d[0], d[1])
        norms.append((d[1] / h, -d[0] / h) if h > 0 else (0.0, 0.0))
    abs_delta = abs(delta)
    if join == "round":
        steps_n = get_fragments_from_r(abs_delta, fn)
        # OpenSCAD: arc_tolerance = |delta| * (1 - cos(180/n)); Clipper2: steps_per_360 = pi/acos(1 - arcTol/|delta|)
        arc_tol = abs_delta * (1 - cos_degrees(180.0 / steps_n))
        steps_per_360 = min(math.pi / math.acos(1 - arc_tol / abs_delta), abs_delta * math.pi * 1e12)
        step_sin = math.sin(2 * math.pi / steps_per_360)
        step_cos = math.cos(2 * math.pi / steps_per_360)
        if delta < 0:
            step_sin = -step_sin
        steps_per_rad = steps_per_360 / (2 * math.pi)
    temp_lim = 2.0 / (miter_limit * miter_limit) if miter_limit > 1 else 2.0
    out = []
    k = n - 1
    for j in range(n):
        nk, nj = norms[k], norms[j]
        pj = P[j]
        sin_a = nj[1] * nk[0] - nk[1] * nj[0]
        cos_a = nj[0] * nk[0] + nj[1] * nk[1]
        sin_a = max(-1.0, min(1.0, sin_a))
        if cos_a > -0.999 and sin_a * delta < 0:
            out.append((pj[0] + nk[0] * delta, pj[1] + nk[1] * delta))
            if cos_a < 0.99:
                out.append((pj[0], pj[1]))
            out.append((pj[0] + nj[0] * delta, pj[1] + nj[1] * delta))
        elif cos_a > 0.999 and join != "round":
            q = delta / (cos_a + 1)
            out.append((pj[0] + (nk[0] + nj[0]) * q, pj[1] + (nk[1] + nj[1]) * q))
        elif join == "miter":
            if cos_a > temp_lim - 1:
                q = delta / (cos_a + 1)
                out.append((pj[0] + (nk[0] + nj[0]) * q, pj[1] + (nk[1] + nj[1]) * q))
            else:
                raise NotImplementedError("square join (miter limit exceeded) not needed by the port")
        else:  # round
            angle = math.atan2(sin_a, cos_a)
            ox, oy = nk[0] * delta, nk[1] * delta
            out.append((pj[0] + ox, pj[1] + oy))
            steps = int(math.ceil(steps_per_rad * abs(angle)))
            for _ in range(1, steps):
                ox, oy = ox * step_cos - step_sin * oy, ox * step_sin + oy * step_cos
                out.append((pj[0] + ox, pj[1] + oy))
            out.append((pj[0] + nj[0] * delta, pj[1] + nj[1] * delta))
        k = j
    return out


def offset(cs: mf.CrossSection, *, r: float | None = None, delta: float | None = None, fn: int,
           miter_limit: float = 1e6) -> mf.CrossSection:
    """OpenSCAD offset(r=...) (round joins) or offset(delta=...) (miter joins, chamfer=false)."""
    if cs.is_empty():
        return cs
    if r is not None:
        d, join = r, "round"
    else:
        d, join = delta, "miter"
    if d == 0:
        return cs
    raw = [_offset_path(np.asarray(poly), d, join, fn, miter_limit) for poly in cs.to_polygons()]
    return cs_from_paths([p for p in raw if len(p) >= 3], mf.FillRule.Positive)


# ---------------------------------------------------------------------------- 3D primitives
def cube(size, origin=(0.0, 0.0, 0.0)) -> mf.Manifold:
    if min(size) <= 0:
        return mf.Manifold()
    return mf.Manifold.cube(tuple(float(s) for s in size)).translate(tuple(float(o) for o in origin))


def linear_extrude(cs: mf.CrossSection, height: float) -> mf.Manifold:
    if cs.is_empty() or height <= 0:
        return mf.Manifold()
    return mf.Manifold.extrude(cs, float(height))


def ring_stack(rings) -> mf.Manifold:
    """Loft a stack of convex rings (each an (N,2) CCW array, same N) at increasing z.

    rings: list of (z, ring). Side quads connect corresponding vertices; caps are fans.
    """
    nr = len(rings)
    n = len(rings[0][1])
    verts = np.concatenate([np.column_stack([np.asarray(r, np.float64), np.full(n, z, np.float64)])
                            for z, r in rings])
    tris = []
    for i in range(nr - 1):
        a, b = i * n, (i + 1) * n
        for k in range(n):
            k2 = (k + 1) % n
            tris.append((a + k, a + k2, b + k2))
            tris.append((a + k, b + k2, b + k))
    top = (nr - 1) * n
    for k in range(1, n - 1):
        tris.append((0, k + 1, k))  # bottom, facing -z
        tris.append((top, top + k, top + k + 1))
    mesh = mf.Mesh64(vert_properties=verts, tri_verts=np.asarray(tris, np.uint64))
    m = mf.Manifold(mesh)
    if m.status() != mf.Error.NoError:
        raise RuntimeError(f"ring_stack: invalid mesh {m.status()}")
    return m


def batch(items, op: mf.OpType) -> mf.Manifold:
    items = [m for m in items if not m.is_empty()] if op != mf.OpType.Subtract else items
    if not items:
        return mf.Manifold()
    if op == mf.OpType.Subtract:
        head, tail = items[0], [m for m in items[1:] if not m.is_empty()]
        if head.is_empty() or not tail:
            return head
        return mf.Manifold.batch_boolean([head] + tail, op)
    return items[0] if len(items) == 1 else mf.Manifold.batch_boolean(items, op)
