"""GridStack bins: API for the "Bins" section (gridflock.bins behind web/js/bins.js).

    GET  /api/bins/schema                         fields (ranges, defaults); printer list is in /api/schema
    POST /api/bins/plan    {bin}                  what gets printed: size, pieces, clips, build plates
    POST /api/bins/mesh    {bin, view:"layout"}   GLB, one assembled bin (pieces + clips), grid coords
    POST /api/bins/mesh    {bin, view:"plate", plate:i}   GLB, build plate i in bed coords
    POST /api/bins/export  {bin, format:"3mf"|"stl-zip"}

`bin`: w, d (cells), u (7 mm units), drawer_height (mm, 0 = off: when set, u is the tallest bin that
fits), cols, rows (compartments), label, scoop, lip (booleans), count, printer. Errors: 422 {error, field?}.
"""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
import threading
import zipfile
from collections import OrderedDict
from pathlib import Path

import numpy as np
from fastapi import Request
from fastapi.responses import JSONResponse, Response

from . import bins as B
from .printers import get_printer

# grams per cm3 of bin mesh volume, from Bambu Studio slices (P2S, label + scoop, BIN_SETTINGS):
# solid feet (the default, 10 % infill) 1x1x3 9.74 g / 15.85 cm3, 2x2x4 31.74 g / 51.55 cm3;
# ribbed feet 1x1x3 8.4 g / 10.0 cm3, 2x2x4 26.0 g / 28.1 cm3 (shells, printed solid)
GRAMS_PER_CM3_BY_BASE = {"solid": 0.615, "ribbed": 0.9}

FIELDS = [
    {"name": "w", "label": "Width", "type": "int", "unit": "cells", "min": 1, "max": B.MAX_CELLS, "default": 2,
     "help": "Left to right, in 42 mm grid cells."},
    {"name": "d", "label": "Depth", "type": "int", "unit": "cells", "min": 1, "max": B.MAX_CELLS, "default": 1,
     "help": "Front to back, in 42 mm grid cells."},
    {"name": "u", "label": "Height", "type": "int", "unit": "units", "min": B.MIN_U, "max": B.MAX_U, "default": 3,
     "help": "In 7 mm Gridfinity units, the foot included."},
    {"name": "drawer_height", "label": "Drawer height", "type": "number", "unit": "mm", "min": 0, "max": 400,
     "default": 0, "step": 0.5,
     "help": "Clear height from the drawer floor to the underside of whatever is above it (the drawer or "
             "worktop), not the side wall. The bin is made as tall as fits, leaving 1.5 mm."},
    {"name": "cols", "label": "Compartments across", "type": "int", "min": 1, "max": 24, "default": 1,
     "help": "Compartments left to right, split by thin dividers."},
    {"name": "rows", "label": "Compartments front to back", "type": "int", "min": 1, "max": 24, "default": 1,
     "help": "Compartments front to back."},
    {"name": "label", "label": "Label shelf", "type": "bool", "default": True,
     "help": "A flat shelf along the back for 12 mm label-maker tape, read from above."},
    {"name": "scoop", "label": "Scoop", "type": "bool", "default": False,
     "help": "A curved front floor so small parts slide out with a finger."},
    {"name": "lip", "label": "Stacking lip", "type": "bool", "default": False,
     "help": "Lets another bin stack on top. Adds 4.4 mm and filament; drawers rarely need it."},
    {"name": "count", "label": "How many", "type": "int", "min": 1, "max": 24, "default": 1,
     "help": "Identical bins in one file."},
]
FIELD = {f["name"]: f for f in FIELDS}
MAX_CELLS_TOTAL = 12 * 12 * 6      # w * d * count budget for the public server


def _schema():
    return {"fields": FIELDS, "defaults": {"printer": _printer_default()}}


def _printer_default():
    from .server import FIELD as GRID_FIELD
    return GRID_FIELD["printer"]["default"]


def normalize(raw) -> dict:
    from .server import ApiError, FIELD as GRID_FIELD, _num
    if not isinstance(raw, dict):
        raise ApiError("bin must be an object", status=400)
    cfg = {}
    for f in FIELDS:
        v = raw.get(f["name"], f["default"])
        if f["type"] == "bool":
            if not isinstance(v, bool):
                raise ApiError("Choose on or off", f["name"])
        else:
            v = _num(v, f)
        cfg[f["name"]] = v
    pf = GRID_FIELD["printer"]
    p = raw.get("printer", pf["default"])
    if not isinstance(p, str) or p not in [o["value"] for o in pf["options"]]:
        raise ApiError("Choose one of the listed options", "printer")
    cfg["printer"] = p
    if cfg["drawer_height"]:
        u = B.max_units(cfg["drawer_height"], cfg["lip"])
        if u < B.MIN_U:
            need = B.MIN_U * B.UNIT_H + B.DRAWER_CLEARANCE + (B.LIP_H if cfg["lip"] else 0)
            raise ApiError(f"Too low for a bin: needs at least {need:g} mm", "drawer_height")
        cfg["u"] = min(u, B.MAX_U)
    if cfg["w"] * cfg["d"] * cfg["count"] > MAX_CELLS_TOTAL:
        raise ApiError(f"That is too much for one file. Make up to {MAX_CELLS_TOTAL // (cfg['w'] * cfg['d'])} at a time.", "count")
    return cfg


def spec_of(cfg) -> B.BinSpec:
    return B.BinSpec(w=cfg["w"], d=cfg["d"], u=cfg["u"], label=cfg["label"], scoop=cfg["scoop"], lip=cfg["lip"],
                     cols=cfg["cols"], rows=cfg["rows"])


def stem(cfg) -> str:
    return f"gridstack_{cfg['printer']}_{B.spec_name(spec_of(cfg))}" + (f"_x{cfg['count']}" if cfg["count"] > 1 else "")


class Entry:
    def __init__(self, cfg):
        from .server import ApiError
        self.cfg = cfg
        self.lock = threading.Lock()
        try:
            self.spec = spec_of(cfg)
        except ValueError as e:
            msg = str(e)
            raise ApiError(msg[:1].upper() + msg[1:], "cols" if "compartments" in msg else None)
        self.printer = get_printer(cfg["printer"])
        try:
            self.bp = B.plan_bins(self.spec, cfg["count"], self.printer)
        except ValueError as e:
            raise ApiError(str(e)[:1].upper() + str(e)[1:])
        self.glb, self.exports, self.contract = {}, {}, None


_CACHE: OrderedDict = OrderedDict()
_CACHE_LOCK = threading.Lock()


def get_entry(raw) -> Entry:
    cfg = normalize(raw)
    key = hashlib.sha1(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
    with _CACHE_LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    e = Entry(cfg)
    with _CACHE_LOCK:
        _CACHE[key] = e
        while len(_CACHE) > 24:
            _CACHE.popitem(last=False)
    return e


def contract(e: Entry) -> dict:
    if e.contract is not None:
        return e.contract
    s, bp, pr = e.spec, e.bp, e.printer
    one_bin = sum(p.manifold.volume() for p in bp.pieces) + len(bp.clips) * B.clip_manifold().volume()
    plates = []
    for i in range(bp.n_plates):
        on = [p for p in bp.placements if p[3] == i]
        plates.append({"index": i, "pieces": sum(1 for p in on if p[1] == "piece"),
                       "clips": sum(1 for p in on if p[1] == "clip"),
                       "height_mm": round(max(B.placed_manifold(bp, p).bounding_box()[5] for p in on), 2)})
    W, D = s.size
    e.contract = {
        "config": e.cfg,
        "bin": {"cells": [s.w, s.d], "u": s.u, "size": [round(W, 2), round(D, 2), round(s.total_height, 2)],
                "interior_height_mm": round(s.interior_height, 2), "label": s.label, "scoop": s.scoop, "lip": s.lip,
                "scoop_radius_mm": round(s.scoop_radius, 1),
                "label_tape_mm": B.LABEL_TAPE if s.label else None, "compartments": [s.cols, s.rows]},
        "drawer": ({"height_mm": e.cfg["drawer_height"], "max_units": s.u} if e.cfg["drawer_height"] else None),
        "split": len(bp.pieces) > 1,
        "pieces": [{"id": p.name, "cells": list(p.cells), "origin_cell": list(p.origin_cell),
                    "size": [round(v, 2) for v in p.size]} for p in bp.pieces],
        "clips_per_bin": len(bp.clips),
        "count": e.cfg["count"],
        "build_plates": plates,
        "totals": {"bins": e.cfg["count"], "pieces": len(bp.pieces) * e.cfg["count"],
                   "clips": len(bp.clips) * e.cfg["count"], "build_plates": bp.n_plates,
                   "grams": round(one_bin / 1000 * GRAMS_PER_CM3_BY_BASE[s.base] * e.cfg["count"])},
        "printer": pr.to_json(),
        "bed": {"size": list(pr.bed_size), "keepouts": [list(r) for r in pr.keepouts()], "height": pr.max_height},
        "filename": f"{stem(e.cfg)}.3mf",
    }
    return e.contract


def layout_glb(e: Entry) -> bytes:
    """One assembled bin, its grid area from (0, 0) to (w*42, d*42). Nodes: plate:0:<piece id>,
    plate:0:clip (the viewer's plate kind; colours come from the contract's piece ids)."""
    from .server import _glb, _tm
    s, bp = e.spec, e.bp
    off = np.eye(4)
    off[:3, 3] = (s.w * B.PITCH / 2, s.d * B.PITCH / 2, 0)
    nodes = [(f"plate:0:{p.name}", _tm(p.manifold, off), {"level": 0, "segment": p.name, "z0": 0.0})
             for p in bp.pieces]
    if bp.clips:
        clips = B._union([B.clip_in_place(s, q) for q in bp.clips])
        nodes.append(("plate:0:clip", _tm(clips, off), {"level": 0, "segment": "clip", "z0": 0.0}))
    return _glb(nodes)


def plate_glb(e: Entry, index) -> bytes:
    from .server import ApiError, _glb, _tm
    bp = e.bp
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < bp.n_plates:
        raise ApiError(f"No plate {index}; the plan has {bp.n_plates}", "plate")
    nodes = []
    for n, p in enumerate(q for q in bp.placements if q[3] == index):
        m = B.placed_manifold(bp, p)
        nodes.append((f"plate:0:{B.placement_name(bp, p)}@{n}", _tm(m),
                      {"level": 0, "z0": 0.0, "z1": round(m.bounding_box()[5], 3), "stack": n}))
    return _glb(nodes)


def get_glb(e: Entry, view, index) -> bytes:
    from .server import ApiError
    if view not in ("layout", "plate"):
        raise ApiError('view must be "layout" or "plate"', "view")
    key = (view,) if view == "layout" else (view, index)
    with e.lock:
        if key not in e.glb:
            e.glb[key] = layout_glb(e) if view == "layout" else plate_glb(e, index)
    return e.glb[key]


def export_bytes(e: Entry, fmt: str) -> tuple:
    from .server import ApiError
    from .export3mf import _write_binary_stl
    from .stacking import mesh_arrays
    name = stem(e.cfg)
    with e.lock:
        if fmt == "3mf":
            if fmt not in e.exports:
                with tempfile.TemporaryDirectory() as td:
                    path = Path(td) / f"{name}.3mf"
                    B.export_bins_3mf(e.bp, path)
                    e.exports[fmt] = path.read_bytes()
            return e.exports[fmt], "model/3mf", f"{name}.3mf"
        if fmt == "stl-zip":
            if fmt not in e.exports:
                buf = io.BytesIO()
                with tempfile.TemporaryDirectory() as td, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    # one STL per distinct part (copies are identical)
                    parts = [(p.name, p.manifold) for p in e.bp.pieces]
                    if e.bp.clips:
                        parts.append((f"{B.spec_name(e.spec)}_clip", B.clip_manifold()))
                    for pn, m in parts:
                        b = m.bounding_box()
                        v, f = mesh_arrays(m.translate((-b[0], -b[1], -b[2])))
                        path = Path(td) / f"{pn}.stl"
                        _write_binary_stl(path, v, f, pn)
                        z.write(path, path.name)
                e.exports[fmt] = buf.getvalue()
            return e.exports[fmt], "application/zip", f"{name}_stl.zip"
    raise ApiError('format must be "3mf" or "stl-zip"', "format")


def register(app, handle):
    @app.get("/api/bins/schema")
    def bins_schema():
        return _schema()

    @app.post("/api/bins/plan")
    async def bins_plan(request: Request):
        return await handle(request, lambda b: JSONResponse(contract(get_entry(b.get("bin", {})))))

    @app.post("/api/bins/mesh")
    async def bins_mesh(request: Request):
        def fn(b):
            e = get_entry(b.get("bin", {}))
            return Response(get_glb(e, b.get("view"), b.get("plate", 0)), media_type="model/gltf-binary")
        return await handle(request, fn)

    @app.post("/api/bins/export")
    async def bins_export(request: Request):
        def fn(b):
            data, ctype, name = export_bytes(get_entry(b.get("bin", {})), b.get("format"))
            return Response(data, media_type=ctype, headers={"Content-Disposition": f'attachment; filename="{name}"'})
        return await handle(request, fn)
