"""GridStack web backend: the GridFlock engine behind the web/ front-end.

    uv run gridflock-web [--host 127.0.0.1] [--port 8765] [--no-warm]

API (the front-end client is web/js/api.js):

    GET  /api/schema                              the user-facing fields (ranges, defaults), printer, materials
    POST /api/plan    {config}                    print plan in plain terms (build plates, stacks, problems)
    POST /api/mesh    {config, view:"layout"}     GLB, one set of segments in drawer coords
    POST /api/mesh    {config, view:"plate", plate:i}   GLB, every stack of build plate i in bed coords
    POST /api/mesh    {config, view:"stack", stack:i}   GLB, one stack (isolated) at its bed position
    POST /api/export  {config, format:"3mf"|"stl-zip"}  same code path as gridflock-stack (job.py)

`config` has five keys: width, depth (drawer inner size, mm), sets (drawers), style
("standard" | "lightweight") and printer (an id from gridflock.printers.available_printers(),
default "p2s"). Missing keys take their defaults, any other key is ignored. Every
engine parameter is filled in here exactly as a jobs/dod.json-style job would (to_engine), so an
export equals `gridflock-stack` for the same five values. Errors: 422 {error, field?}.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import tempfile
import threading
import time
import zipfile
from collections import OrderedDict
from pathlib import Path

import numpy as np
import trimesh
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import geometry, job, stacking
from .export3mf import write_part_stls
from .params import Params
from .printers import DEFAULT_PRINTER_ID, available_printers, get_printer
from .stack_checks import check_plan
from .stacking import StackParams, StackPlan, apply_m, mesh_arrays, plan_stacks

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "web"

MATERIALS = {"plates": "PLA", "separators": "PETG"}
STYLES = {"standard": {}, "lightweight": {"lightweight_style": 1}}
# Public-server budget: baseplate area per request (drawer area x drawers). 4 m2 exports in ~10 s.
MAX_TOTAL_AREA = 4_000_000  # mm2


class ApiError(Exception):
    def __init__(self, message: str, field: str | None = None, status: int = 422):
        super().__init__(message)
        self.message, self.field, self.status = message, field, status


# ============================================================================ schema
FIELDS = [
    {"name": "width", "label": "Drawer width", "type": "number", "unit": "mm", "min": 42, "max": 1000,
     "step": 0.5, "default": 280,
     "help": "Inside width of the drawer, left to right. Measure at the bottom, where the grid will sit."},
    {"name": "depth", "label": "Drawer depth", "type": "number", "unit": "mm", "min": 42, "max": 1000,
     "step": 0.5, "default": 504,
     "help": "Inside depth of the drawer, front to back."},
    {"name": "sets", "label": "Number of drawers", "type": "int", "min": 1, "max": 12, "step": 1, "default": 1,
     "help": "How many identical drawers to fill. Everything is printed once per drawer."},
    {"name": "style", "label": "Plate style", "type": "enum", "default": "standard",
     "options": [{"value": "standard", "label": "Standard",
                  "help": "The classic solid Gridfinity baseplate."},
                 {"value": "lightweight", "label": "Lightweight",
                  "help": "An open lattice with a lower profile. Uses less filament and prints faster."}],
     "help": "Both styles hold Gridfinity bins the same way."},
]
def _printer_field() -> dict:
    """The printer dropdown: only printers verified by slicing (printers.VERIFIED) that the
    installed Bambu profiles provide, P2S first."""
    opts = [{"value": p.id, "label": p.name, "short": p.short_name, "hint": p.hint(), "bed": [*p.bed_size, p.max_height]}
            for p in available_printers()]
    if not opts:
        raise RuntimeError("no verified printer in the Bambu profile library (set GRIDFLOCK_BAMBU_PROFILES)")
    default = DEFAULT_PRINTER_ID if any(o["value"] == DEFAULT_PRINTER_ID for o in opts) else opts[0]["value"]
    return {"name": "printer", "label": "Printer", "type": "enum", "default": default, "options": opts,
            "help": "Pieces are sized to this printer's bed, and the 3MF uses its Bambu Studio presets."}


FIELDS.append(_printer_field())
FIELD = {f["name"]: f for f in FIELDS}
SCHEMA = {"fields": FIELDS, "materials": MATERIALS}


# ============================================================================ config -> engine
def _num(v, f):
    name, integer = f["name"], f["type"] == "int"
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ApiError("Enter a number", name)
    if integer and float(v) != int(v):
        raise ApiError("Enter a whole number", name)
    unit = f" {f['unit']}" if f.get("unit") else ""
    if v < f["min"]:
        raise ApiError(f"Must be at least {f['min']:g}{unit}", name)
    if v > f["max"]:
        raise ApiError(f"Must be at most {f['max']:g}{unit}", name)
    # 280 and 280.0 must hash alike (cache key) and reach the engine like a job JSON's 280
    return int(v) if float(v) == int(v) else float(v)


def normalize(raw) -> dict:
    """The four user-facing values, type- and range-checked. Missing = default; other keys are ignored."""
    if not isinstance(raw, dict):
        raise ApiError("config must be an object", status=400)
    cfg = {}
    for f in FIELDS:
        v = raw.get(f["name"], f["default"])
        if f["type"] == "enum":
            if not isinstance(v, str) or v not in [o["value"] for o in f["options"]]:
                raise ApiError("Choose one of the listed options", f["name"])
        else:
            v = _num(v, f)
        cfg[f["name"]] = v
    area = cfg["width"] * cfg["depth"]
    if area * cfg["sets"] > MAX_TOTAL_AREA:
        n = int(MAX_TOTAL_AREA // area)
        raise ApiError(f"That is too much for one file. For a drawer this size, make up to {n} at a time.", "sets")
    return cfg


def job_config(cfg: dict, name: str | None = None) -> dict:
    """The gridflock-stack job (jobs/dod.json shape) this configuration stands for."""
    pr = get_printer(cfg["printer"])
    params = {"plate_size": [cfg["width"], cfg["depth"]], "bed_size": list(pr.bed_size),
              "connector_intersection_puzzle": False, "numbering": False, "segment_strategy": "max",
              **STYLES[cfg["style"]]}
    return {"name": name or export_stem(cfg), "out_dir": "out", "printer": pr.id, "params": params,
            "sets": cfg["sets"], "stack": {}}


def to_engine(cfg: dict) -> tuple[Params, StackParams]:
    """Same construction as job.run_job, so plans and exports match the CLI."""
    jc = job_config(cfg)
    return (Params.from_dict(job.job_param_defaults(jc["params"])),
            StackParams.from_dict({**jc["stack"], "printer": jc["printer"], "sets": jc["sets"]}))


def friendly_error(msg: str) -> ApiError:
    """Engine errors in plain words. They are about the drawer size as a whole, so no single field."""
    low = msg.lower()
    if "bed" in low or "segmentation" in low or "does not fit" in low:
        return ApiError("This drawer size can't be split into pieces that fit the printer. "
                        "Try changing the width or depth by a millimetre or two, or pick a bigger printer.")
    if "max_height" in low:
        return ApiError("That many drawers don't fit the printer's height. Try fewer drawers.", "sets")
    return ApiError(f"This size can't be generated ({msg}). Try a slightly different width or depth.")


# ============================================================================ plan cache
class Entry:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.plan: StackPlan | None = None
        self.error: ApiError | None = None
        self.checks = None
        self.contract = None
        self.ids = None
        self.glb: dict = {}
        self.exports: dict = {}
        self.timings: dict = {}


_CACHE: "OrderedDict[str, Entry]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
CACHE_SIZE = 8


_PLAN_LOCK = threading.Lock()


def _plan_like_cli(cfg: dict) -> StackPlan:
    """plan_stacks as a fresh gridflock-stack process would run it. The engine memoises geometry
    across plans, and a warm memo changes the triangle order of later meshes (same shape, different
    bytes). Clearing it first, one plan at a time, keeps every export byte-identical to the CLI's."""
    with _PLAN_LOCK:
        stacking._BODY_CACHE.clear()
        for fn in vars(geometry).values():
            if callable(getattr(fn, "cache_clear", None)):
                fn.cache_clear()
        p, sp = to_engine(cfg)
        return plan_stacks(p, sp)


def config_key(cfg: dict) -> str:
    return hashlib.sha1(json.dumps(cfg, sort_keys=True).encode()).hexdigest()


def get_entry(raw) -> Entry:
    cfg = normalize(raw)
    key = config_key(cfg)
    with _CACHE_LOCK:
        e = _CACHE.get(key)
        if e is None:
            e = _CACHE[key] = Entry(cfg)
        _CACHE.move_to_end(key)
        while len(_CACHE) > CACHE_SIZE:
            _CACHE.popitem(last=False)
    with e.lock:
        if e.plan is None and e.error is None:
            t = time.perf_counter()
            try:
                e.plan = _plan_like_cli(cfg)
            except ApiError as err:
                e.error = err
            except (ValueError, NotImplementedError, KeyError, AssertionError, TypeError) as err:
                e.error = friendly_error(str(err).strip("'\"") or type(err).__name__)
            e.timings["plan_s"] = round(time.perf_counter() - t, 3)
    if e.error is not None:
        raise e.error
    return e


def _ensure_checks(e: Entry):
    with e.lock:
        if e.checks is None:
            t = time.perf_counter()
            e.checks = check_plan(e.plan)
            e.timings["checks_s"] = round(time.perf_counter() - t, 3)
    return e.checks


# ============================================================================ plan contract
def _r(x, nd=3):
    return round(float(x) + 0.0, nd)


def segment_ids(plan: StackPlan) -> dict:
    """desc.piece_key -> letter, ordered by stack then plate area (largest first). Copies of a piece
    whose corners the stacker harmonized (desc.round_corners) are the same piece."""
    seen = []
    for st in plan.stacks:
        for lv in st.levels:
            d = lv.plate.desc
            if d.piece_key not in [s.piece_key for s in seen]:
                seen.append(d)
    seen.sort(key=lambda d: (-round(d.size[0] * d.size[1], 3), d.segi))
    return {d.piece_key: (chr(ord("A") + i) if i < 26 else f"S{i}") for i, d in enumerate(seen)}, seen


def _tower_json(t, host_index=None):
    if t is None:
        return None
    return {"x": _r(t.corner[0]), "y": _r(t.corner[1]), "w": _r(t.width), "d": _r(t.depth or t.width),
            "inside_cell": bool(t.inside), "brim": _r(t.brim), "host": host_index}


def _problems(plan: StackPlan, checks: dict, sidx: dict) -> list:
    """Only what is actually wrong, in plain words. Routine engine notes (separator corner overhang,
    small first-layer contact, tower placement) are not problems and are not reported."""
    out, failed = [], []
    by_name = {st.name: st for st in plan.stacks}
    for cs in checks["stacks"]:
        for c in cs["checks"]:
            if c["status"] == "FAIL":
                failed.append(f"stack {sidx[cs['name']] + 1}: {c['check']}")
            elif c["status"] == "WARN" and c["id"] == 13:
                st = by_name[cs["name"]]
                side = min(st.levels[0].plate.desc.size)
                out.append({"level": "warn", "text":
                            f"A stack on build plate {st.build_plate + 1} is tall and narrow "
                            f"({st.height:g} mm high on a {side:g} mm wide piece) and could tip over while "
                            "printing. Printing fewer drawers at a time makes it shorter."})
    for cs in checks.get("build_plates", []):
        failed += [f"build plate {cs['index'] + 1}: {c['check']}" for c in cs["checks"] if c["status"] == "FAIL"]
    if failed:
        out.insert(0, {"level": "error", "detail": "; ".join(failed), "text":
                       "This layout failed an internal safety check, so the file may not print correctly. "
                       "Try a slightly different drawer size, and please report it on GitHub."})
    return out


def build_contract(e: Entry) -> dict:
    plan, checks = e.plan, _ensure_checks(e)
    sp = plan.stack_params
    ids, descs = segment_ids(plan)
    e.ids = ids
    sidx = {st.name: i for i, st in enumerate(plan.stacks)}
    first_stack = {}
    for si, st in enumerate(plan.stacks):
        for lv in st.levels:
            first_stack.setdefault(lv.plate.desc.piece_key, si)
    segments = [{
        "id": ids[d.piece_key], "size": [_r(v) for v in d.size],
        "cells": [_r(sum(d.trace[0]), 2), _r(sum(d.trace[1]), 2)],
        "count": sp.sets, "stack": first_stack[d.piece_key],
        "build_plate": plan.stacks[first_stack[d.piece_key]].build_plate,
    } for d in descs]

    plates = []
    for bpl in plan.build_plates:
        t = bpl.tower
        host = sidx.get(t.host) if (t is not None and getattr(t, "host", None)) else None
        plates.append({
            "index": bpl.index, "stacks": [sidx[st.name] for st in bpl.stacks], "height_mm": _r(bpl.height, 3),
            "height_limit_mm": _r(sp.max_height), "swaps": bpl.swaps,
            "pieces": sum(st.n for st in bpl.stacks),
            "prime_tower": _tower_json(t, host),
        })

    stacks = [{
        "index": si, "size": [_r(v) for v in st.levels[0].plate.desc.size],
        "plates": st.n, "height_mm": _r(st.height, 3), "build_plate": st.build_plate,
        "height_limit_mm": _r(sp.max_height), "swaps": st.swaps,
    } for si, st in enumerate(plan.stacks)]

    return {
        "config": dict(e.cfg), "filename": f"{export_stem(e.cfg)}.3mf",
        "segments": segments, "stacks": stacks, "build_plates": plates,
        "drawer": {"size": [_r(v) for v in plan.params.plate_size]},
        "bed": {"size": [_r(v) for v in sp.bed_size], "keepouts": [[_r(v) for v in z] for z in sp.keepouts]},
        "printer": {"id": sp.printer, "name": get_printer(sp.printer).name, "height_mm": _r(sp.max_height)},
        "totals": {"pieces": sum(st.n for st in plan.stacks), "pieces_per_drawer": len(segments),
                   "build_plates": len(plates), "swaps": sum(bp["swaps"] for bp in plates)},
        "problems": _problems(plan, checks, sidx),
    }


def get_contract(e: Entry) -> dict:
    if e.contract is None:
        c = build_contract(e)
        e.contract = c
    return e.contract


# ============================================================================ GLB
def _tm(man, matrix=None) -> trimesh.Trimesh:
    v, f = mesh_arrays(man)
    m = trimesh.Trimesh(v, f, process=False)
    m.merge_vertices()      # no-op for welded manifold output, cheap insurance
    if matrix is not None:
        m.apply_transform(matrix)
    _ = m.vertex_normals    # computed now, exported with include_normals
    return m


def _glb(nodes) -> bytes:
    """nodes: [(name, Trimesh, extras)] -> GLB bytes (Z up, mm, identity node transforms)."""
    scene = trimesh.Scene()
    for name, mesh, extras in nodes:
        scene.add_geometry(mesh, geom_name=f"mesh:{name}", node_name=name, metadata=extras)
    return scene.export(file_type="glb", include_normals=True)


def layout_glb(e: Entry) -> bytes:
    plan = e.plan
    ids = e.ids or segment_ids(plan)[0]
    placed = {}
    for st in plan.stacks:
        for lv in st.levels:
            k = lv.plate.desc.piece_key
            if k not in placed or (placed[k].desc.round_corners and not lv.plate.desc.round_corners):
                placed[k] = lv.plate     # the drawer view shows the piece as planned
    descs = [pp.desc for pp in placed.values()]
    # re-tile in drawer coords from cumulative segment sizes (desc.position is centred and has gaps)
    col_w = {}
    for d in descs:
        col_w.setdefault(d.segi[0], d.size[0])
    nodes = []
    for key, pp in sorted(placed.items(), key=lambda kv: kv[1].desc.segi):
        d = pp.desc
        x0 = sum(w for ix, w in col_w.items() if ix < d.segi[0])
        y0 = sum(o.size[1] for o in descs if o.segi[0] == d.segi[0] and o.segi[1] < d.segi[1])
        local = apply_m(pp.manifold, np.linalg.inv(pp.matrix))
        zmin = local.bounding_box()[2]
        m = np.eye(4)
        m[:3, 3] = (x0 + d.size[0] / 2, y0 + d.size[1] / 2, -zmin)
        nodes.append((f"plate:0:{ids[key]}", _tm(local, m),
                      {"level": 0, "segment": ids[key], "segi": list(d.segi), "z0": 0.0}))
    return _glb(nodes)


def _stack_nodes(e: Entry, si: int) -> list:
    """Nodes of one stack in bed coords. Names carry "@<stack>" so several stacks can share a GLB:
    plate:<level>:<segment>@<stack>, separator:<level>@<stack> (above plate <level>), prop:<level>@<stack>."""
    ids = e.ids or segment_ids(e.plan)[0]
    st = e.plan.stacks[si]
    nodes = []
    for lv in st.levels:
        pp = lv.plate
        nodes.append((f"plate:{lv.index}:{ids[pp.desc.piece_key]}@{si}", _tm(pp.manifold),
                      {"level": lv.index, "z0": _r(pp.z0, 4), "z1": _r(pp.z1, 4), "segment": ids[pp.desc.piece_key],
                       "stack": si, "plate": pp.name, "rot": pp.rot, "flipped": bool(pp.flipped)}))
        if lv.index == 0:
            continue
        below = lv.index - 1  # front-end: separator:<n> sits above plate n
        seps = [m for m in (lv.separator, lv.props_petg) if m is not None and not m.is_empty()]
        if seps:
            sep = seps[0] if len(seps) == 1 else seps[0] + seps[1]
            nodes.append((f"separator:{below}@{si}", _tm(sep),
                          {"level": below, "z0": _r(lv.sep_z0, 4), "z1": _r(lv.sep_z1, 4),
                           "layers": lv.separator_layers, "stack": si}))
        # PLA props and the breakaway PLA anchors through the separator: both PLA between the plates
        pla = [m for m in (lv.props_pla, lv.anchors) if m is not None and not m.is_empty()]
        if pla:
            m = pla[0] if len(pla) == 1 else pla[0] + pla[1]
            bb = m.bounding_box()
            nodes.append((f"prop:{below}@{si}", _tm(m),
                          {"level": below, "z0": _r(bb[2], 4), "z1": _r(bb[5], 4), "stack": si,
                           "anchors": len(lv.anchor_points)}))
    return nodes


def _index(v, n, what):
    if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v < n:
        raise ApiError(f"No {what} {v}; the plan has {n}", what)
    return v


def stack_glb(e: Entry, index) -> bytes:
    return _glb(_stack_nodes(e, _index(index, len(e.plan.stacks), "stack")))


def plate_glb(e: Entry, index) -> bytes:
    bpl = e.plan.build_plates[_index(index, len(e.plan.build_plates), "plate")]
    sidx = {st.name: i for i, st in enumerate(e.plan.stacks)}
    return _glb([n for st in bpl.stacks for n in _stack_nodes(e, sidx[st.name])])


def get_glb(e: Entry, view, index) -> bytes:
    fns = {"layout": lambda: layout_glb(e), "stack": lambda: stack_glb(e, index), "plate": lambda: plate_glb(e, index)}
    if view not in fns:
        raise ApiError('view must be "layout", "plate" or "stack"', "view")
    key = (view,) if view == "layout" else (view, index)
    with e.lock:
        if key not in e.glb:
            t = time.perf_counter()
            e.glb[key] = fns[view]()
            e.timings[f"glb_{'_'.join(map(str, key))}_s"] = round(time.perf_counter() - t, 3)
    return e.glb[key]


# ============================================================================ export
def export_3mf_bytes(e: Entry) -> bytes:
    with e.lock:
        if "3mf" not in e.exports:
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / f"{export_stem(e.cfg)}.3mf"   # the 3MF Title is the file stem
                job.export_plan(e.plan, path, None)   # identical call to gridflock-stack (no "export" block)
                e.exports["3mf"] = path.read_bytes()
    return e.exports["3mf"]


def export_stl_zip_bytes(e: Entry) -> bytes:
    with e.lock:
        if "stl-zip" not in e.exports:
            buf = io.BytesIO()
            with tempfile.TemporaryDirectory() as td, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for obj in job.stack_objects(e.plan):
                    for p in write_part_stls(td, obj):
                        z.write(p, p.name)
            e.exports["stl-zip"] = buf.getvalue()
    return e.exports["stl-zip"]


def export_stem(cfg) -> str:
    """gridstack_p2s_280x504_6sets (+ _lightweight). Also the 3MF Title."""
    style = "" if cfg["style"] == "standard" else f"_{cfg['style']}"
    return f"gridstack_{cfg['printer']}_{cfg['width']:g}x{cfg['depth']:g}_{cfg['sets']}sets{style}"


# ============================================================================ HTTP
def create_app():
    app = FastAPI(title="GridStack", docs_url="/api/docs", openapi_url="/api/openapi.json")

    @app.middleware("http")
    async def no_store(request, call_next):
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def err(e: ApiError):
        body = {"error": e.message}
        if e.field:
            body["field"] = e.field
        return JSONResponse(body, status_code=e.status)

    async def body_of(request: Request) -> dict:
        try:
            b = await request.json()
        except Exception:  # noqa: BLE001
            raise ApiError("Request body is not valid JSON", status=400)
        if not isinstance(b, dict):
            raise ApiError("Request body must be an object", status=400)
        return b

    async def handle(request, fn):
        t = time.perf_counter()
        try:
            b = await body_of(request)
            resp = await run_in_threadpool(fn, b)
        except ApiError as e:
            resp = err(e)
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            resp = JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
        resp.headers["Server-Timing"] = f"total;dur={(time.perf_counter() - t) * 1000:.0f}"
        print(f"{request.url.path} {resp.status_code} {(time.perf_counter() - t) * 1000:.0f} ms", flush=True)
        return resp

    @app.get("/api/schema")
    def schema():
        return SCHEMA

    @app.post("/api/plan")
    async def api_plan(request: Request):
        def fn(b):
            e = get_entry(b.get("config", {}))
            return JSONResponse(get_contract(e))
        return await handle(request, fn)

    @app.post("/api/mesh")
    async def api_mesh(request: Request):
        def fn(b):
            e = get_entry(b.get("config", {}))
            if e.ids is None:
                e.ids = segment_ids(e.plan)[0]
            view = b.get("view")
            data = get_glb(e, view, b.get("plate", 0) if view == "plate" else b.get("stack", 0))
            return Response(data, media_type="model/gltf-binary")
        return await handle(request, fn)

    @app.post("/api/export")
    async def api_export(request: Request):
        def fn(b):
            e = get_entry(b.get("config", {}))
            fmt = b.get("format")
            stem = export_stem(e.cfg)
            if fmt == "3mf":
                data, ctype, name = export_3mf_bytes(e), "model/3mf", f"{stem}.3mf"
            elif fmt == "stl-zip":
                data, ctype, name = export_stl_zip_bytes(e), "application/zip", f"{stem}_stl.zip"
            else:
                raise ApiError('format must be "3mf" or "stl-zip"', "format")
            return Response(data, media_type=ctype, headers={"Content-Disposition": f'attachment; filename="{name}"'})
        return await handle(request, fn)

    from . import bin_api
    bin_api.register(app, handle)

    @app.get("/api/timings")
    def timings():
        return {k[:10]: e.timings for k, e in _CACHE.items()}

    @app.api_route("/api/{rest:path}", methods=["GET", "POST"])
    def not_found(rest: str):
        return JSONResponse({"error": "Not found"}, status_code=404)

    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
    return app


def warm():
    """Pre-compute what the page asks for on first load: the default drawer's plan and layout mesh."""
    try:
        t = time.perf_counter()
        e = get_entry({})
        get_contract(e)
        get_glb(e, "layout", 0)
        print(f"warmed the default drawer in {time.perf_counter() - t:.2f} s", flush=True)
    except Exception as ex:  # noqa: BLE001
        print(f"warming the default drawer failed: {ex}", flush=True)


def main(argv=None):
    import uvicorn
    ap = argparse.ArgumentParser(prog="gridflock-web", description="GridStack web configurator (GridFlock engine)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-warm", action="store_true", help="do not pre-compute the default drawer at startup")
    a = ap.parse_args(argv)
    if not a.no_warm:
        threading.Thread(target=warm, daemon=True).start()
    print(f"GridStack: http://{a.host}:{a.port}/", flush=True)
    uvicorn.run(create_app(), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
