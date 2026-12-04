#!/usr/bin/env python3
"""Mock backend for the GridFlock web configurator.

Stdlib only. Serves web/ statically and implements the API contract with
plausible, parameter-driven fake data so the front-end is fully exercisable:

    GET  /api/schema
    POST /api/plan    {config}
    POST /api/mesh    {config, view:"layout"} | {config, view:"stack", stack:int}
    POST /api/export  {config, format:"3mf"|"stl-zip"}

Run:  python3 web/mock_server.py [--port 8765] [--latency 0.12]

The geometry is NOT real GridFlock output: plates are stepped rectilinear
lattices that only resemble a Gridfinity baseplate profile.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import struct
import time
import zipfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent
LATENCY = 0.12

# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

SCHEMA = {
    "groups": [
        {
            "name": "Drawer",
            "params": [
                {"name": "drawer_size", "type": "vec2", "default": [280, 504], "min": 42, "max": 2000, "step": 1,
                 "unit": "mm", "labels": ["W", "D"],
                 "help": "Inner width and depth of the drawer the baseplate has to fill."},
                {"name": "sets", "type": "int", "default": 1, "min": 1, "max": 50, "step": 1,
                 "help": "How many identical drawers to print plates for. Multiplies every segment count."},
                {"name": "grid_pitch", "type": "number", "default": 42, "min": 20, "max": 100, "step": 0.5, "unit": "mm",
                 "help": "Gridfinity cell pitch. 42 mm is the standard."},
                {"name": "fill_padding", "type": "bool", "default": True,
                 "help": "Extend the outer segments with solid padding so the plate fills the drawer edge to edge."},
            ],
        },
        {
            "name": "Printer",
            "params": [
                {"name": "bed_size", "type": "vec2", "default": [256, 256], "min": 100, "max": 600, "step": 1,
                 "unit": "mm", "labels": ["X", "Y"],
                 "help": "Printable bed area. Segments are never larger than this minus the margins."},
                {"name": "bed_margin", "type": "vec4", "default": [0, 0, 0, 0], "min": 0, "max": 50, "step": 0.5,
                 "unit": "mm", "labels": ["L", "F", "R", "B"],
                 "help": "Keep-out margin on the left, front, right and back of the bed."},
                {"name": "max_height", "type": "number", "default": 256, "min": 20, "max": 600, "step": 1, "unit": "mm",
                 "help": "Build height limit. Stacks are split so they stay below it."},
            ],
        },
        {
            "name": "Segmentation",
            "params": [
                {"name": "split_strategy", "type": "enum", "default": "biggest",
                 "options": [{"value": "biggest", "label": "Biggest that fit"},
                             {"value": "balanced", "label": "Balanced"}],
                 "help": "Biggest: fill the bed, leftovers become a narrow segment. Balanced: equal segments along each axis."},
            ],
        },
        {
            "name": "Plate",
            "params": [
                {"name": "plate_height", "type": "number", "default": 4.65, "min": 2, "max": 12, "step": 0.05, "unit": "mm",
                 "help": "Height of one baseplate. 4.65 mm is the standard Gridfinity profile."},
                {"name": "base_thickness", "type": "number", "default": 0, "min": 0, "max": 5, "step": 0.2, "unit": "mm",
                 "help": "Solid floor under the cells. 0 leaves the cells open. Must be less than the plate height."},
            ],
        },
        {
            "name": "Stacking",
            "params": [
                {"name": "separator_layers", "type": "int", "default": 2, "min": 1, "max": 5, "step": 1,
                 "help": "Layers of separator material printed between two plates."},
                {"name": "layer_height", "type": "number", "default": 0.2, "min": 0.08, "max": 0.32, "step": 0.04, "unit": "mm",
                 "help": "Layer height the stack will be sliced at. Sets separator thickness."},
                {"name": "separator_material", "type": "enum", "default": "petg",
                 "options": [{"value": "petg", "label": "PETG"},
                             {"value": "support_pla", "label": "Support for PLA"}],
                 "help": "Material of the release layers. It must not bond to the plate material."},
                {"name": "max_plates_per_stack", "type": "int", "default": 0, "min": 0, "max": 100, "step": 1,
                 "help": "Cap on plates in one stack. 0 = as many as fit below the height limit."},
                {"name": "prime_tower", "type": "bool", "default": True,
                 "help": "Reserve bed space for the prime tower needed by the material changes."},
                {"name": "prime_tower_size", "type": "vec2", "default": [35, 35], "min": 10, "max": 100, "step": 1,
                 "unit": "mm", "labels": ["W", "D"],
                 "help": "Footprint of the prime tower as configured in the slicer."},
            ],
        },
        {
            "name": "Material estimate",
            "params": [
                {"name": "infill", "type": "int", "default": 15, "min": 0, "max": 100, "step": 5, "unit": "%",
                 "help": "Sparse infill used for the weight estimate."},
                {"name": "pla_density", "type": "number", "default": 1.24, "min": 0.8, "max": 2, "step": 0.01, "unit": "g/cm³",
                 "help": "Density of the plate material."},
                {"name": "petg_density", "type": "number", "default": 1.27, "min": 0.8, "max": 2, "step": 0.01, "unit": "g/cm³",
                 "help": "Density of the separator material."},
            ],
        },
    ],
    "presets": [
        {"name": "My drawer (280×504, P2S, 6 sets)",
         "config": {"drawer_size": [280, 504], "sets": 6, "bed_size": [256, 256], "max_height": 256,
                    "split_strategy": "biggest", "separator_layers": 2, "separator_material": "petg",
                    "prime_tower": True}},
        {"name": "Single 5×5 test plate",
         "config": {"drawer_size": [210, 210], "sets": 1, "fill_padding": False}},
    ],
}

PARAMS = {p["name"]: p for g in SCHEMA["groups"] for p in g["params"]}


class ApiError(Exception):
    def __init__(self, message: str, field: str | None = None, status: int = 422):
        super().__init__(message)
        self.message, self.field, self.status = message, field, status


def resolve_config(raw) -> dict:
    """Fill defaults, coerce and range-check. Raises ApiError(422) with field."""
    if not isinstance(raw, dict):
        raise ApiError("config must be an object")
    cfg = {}
    for name, p in PARAMS.items():
        v = raw.get(name, p["default"])
        t = p["type"]

        def num(x, integer=False):
            if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
                raise ApiError("Expected a number", name)
            if integer and float(x) != int(x):
                raise ApiError("Expected a whole number", name)
            if "min" in p and x < p["min"]:
                raise ApiError(f"Must be at least {p['min']:g}", name)
            if "max" in p and x > p["max"]:
                raise ApiError(f"Must be at most {p['max']:g}", name)
            return int(x) if integer else float(x)

        if t == "number":
            v = num(v)
        elif t == "int":
            v = num(v, True)
        elif t == "bool":
            if not isinstance(v, bool):
                raise ApiError("Expected true or false", name)
        elif t == "enum":
            if v not in [o["value"] for o in p["options"]]:
                raise ApiError("Unknown option", name)
        elif t in ("vec2", "vec4"):
            n = 2 if t == "vec2" else 4
            if not isinstance(v, list) or len(v) != n:
                raise ApiError(f"Expected {n} numbers", name)
            v = [num(x) for x in v]
        cfg[name] = v

    # Cross-field rules the client cannot know from min/max alone.
    if cfg["base_thickness"] >= cfg["plate_height"]:
        raise ApiError(f"Must be less than the plate height ({cfg['plate_height']:g} mm)", "base_thickness")
    if min(cfg["drawer_size"]) < cfg["grid_pitch"]:
        raise ApiError(f"Drawer is smaller than one {cfg['grid_pitch']:g} mm cell", "drawer_size")
    return cfg


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------

def r3(x: float) -> float:
    return round(x + 0.0, 3)


def split_axis(length, pitch, limit, fill, strategy, field):
    """-> (list of (cells, pad_lo, pad_hi)), unused_mm"""
    n = int(math.floor(length / pitch + 1e-9))
    pad_total = length - n * pitch if fill else 0.0
    pad = pad_total / 2
    unused = 0.0 if fill else length - n * pitch
    if limit < pitch + pad:
        raise ApiError(f"Usable bed ({limit:g} mm) is too small for one cell plus padding", field)

    def greedy():
        out, remaining, first = [], n, True
        while True:
            lead = pad if first else 0.0
            if remaining * pitch + lead + pad <= limit + 1e-9:
                out.append((remaining, lead, pad))
                return out
            c = int(math.floor((limit - lead) / pitch + 1e-9))
            c = min(c, remaining - 1)
            if c < 1:
                raise ApiError("Padding does not fit on the bed next to a cell", field)
            out.append((c, lead, 0.0))
            remaining -= c
            first = False

    segs = greedy()
    if strategy == "balanced" and len(segs) > 1:
        k = len(segs)
        while True:
            base, extra = divmod(n, k)
            cells = [base + (1 if i < extra else 0) for i in range(k)]
            out = [(c, pad if i == 0 else 0.0, pad if i == k - 1 else 0.0) for i, c in enumerate(cells)]
            if all(c >= 1 and c * pitch + a + b <= limit + 1e-9 for c, a, b in out):
                segs = out
                break
            k += 1
            if k > n:
                break
    return segs, unused


def make_plan(cfg: dict) -> dict:
    pitch = cfg["grid_pitch"]
    dx, dy = cfg["drawer_size"]
    bx, by = cfg["bed_size"]
    ml, mf, mr, mb = cfg["bed_margin"]
    ux, uy = bx - ml - mr, by - mf - mb
    if ux <= 0 or uy <= 0:
        raise ApiError("Margins leave no usable bed", "bed_margin")
    xs, unused_x = split_axis(dx, pitch, ux, cfg["fill_padding"], cfg["split_strategy"], "bed_size")
    ys, unused_y = split_axis(dy, pitch, uy, cfg["fill_padding"], cfg["split_strategy"], "bed_size")

    h = cfg["plate_height"]
    sep = cfg["separator_layers"] * cfg["layer_height"]
    warnings: list[str] = []

    # Distinct segment shapes (cells + padding signature), with placements for one set.
    shapes: dict[tuple, dict] = {}
    placements = []
    y0 = 0.0
    for (cy, pf, pb) in ys:
        x0 = 0.0
        sy = cy * pitch + pf + pb
        for (cx, pl, pr) in xs:
            sx = cx * pitch + pl + pr
            sig = (cx, cy, r3(pl), r3(pr), r3(pf), r3(pb))
            s = shapes.setdefault(sig, {"cells": [cx, cy], "size": [r3(sx), r3(sy)],
                                        "pads": (pl, pr, pf, pb), "per_set": 0})
            s["per_set"] += 1
            placements.append((sig, x0, y0))
            x0 += sx
        y0 += sy

    order = sorted(shapes, key=lambda k: (-shapes[k]["size"][0] * shapes[k]["size"][1], k))
    for i, sig in enumerate(order):
        shapes[sig]["id"] = chr(ord("A") + i) if i < 26 else f"S{i}"
        shapes[sig]["count"] = shapes[sig]["per_set"] * cfg["sets"]

    # One stack family per distinct size; split by height limit / plate cap.
    by_size: dict[tuple, list] = {}
    for sig in order:
        by_size.setdefault(tuple(shapes[sig]["size"]), []).append(sig)

    cap_h = max(1, int(math.floor((cfg["max_height"] + sep) / (h + sep) + 1e-9)))
    cap = min(cap_h, cfg["max_plates_per_stack"]) if cfg["max_plates_per_stack"] > 0 else cap_h
    if cfg["max_plates_per_stack"] > cap_h:
        warnings.append(f"Plate cap of {cfg['max_plates_per_stack']} exceeds the height limit; using {cap_h} plates per stack.")

    stacks = []
    for size, sigs in by_size.items():
        queue = [sig for sig in sigs for _ in range(shapes[sig]["count"])]
        first_index = len(stacks)
        for sig in sigs:
            shapes[sig]["stack"] = first_index
        chunks = [queue[i:i + cap] for i in range(0, len(queue), cap)]
        if len(chunks) > 1:
            warnings.append(f"{len(queue)} plates of {size[0]:g} × {size[1]:g} mm do not fit one stack; split into {len(chunks)} stacks.")
        for chunk in chunks:
            stacks.append(_plan_stack(cfg, len(stacks), size, chunk, shapes, warnings))

    if unused_x > 0.01 or unused_y > 0.01:
        warnings.append(f"Padding is off: {unused_x:g} mm of width and {unused_y:g} mm of depth stay uncovered.")
    for sig in order:
        s = shapes[sig]
        if min(s["cells"]) == 1 and len(order) > 1:
            warnings.append(f"Segment {s['id']} is only one cell wide ({s['size'][0]:g} × {s['size'][1]:g} mm); "
                            f"consider the Balanced split.")
    total_changes = sum(st["_changes"] for st in stacks)
    if total_changes:
        warnings.append(f"{total_changes} material changes in total; expect long print times with an AMS.")

    return {
        "segments": [{"id": shapes[s]["id"], "size": shapes[s]["size"], "cells": shapes[s]["cells"],
                      "count": shapes[s]["count"], "stack": shapes[s]["stack"]} for s in order],
        "stacks": [{k: v for k, v in st.items() if not k.startswith("_")} for st in stacks],
        "drawer": {"size": [dx, dy]},
        "warnings": warnings,
        # Optional additions to the contract (see README section in the report):
        "bed": {"size": [bx, by]},
        # Internal, stripped before sending:
        "_shapes": shapes, "_order": order, "_placements": placements, "_stacks": stacks,
    }


def _plan_stack(cfg, index, size, chunk, shapes, warnings):
    h = cfg["plate_height"]
    sep = cfg["separator_layers"] * cfg["layer_height"]
    n = len(chunk)
    height = n * h + (n - 1) * sep
    bx, by = cfg["bed_size"]
    ml, mf, mr, mb = cfg["bed_margin"]
    ux, uy = bx - ml - mr, by - mf - mb
    sx, sy = size
    tw, td = cfg["prime_tower_size"]
    gap = 8.0
    need_tower = cfg["prime_tower"] and n > 1
    ox, oy = ml + (ux - sx) / 2, mf + (uy - sy) / 2
    tower = None
    if need_tower:
        if sx + gap + tw <= ux + 1e-9 and td <= uy:
            ox = ml + (ux - (sx + gap + tw)) / 2
            tower = {"x": r3(ox + sx + gap), "y": r3(mf + (uy - td) / 2), "w": tw, "d": td}
        elif sy + gap + td <= uy + 1e-9 and tw <= ux:
            oy = mf + (uy - (sy + gap + td)) / 2
            tower = {"x": r3(ml + (ux - tw) / 2), "y": r3(oy + sy + gap), "w": tw, "d": td}
        else:
            tower = {"x": r3(bx - mr - tw), "y": r3(by - mb - td), "w": tw, "d": td}
            warnings.append(f"Stack {index + 1}: no room for a {tw:g} × {td:g} mm prime tower beside the "
                            f"{sx:g} × {sy:g} mm stack. It overlaps the plates.")
    if height > cfg["max_height"] + 1e-6:
        warnings.append(f"Stack {index + 1} is {height:.1f} mm tall, above the {cfg['max_height']:g} mm limit.")

    fill = 0.55 + 0.45 * cfg["infill"] / 100
    pla_mm3 = sum(shape_volume(cfg, shapes[sig]) for sig in chunk) * fill
    sep_mm3 = sum(shape_footprint(cfg, shapes[sig]) for sig in chunk[1:]) * sep
    changes = 2 * cfg["separator_layers"] * (n - 1) if n > 1 else 0
    sep_density = cfg["petg_density"] if cfg["separator_material"] == "petg" else 1.2
    tower_layers = height / cfg["layer_height"] if tower else 0
    tower_mm3 = tower_layers * cfg["layer_height"] * (tw + td) * 2 * 0.9 if tower else 0  # hollow tower walls
    return {
        "index": index, "size": [sx, sy], "plates": n, "height_mm": round(height, 2),
        "pla_g": round((pla_mm3 + tower_mm3 * 0.9) * cfg["pla_density"] / 1000 + changes * 0.25, 1),
        "petg_g": round((sep_mm3 + tower_mm3 * 0.1) * sep_density / 1000 + changes * 0.25, 1),
        "prime_tower": tower,
        "height_limit_mm": cfg["max_height"],      # optional addition
        "origin": [r3(ox), r3(oy)],                 # optional addition: stack min corner on the bed
        "_chunk": chunk, "_changes": changes,
    }


# --------------------------------------------------------------------------
# Geometry: stepped rectilinear lattice ("heightfield with holes")
# --------------------------------------------------------------------------

T_TOP, T_STEP = 1.1, 2.9   # half widths of the rib top and of the lower shoulder (mm)


def axis_bands(cells, pitch, pad_lo, pad_hi):
    """Breakpoints along one axis and the class of every interval:
    'S' solid padding, 'T' rib top, 'M' shoulder, 'P' pocket."""
    a, b = pad_lo, pad_lo + cells * pitch
    total = b + pad_hi
    t1, t2 = min(T_TOP, pitch * 0.1), min(T_STEP, pitch * 0.2)
    pts = {0.0, total, a, b}
    lines = [a + i * pitch for i in range(cells + 1)]
    for g in lines:
        for d in (-t2, -t1, t1, t2):
            pts.add(min(b, max(a, g + d)))
    pts = sorted({round(p, 6) for p in pts})
    cls = []
    for lo, hi in zip(pts, pts[1:]):
        m = (lo + hi) / 2
        if m < a or m > b:
            cls.append("S")
        else:
            d = min(abs(m - g) for g in lines)
            cls.append("T" if d <= t1 else "M" if d <= t2 else "P")
    return pts, cls


def shape_heights(cfg, shape):
    cx, cy = shape["cells"]
    pl, pr, pf, pb = shape["pads"]
    h, base = cfg["plate_height"], cfg["base_thickness"]
    step = max(base, round(h * 0.55, 4))
    xs, cxs = axis_bands(cx, cfg["grid_pitch"], pl, pr)
    ys, cys = axis_bands(cy, cfg["grid_pitch"], pf, pb)
    val = {"S": h, "T": h, "M": step, "P": base}
    H = [[max(val[a], val[b]) if "S" not in (a, b) else h for a in cxs] for b in cys]
    return xs, ys, H


def shape_volume(cfg, shape):
    xs, ys, H = shape_heights(cfg, shape)
    return sum((xs[i + 1] - xs[i]) * (ys[j + 1] - ys[j]) * H[j][i]
               for j in range(len(ys) - 1) for i in range(len(xs) - 1))


def shape_footprint(cfg, shape):
    xs, ys, H = shape_heights(cfg, shape)
    return sum((xs[i + 1] - xs[i]) * (ys[j + 1] - ys[j])
               for j in range(len(ys) - 1) for i in range(len(xs) - 1) if H[j][i] > 0)


def lattice_mesh(xs, ys, H):
    """Closed quad mesh of a heightfield where 0 means 'hole'. Side walls are
    split at every distinct height so all edges match (no T-junctions).
    -> (vertices [(x,y,z)], triangles [(a,b,c)]) with welded vertices."""
    levels = sorted({0.0} | {v for row in H for v in row})
    index: dict[tuple, int] = {}
    verts: list[tuple] = []
    tris: list[tuple] = []

    def vid(x, y, z):
        key = (round(x, 5), round(y, 5), round(z, 5))
        i = index.get(key)
        if i is None:
            i = index[key] = len(verts)
            verts.append(key)
        return i

    def quad(p0, p1, p2, p3):
        a, b, c, d = vid(*p0), vid(*p1), vid(*p2), vid(*p3)
        tris.append((a, b, c))
        tris.append((a, c, d))

    ny, nx = len(H), len(H[0])

    def hgt(i, j):
        return H[j][i] if 0 <= i < nx and 0 <= j < ny else 0.0

    for j in range(ny):
        for i in range(nx):
            h = H[j][i]
            x0, x1, y0, y1 = xs[i], xs[i + 1], ys[j], ys[j + 1]
            if h > 0:
                quad((x0, y0, h), (x1, y0, h), (x1, y1, h), (x0, y1, h))      # top, +z
                quad((x0, y0, 0), (x0, y1, 0), (x1, y1, 0), (x1, y0, 0))      # bottom, -z
            # Walls towards +x and +y neighbours (and the outer -x / -y borders).
            for (ni, nj, pa, pb, flip) in (
                (i + 1, j, (x1, y0), (x1, y1), False),
                (i, j + 1, (x1, y1), (x0, y1), False),
                (i - 1, j, (x0, y1), (x0, y0), False) if i == 0 else (None,) * 5,
                (i, j - 1, (x0, y0), (x1, y0), False) if j == 0 else (None,) * 5,
            ):
                if ni is None:
                    continue
                n = hgt(ni, nj)
                if n == h:
                    continue
                lo, hi = min(h, n), max(h, n)
                (ax, ay), (bx_, by_) = (pa, pb) if h > n else (pb, pa)   # face the lower side
                for z0, z1 in zip(levels, levels[1:]):
                    if z0 >= lo - 1e-9 and z1 <= hi + 1e-9:
                        quad((ax, ay, z0), (bx_, by_, z0), (bx_, by_, z1), (ax, ay, z1))
    return verts, tris


def plate_mesh(cfg, shape):
    xs, ys, H = shape_heights(cfg, shape)
    return lattice_mesh(xs, ys, H)


def separator_mesh(cfg, shape):
    xs, ys, H = shape_heights(cfg, shape)
    t = cfg["separator_layers"] * cfg["layer_height"]
    return lattice_mesh(xs, ys, [[t if v > 0 else 0.0 for v in row] for row in H])


# --------------------------------------------------------------------------
# GLB writer
# --------------------------------------------------------------------------

class Glb:
    def __init__(self):
        self.bin = bytearray()
        self.views, self.accessors, self.meshes, self.nodes = [], [], [], []
        self.materials = [
            {"name": "PLA", "pbrMetallicRoughness": {"baseColorFactor": [0.72, 0.75, 0.78, 1], "metallicFactor": 0, "roughnessFactor": 0.8}},
            {"name": "PETG", "pbrMetallicRoughness": {"baseColorFactor": [0.95, 0.45, 0.1, 1], "metallicFactor": 0, "roughnessFactor": 0.6}},
        ]

    def _view(self, data: bytes, target: int) -> int:
        while len(self.bin) % 4:
            self.bin.append(0)
        self.views.append({"buffer": 0, "byteOffset": len(self.bin), "byteLength": len(data), "target": target})
        self.bin += data
        return len(self.views) - 1

    def add_mesh(self, verts, tris, material: int, name: str) -> int:
        flat = [c for v in verts for c in v]
        pv = self._view(struct.pack(f"<{len(flat)}f", *flat), 34962)
        idx = [i for t in tris for i in t]
        iv = self._view(struct.pack(f"<{len(idx)}I", *idx), 34963)
        mn = [min(v[k] for v in verts) for k in range(3)]
        mx = [max(v[k] for v in verts) for k in range(3)]
        self.accessors.append({"bufferView": pv, "componentType": 5126, "count": len(verts), "type": "VEC3", "min": mn, "max": mx})
        self.accessors.append({"bufferView": iv, "componentType": 5125, "count": len(idx), "type": "SCALAR"})
        a = len(self.accessors)
        self.meshes.append({"name": name, "primitives": [{"attributes": {"POSITION": a - 2}, "indices": a - 1, "material": material}]})
        return len(self.meshes) - 1

    def add_node(self, name, mesh, translation, extras=None):
        node = {"name": name, "mesh": mesh, "translation": [r3(c) for c in translation]}
        if extras:
            node["extras"] = extras
        self.nodes.append(node)

    def to_bytes(self) -> bytes:
        while len(self.bin) % 4:
            self.bin.append(0)
        doc = {
            "asset": {"version": "2.0", "generator": "gridflock mock_server"},
            "scene": 0, "scenes": [{"nodes": list(range(len(self.nodes)))}],
            "nodes": self.nodes, "meshes": self.meshes, "materials": self.materials,
            "accessors": self.accessors, "bufferViews": self.views,
            "buffers": [{"byteLength": len(self.bin)}],
        }
        js = json.dumps(doc, separators=(",", ":")).encode()
        js += b" " * (-len(js) % 4)
        total = 12 + 8 + len(js) + 8 + len(self.bin)
        return (struct.pack("<4sII", b"glTF", 2, total) + struct.pack("<I4s", len(js), b"JSON") + js
                + struct.pack("<I4s", len(self.bin), b"BIN\0") + bytes(self.bin))


def stack_levels(cfg, plan, stack):
    """-> list of ('plate'|'separator', level, sig, z0, z1)"""
    h = cfg["plate_height"]
    sep = cfg["separator_layers"] * cfg["layer_height"]
    out = []
    for level, sig in enumerate(stack["_chunk"]):
        z0 = level * (h + sep)
        out.append(("plate", level, sig, z0, z0 + h))
        if level < len(stack["_chunk"]) - 1:
            out.append(("separator", level, stack["_chunk"][level + 1], z0 + h, z0 + h + sep))
    return out


def mesh_layout(cfg, plan) -> bytes:
    glb = Glb()
    cache = {}
    for sig, x, y in plan["_placements"]:
        shape = plan["_shapes"][sig]
        if sig not in cache:
            cache[sig] = glb.add_mesh(*plate_mesh(cfg, shape), 0, f"segment {shape['id']}")
        glb.add_node(f"plate:0:{shape['id']}", cache[sig], (x, y, 0), {"level": 0, "segment": shape["id"]})
    return glb.to_bytes()


def mesh_stack(cfg, plan, index) -> bytes:
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(plan["_stacks"]):
        raise ApiError(f"No stack {index}; the plan has {len(plan['_stacks'])}", "stack")
    stack = plan["_stacks"][index]
    ox, oy = stack["origin"]
    glb = Glb()
    plates, seps = {}, {}
    for kind, level, sig, z0, z1 in stack_levels(cfg, plan, stack):
        shape = plan["_shapes"][sig]
        extras = {"level": level, "z0": r3(z0), "z1": r3(z1)}
        if kind == "plate":
            if sig not in plates:
                plates[sig] = glb.add_mesh(*plate_mesh(cfg, shape), 0, f"segment {shape['id']}")
            glb.add_node(f"plate:{level}:{shape['id']}", plates[sig], (ox, oy, z0), extras)
        else:
            if sig not in seps:
                seps[sig] = glb.add_mesh(*separator_mesh(cfg, shape), 1, f"separator {shape['id']}")
            glb.add_node(f"separator:{level}", seps[sig], (ox, oy, z0), extras)
    return glb.to_bytes()


# --------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------

def export_3mf(cfg, plan) -> bytes:
    objects, build, settings = [], [], []
    oid = 0
    mesh_ids: dict[tuple, int] = {}

    def mesh_object(key, verts, tris):
        nonlocal oid
        if key in mesh_ids:
            return mesh_ids[key]
        oid += 1
        v = "".join(f'<vertex x="{x:g}" y="{y:g}" z="{z:g}"/>' for x, y, z in verts)
        t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
        objects.append(f'<object id="{oid}" type="model"><mesh><vertices>{v}</vertices><triangles>{t}</triangles></mesh></object>')
        mesh_ids[key] = oid
        return oid

    for stack in plan["_stacks"]:
        comps, parts = [], []
        for kind, level, sig, z0, _ in stack_levels(cfg, plan, stack):
            shape = plan["_shapes"][sig]
            if kind == "plate":
                mid = mesh_object(("p", sig), *plate_mesh(cfg, shape))
                parts.append((mid, f"plate {level + 1} ({shape['id']})", 1))
            else:
                mid = mesh_object(("s", sig), *separator_mesh(cfg, shape))
                parts.append((mid, f"separator {level + 1}", 2))
            comps.append(f'<component objectid="{mid}" transform="1 0 0 0 1 0 0 0 1 0 0 {z0:g}"/>')
        oid += 1
        sx, sy = stack["size"]
        name = f"Stack {stack['index'] + 1} - {sx:g}x{sy:g} - {stack['plates']} plates"
        objects.append(f'<object id="{oid}" type="model" name="{name}"><components>{"".join(comps)}</components></object>')
        ox, oy = stack["origin"]
        build.append(f'<item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 {ox:g} {oy:g} 0" printable="1"/>')
        part_xml = "".join(
            f'<part id="{mid}" subtype="normal_part"><metadata key="name" value="{pname}"/>'
            f'<metadata key="extruder" value="{ext}"/></part>' for mid, pname, ext in parts)
        settings.append(f'<object id="{oid}"><metadata key="name" value="{name}"/>'
                        f'<metadata key="extruder" value="1"/>{part_xml}</object>')

    model = ('<?xml version="1.0" encoding="UTF-8"?>\n'
             '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
             '<metadata name="Application">GridFlock mock server</metadata>'
             f'<resources>{"".join(objects)}</resources><build>{"".join(build)}</build></model>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
                   '<Default Extension="config" ContentType="text/xml"/></Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
        z.writestr("3D/3dmodel.model", model)
        z.writestr("Metadata/model_settings.config",
                   f'<?xml version="1.0" encoding="UTF-8"?><config>{"".join(settings)}</config>')
    return buf.getvalue()


def stl_bytes(parts) -> bytes:
    """parts: list of (verts, tris, (dx,dy,dz))"""
    out = bytearray(b"gridflock mock".ljust(80, b"\0"))
    out += struct.pack("<I", sum(len(t) for _, t, _ in parts))
    for verts, tris, (dx, dy, dz) in parts:
        for a, b, c in tris:
            p, q, r = verts[a], verts[b], verts[c]
            ux, uy, uz = q[0] - p[0], q[1] - p[1], q[2] - p[2]
            vx, vy, vz = r[0] - p[0], r[1] - p[1], r[2] - p[2]
            nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
            ln = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
            out += struct.pack("<12fH", nx / ln, ny / ln, nz / ln,
                               p[0] + dx, p[1] + dy, p[2] + dz, q[0] + dx, q[1] + dy, q[2] + dz,
                               r[0] + dx, r[1] + dy, r[2] + dz, 0)
    return bytes(out)


def export_stl_zip(cfg, plan) -> bytes:
    buf = io.BytesIO()
    cache = {}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for stack in plan["_stacks"]:
            pla, petg = [], []
            for kind, _, sig, z0, _ in stack_levels(cfg, plan, stack):
                key = (kind, sig)
                if key not in cache:
                    fn = plate_mesh if kind == "plate" else separator_mesh
                    cache[key] = fn(cfg, plan["_shapes"][sig])
                (pla if kind == "plate" else petg).append((*cache[key], (0, 0, z0)))
            sx, sy = stack["size"]
            base = f"stack{stack['index'] + 1}_{sx:g}x{sy:g}_{stack['plates']}plates"
            z.writestr(f"{base}_PLA.stl", stl_bytes(pla))
            if petg:
                z.writestr(f"{base}_PETG.stl", stl_bytes(petg))
    return buf.getvalue()


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def public_plan(plan):
    return {k: v for k, v in plan.items() if not k.startswith("_")}


class Handler(SimpleHTTPRequestHandler):
    server_version = "GridFlockMock/0.1"

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, fmt, *args):
        print("%s %s" % (self.log_date_time_string(), fmt % args), flush=True)

    def _send(self, status, body: bytes, ctype: str, filename: str | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        if self.path.split("?")[0] == "/api/schema":
            return self._json(200, SCHEMA)
        if self.path.startswith("/api/"):
            return self._json(404, {"error": "Not found"})
        return super().do_GET()

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, json.JSONDecodeError):
                raise ApiError("Request body is not valid JSON", status=400)
            if path not in ("/api/plan", "/api/mesh", "/api/export"):
                raise ApiError("Not found", status=404)
            cfg = resolve_config(body.get("config", {}))
            plan = make_plan(cfg)
            if path == "/api/plan":
                return self._json(200, public_plan(plan))
            if path == "/api/mesh":
                time.sleep(LATENCY)
                view = body.get("view")
                if view == "layout":
                    data = mesh_layout(cfg, plan)
                elif view == "stack":
                    data = mesh_stack(cfg, plan, body.get("stack", 0))
                else:
                    raise ApiError('view must be "layout" or "stack"', "view")
                return self._send(200, data, "model/gltf-binary")
            fmt = body.get("format")
            dx, dy = cfg["drawer_size"]
            stem = f"gridflock_{dx:g}x{dy:g}_{cfg['sets']}sets"
            if fmt == "3mf":
                return self._send(200, export_3mf(cfg, plan), "model/3mf", f"{stem}_stacks.3mf")
            if fmt == "stl-zip":
                return self._send(200, export_stl_zip(cfg, plan), "application/zip", f"{stem}_stl.zip")
            raise ApiError('format must be "3mf" or "stl-zip"', "format")
        except ApiError as e:
            err = {"error": e.message}
            if e.field:
                err["field"] = e.field
            return self._json(e.status, err)
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001 - mock: surface anything as a 500 with a message
            return self._json(500, {"error": f"{type(e).__name__}: {e}"})


def main():
    global LATENCY
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--latency", type=float, default=LATENCY, help="artificial delay for /api/mesh, seconds")
    args = ap.parse_args()
    LATENCY = args.latency
    httpd = ThreadingHTTPServer((args.host, args.port), partial(Handler, directory=str(WEB_DIR)))
    print(f"GridFlock mock server: http://{args.host}:{args.port}/  (serving {WEB_DIR})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
