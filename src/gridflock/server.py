"""Web configurator backend: the real GridFlock engine behind the web/ front-end.

    uv run gridflock-web [--host 127.0.0.1] [--port 8765] [--no-warm]

API (contract documented in web/mock_server.py and web/js/api.js):

    GET  /api/schema                              parameter groups + presets
    POST /api/plan    {config}                    print plan (StackPlan.summary + check_plan)
    POST /api/mesh    {config, view:"layout"}     GLB, one set of segments in drawer coords
    POST /api/mesh    {config, view:"plate", plate:i}   GLB, every stack of build plate i in bed coords
    POST /api/mesh    {config, view:"stack", stack:i}   GLB, one stack (isolated) at its bed position
    POST /api/export  {config, format:"3mf"|"stl-zip"}  same code path as gridflock-stack (job.py)

Errors: 422 {error, field?}. `config` is flat: Params fields + StackParams fields (+ sets);
`bed_size` feeds both. Options the port does not implement are not in the schema and are
forced off (connector_intersection_puzzle, numbering).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import re
import tempfile
import threading
import time
import zipfile
from collections import OrderedDict
from dataclasses import fields
from pathlib import Path

import numpy as np
import trimesh
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import job
from .export3mf import write_part_stls
from .params import Params
from .stack_checks import check_plan
from .stacking import StackParams, StackPlan, apply_m, mesh_arrays, plan_stacks

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "web"
JOBS_DIR = ROOT / "jobs"

P_FIELDS = {f.name: f for f in fields(Params)}
S_FIELDS = {f.name: f for f in fields(StackParams)}
FORCED = {"connector_intersection_puzzle": False, "numbering": False}
BOTH = {"bed_size"}                      # fed to Params and StackParams
ZERO_IS_NONE = {"tip_slice", "tower_depth"}  # StackParams None-able fields: 0 in the UI = auto
INT_VEC = {"y_row_count_first"}


class ApiError(Exception):
    def __init__(self, message: str, field: str | None = None, status: int = 422):
        super().__init__(message)
        self.message, self.field, self.status = message, field, status


# ============================================================================ schema
def _default(name):
    if name in ("bed_size",):
        return [256, 256]                # P2S bed (StackParams default); Params' upstream 250x220 is arbitrary
    f = P_FIELDS.get(name) or S_FIELDS[name]
    v = f.default
    if name in ZERO_IS_NONE and v is None:
        return 0
    return list(v) if isinstance(v, tuple) else v


def _p(name, help, type=None, **kw):
    f = P_FIELDS.get(name) or S_FIELDS.get(name)
    assert f is not None, name
    d = _default(name)
    if type is None:
        if isinstance(d, bool):
            type = "bool"
        elif isinstance(d, list):
            type = "vec2" if len(d) == 2 else "vec4"
        elif f.type == "int":
            type = "int"
        else:
            type = "number"
    out = {"name": name, "type": type, "default": d, "help": help}
    if type == "enum":
        kw["options"] = [{"value": v, "label": l} for v, l in kw.pop("options")]
    out.update(kw)
    return out


NESW = ["N", "E", "S", "W"]
MM = {"unit": "mm"}

GROUPS = [
    ("Drawer & printer", [
        _p("plate_size", "Inner width (X) and depth (Y) of the drawer: the whole baseplate, before splitting into "
           "printable segments.", min=42, max=2000, step=1, labels=["X", "Y"], label="Drawer size", **MM),
        _p("bed_size", "Printable bed area. Segments are never larger than this, and every stack is centred on it "
           "(also used as the stack bed for the 3MF).", min=60, max=600, step=1, labels=["X", "Y"], **MM),
        _p("segment_strategy", "upstream: GridFlock's own x/y split algorithms (rows staggered). max: segments "
           "as large as the bed allows on both axes, no stagger, the remainder in one strip per axis.",
           type="enum", options=[("upstream", "Upstream (staggered)"), ("max", "Max (biggest that fit)")]),
        _p("optimize_segments", "max strategy only: search every split of the drawer for the fewest build plates, "
           "then fewest over-tall stacks, then the biggest pieces, then fewest segments/stacks (see Split search in the plan). Off: greedy biggest-first split.",
           label="Optimize split"),
        _p("segment_plan_x", "max strategy only: explicit cells per segment along X, e.g. 6, 1 (must add up to the "
           "drawer's cells, a half cell counts as 1). Empty = automatic.", type="list", label="Split X (cells)",
           min=1, max=50, step=1),
        _p("segment_plan_y", "As Split X, along Y, e.g. 4, 4, 4. Empty = automatic.", type="list",
           label="Split Y (cells)", min=1, max=50, step=1),
        _p("segment_bed_margin", "max strategy only: mm kept free on the bed on each axis "
           "(bed size minus this is usable).", min=0, max=50, step=0.5, **MM),
        _p("alignment", "Where the plate sits in the drawer when it is not a whole number of cells: "
           "0 = left/front, 0.5 = centred, 1 = right/back. Decides how padding is split between opposite edges.",
           min=0, max=1, step=0.05, labels=["X", "Y"]),
        _p("edge_adjust", "Extra padding (positive) or less padding (negative) on the north, east, south and "
           "west edge, e.g. to compensate for a drawer that is not square.", min=-20, max=20, step=0.5,
           labels=NESW, **MM),
    ]),
    ("Fillers", [
        _p("filler_x", "How the partial cell along X is filled. None: padding only. Integer fraction: "
           "add cells of 1/n size. Dynamic: one cell of whatever size remains (if above the minimum).",
           type="enum", options=[(0, "None"), (1, "Integer fraction"), (2, "Dynamic")]),
        _p("filler_y", "As filler X, along Y.", type="enum",
           options=[(0, "None"), (1, "Integer fraction"), (2, "Dynamic")]),
        _p("filler_fraction", "Integer fraction filler: n for 1/n-size cells (2 = half cells).",
           min=1, max=8, step=1, labels=["X", "Y"]),
        _p("filler_minimum_size", "Dynamic filler: smallest partial cell worth adding; below it the last "
           "full cell is enlarged instead.", min=0, max=42, step=1, labels=["X", "Y"], **MM),
    ]),
    ("Plate style", [
        _p("lightweight_style", "Standard: the upstream baseplate. Lattice: posts at every grid intersection "
           "joined by thin ribs, a solid rim and open-frame padding; low profile (top 3.0 mm by default).",
           type="enum", options=[(0, "Standard"), (1, "Lattice")]),
        _p("lattice_post", "Lattice: square post side at every grid intersection (must exceed 8 mm; straight "
           "contact per side = post/2 - 4).", min=8.1, max=30, step=0.5, **MM),
        _p("lattice_rib", "Lattice: width of the ribs along every grid line.", min=0.4, max=6, step=0.1, **MM),
        _p("lattice_rim", "Lattice: width of the solid band kept along the segment's grid outline.",
           min=0, max=10, step=0.5, **MM),
        _p("plate_top", "Absolute plate top in mm above the profile bottom. 0 = off (upstream 4.65 mm; lattice "
           "3.0). Never cuts below 2.5 mm, the end of the band that locates the bins.",
           min=0, max=4.65, step=0.05, **MM),
        _p("hollow", "Leave only a thin wall around the Gridfinity profile (upstream hollow mode). "
           "Removes the bottom lip; cannot be combined with a solid base.", label="Hollow"),
        _p("hollow_wall", "Hollow: wall thickness around the profile.", min=0.4, max=3, step=0.1, **MM),
        _p("hollow_bottom_skin", "Hollow: start the hollow core this far above the bottom (closed floor). "
           "Stacked printing forces 0.4 mm so the next plate has something to rest on.",
           min=0, max=1, step=0.1, **MM),
        _p("remove_bottom_lip", "Remove the small lip at the bottom of the profile (implied by hollow and lattice). "
           "On by default for segment strategy max (stacked jobs): saves ~22 g / 1.9 h on the 280x504 job with "
           "the same bin fit; send false to keep it.", label="Remove bottom lip"),
        _p("open_frame_padding", "Open-frame padding: hollow out the solid padding strips, leaving a frame "
           "(upstream hollow_padding = 1). Lattice forces it on."),
        _p("plate_corner_radius", "Radius of the plate's outer corners.", min=0, max=20, step=0.5, **MM),
        _p("bottom_chamfer", "Chamfer on the bottom outer edge of the plate, per side (N, E, S, W). "
           "Only on sides without a neighbouring segment.", min=0, max=5, step=0.1, labels=NESW, **MM),
        _p("top_chamfer", "Chamfer on the top outer edge of the plate, per side (N, E, S, W).",
           min=0, max=5, step=0.1, labels=NESW, **MM),
        _p("solid_base", "Solid layer added under the whole plate. 0 = none (cells open to the drawer floor).",
           min=0, max=10, step=0.2, **MM),
    ]),
    ("Stacking", [
        _p("sets", "Copies of the whole plate to print (e.g. one per drawer). Multiplies every segment count.",
           min=1, max=50, step=1),
        _p("separator_layers", "PETG layers printed between two PLA plates (Bambu's PLA/PETG mutual-support "
           "guidance: 3 interface layers).", min=1, max=10, step=1),
        _p("separator_layers_bridge", "Separator layers where the separator bridges an open span of the "
           "plate below.", min=1, max=10, step=1),
        _p("layer_height", "Layer height the stack is sliced at. Plate height is rounded to it (tip slice) and "
           "sets the separator thickness.", min=0.08, max=0.32, step=0.04, **MM),
        _p("first_layer_height", "First layer height of the process (must be a multiple of the layer height).",
           min=0.08, max=0.4, step=0.04, **MM),
        _p("max_height", "Build height limit: stacks are split so they stay below it.",
           min=10, max=600, step=1, **MM),
        _p("max_plates_per_stack", "Cap on plates per stack. 0 = only limited by the height limit.",
           min=0, max=200, step=1),
        _p("group", "by_size: one stack (or more, see caps) per segment size. all: mix every size in one plan.",
           type="enum", options=[("by_size", "By segment size"), ("all", "All together")]),
        _p("stack_spacing", "Minimum gap between stacks that share a build plate.", min=0, max=50, step=0.5, **MM),
        _p("plate_print_profile", "Slicer settings written on the plates part. lean: no sparse infill, 3 top "
           "layers, no ensure-vertical-shell (sliced and checked: -167 g PLA, -4.9 h on the 280x504 job, walls "
           "unchanged). slicer: the process defaults (15 % infill). Separators are always printed solid.",
           type="enum", options=[("lean", "Lean (verified)"), ("slicer", "Slicer defaults")]),
        _p("flush_pla_to_petg", "Purge volume when switching from the plate filament to the separator filament "
           "(Bambu's rule for support filaments: 230).", min=0, max=1500, step=10, unit="mm³"),
        _p("flush_petg_to_pla", "Purge volume when switching back from the separator to the plate filament "
           "(Bambu's rule: at least 700). Lower values risk PETG contaminating the plate's first layer.",
           min=0, max=1500, step=10, unit="mm³"),
        _p("max_stack_aspect", "Stability limit: stack height divided by its smallest footprint side. PLA/PETG "
           "interfaces barely bond, so a tall thin stack only stays together by friction. A stack above the "
           "limit is split into shorter side-by-side stacks when that needs no extra build plate; otherwise "
           "it stays and a warning names it. 0 = no limit.", min=0, max=20, step=0.5),
        _p("first_plate_upright", "Print the bed plate upright (ribs on the bed) instead of flipped like the "
           "others. Escape hatch for poor bed adhesion.", label="First plate upright"),
        _p("separator_material", "Separator filament (filament 2). Informational: the 3MF uses PETG Basic.",
           type="enum", options=[("petg", "PETG"), ("support_pla", "Support for PLA")]),
        _p("reserve_tower_cell", "Reserve a free cell column through the stack for the prime tower; otherwise it "
           "goes beside the stack.", label="Prime tower in a cell"),
        _p("tower_near", "Preferred corner for the prime tower cell.", type="enum",
           options=[("rear_left", "Rear left"), ("rear_right", "Rear right"), ("front_left", "Front left"),
                    ("front_right", "Front right"), ("center", "Centre")]),
        _p("tower_width", "Prime tower width (Bambu prime_tower_width, global for the project).",
           min=10, max=60, step=1, **MM),
        _p("tower_depth", "Prime tower depth as computed by the slicer. 0 = assume square.",
           min=0, max=60, step=1, **MM),
        _p("tower_brim", "Prime tower brim width.", min=0, max=10, step=0.5, **MM),
        _p("tower_clearance", "Clearance between the tower (incl. brim) and the plates.",
           min=0, max=10, step=0.5, **MM),
        _p("tower_outside_margin", "Tower beside the stack: minimum distance to the stack and the bed edge.",
           min=0, max=30, step=0.5, **MM),
    ]),
    ("Advanced", [
        _p("separator_margin", "Separator overlap beyond the area that needs support.", min=0, max=3, step=0.1, **MM),
        _p("overhang_angle", "Overhang threshold, degrees from vertical: steeper down-facing faces need a separator.",
           min=20, max=80, step=1, unit="°"),
        _p("max_bridge", "Longest open span a separator may bridge.", min=0, max=30, step=0.5, **MM),
        _p("max_cantilever", "Longest unsupported separator cantilever.", min=0, max=10, step=0.5, **MM),
        _p("prop_clearance", "Gap between props and plates.", min=0, max=3, step=0.1, **MM),
        _p("prop_min_width", "Narrowest prop printed.", min=1, max=10, step=0.5, **MM),
        _p("tip_slice", "Slice taken off the profile tip so the plate height is a whole number of layers. "
           "0 = auto (smallest slice of at least the minimum edge land).", min=0, max=2, step=0.05, **MM),
        _p("min_edge_land", "Minimum flat land the auto tip slice leaves on top of the profile ridges.",
           min=0, max=2, step=0.05, **MM),
        _p("bed_margin", "Stack footprint must stay this far inside the bed edge.", min=0, max=20, step=0.25,
           label="Stack bed margin", **MM),
        _p("min_bed_contact", "First-layer contact area below which a warning is raised.",
           min=0, max=50000, step=100, unit="mm²"),
        _p("density_pla", "Density of the plate material (weight estimate).", min=0.8, max=2, step=0.01,
           unit="g/cm³", label="PLA density"),
        _p("density_petg", "Density of the separator material (weight estimate).", min=0.8, max=2, step=0.01,
           unit="g/cm³", label="PETG density"),
        _p("x_segment_algorithm", "upstream strategy: X split algorithm. Ideal: as even as possible. "
           "Incremental: fill the bed column by column.", type="enum",
           options=[(0, "Ideal"), (1, "Incremental")]),
        _p("x_column_count_first", "upstream incremental X split: cells in the first column (0 = auto).",
           min=0, max=50, step=1),
        _p("y_row_count_first", "upstream Y split: cells in the first row of even/odd columns (0 = auto).",
           min=0, max=50, step=1),
        _p("separate_edge_padding", "Print edge padding as separate strips instead of attaching it to the "
           "outer segments."),
        _p("top_slice", "Upstream top slice: mm removed from the top of the profile (plate_top generalises it).",
           min=0, max=2, step=0.05, **MM),
        _p("fn", "Segments per full circle for every curve (upstream hard-codes 40). Higher is smoother and slower.",
           min=8, max=128, step=4, label="Curve resolution ($fn)"),
    ]),
]

SCHEMA_PARAMS = {p["name"]: p for _, ps in GROUPS for p in ps}
assert not (set(FORCED) & set(SCHEMA_PARAMS))


def _job_preset(name, path):
    cfg = json.loads(Path(path).read_text())
    out = {k: v for k, v in cfg.get("params", {}).items() if k not in FORCED}
    out.update(cfg.get("stack", {}))
    if "sets" in cfg:
        out["sets"] = cfg["sets"]
    unknown = sorted(set(out) - set(SCHEMA_PARAMS))
    if unknown:
        raise RuntimeError(f"preset {path} uses parameters not in the schema: {unknown}")
    return {"name": name, "config": out, "source": str(Path(path).relative_to(ROOT)), "job": cfg.get("name")}


def _aggressive(preset: dict) -> dict:
    """docs/material-analysis.md "aggressive" set: 2 separator layers, 0.2 mm margin, flush 150/450.
    Sliced and checked, but NOT printed: 2-layer films may pinhole, the flush is below Bambu's rule."""
    cfg = dict(preset["config"])
    cfg.update({"separator_layers": 2, "separator_layers_bridge": 2, "separator_margin": 0.2,
                "flush_pla_to_petg": 150, "flush_petg_to_pla": 450})
    return {**preset, "config": cfg, "job": None, "untested": True,
            "note": "untested: print a one-interface test first"}


def build_schema() -> dict:
    presets = [
        _job_preset("My drawer (280×504, P2S, 6 sets)", JOBS_DIR / "dod.json"),
        _job_preset("Lightweight lattice drawer", JOBS_DIR / "dod-lattice.json"),
        {"name": "Single 4×4 test plate",
         "config": {"plate_size": [168, 168], "bed_size": [256, 256], "segment_strategy": "max", "sets": 1}},
        _aggressive(_job_preset("Aggressive savings (untested: print a one-interface test first)",
                                JOBS_DIR / "dod.json")),
    ]
    return {"groups": [{"name": g, "params": ps} for g, ps in GROUPS], "presets": presets}


SCHEMA = build_schema()


# ============================================================================ config -> engine
def _num(v, p, integer=False):
    name = p["name"]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ApiError("Expected a number", name)
    if integer and float(v) != int(v):
        raise ApiError("Expected a whole number", name)
    if p.get("min") is not None and v < p["min"]:
        raise ApiError(f"Must be at least {p['min']:g}", name)
    if p.get("max") is not None and v > p["max"]:
        raise ApiError(f"Must be at most {p['max']:g}", name)
    return int(v) if integer else float(v)  # 1000 and 1000.0 must hash alike (cache key)


def normalize(raw) -> dict:
    """Schema defaults + raw values, type-checked and range-checked. Unknown keys are ignored."""
    if not isinstance(raw, dict):
        raise ApiError("config must be an object", status=400)
    cfg = {}
    raw = dict(raw)
    # stacked ("max") jobs remove the bottom lip unless told otherwise (job.job_param_defaults)
    if raw.get("segment_strategy") == "max" and "remove_bottom_lip" not in raw:
        raw["remove_bottom_lip"] = True
    for name, p in SCHEMA_PARAMS.items():
        v = raw.get(name, p["default"])
        t = p["type"]
        if t == "bool":
            if not isinstance(v, bool):
                raise ApiError("Expected true or false", name)
        elif t == "enum":
            vals = [o["value"] for o in p["options"]]
            if v not in vals or isinstance(v, bool):
                raise ApiError(f"Unknown option {v!r}", name)
        elif t == "list":
            if not isinstance(v, (list, tuple)) or len(v) > 64:
                raise ApiError("Expected a list of whole numbers", name)
            v = [_num(x, p, integer=True) for x in v]
        elif t in ("vec2", "vec4"):
            n = 2 if t == "vec2" else 4
            if not isinstance(v, (list, tuple)) or len(v) != n:
                raise ApiError(f"Expected {n} numbers", name)
            v = [_num(x, p, integer=name in INT_VEC) for x in v]
        else:
            v = _num(v, p, integer=(t == "int"))
        cfg[name] = v
    return cfg


def to_engine(cfg: dict) -> tuple[Params, StackParams]:
    pd, sd = dict(FORCED), {}
    for k, v in cfg.items():
        if isinstance(v, list):
            v = tuple(v)
        if k in ZERO_IS_NONE and v == 0:
            v = None
        if k in P_FIELDS:
            pd[k] = v
        if k in S_FIELDS and (k not in P_FIELDS or k in BOTH):
            sd[k] = v
    return Params(**pd), StackParams(**sd)


_FIELD_NAMES = sorted(SCHEMA_PARAMS, key=len, reverse=True)


def guess_field(msg: str) -> str | None:
    for n in _FIELD_NAMES:
        if re.search(rf"\b{re.escape(n)}\b", msg):
            return n
    low = msg.lower()
    for words, field in (("bed too small", "bed_size"), ("bed", "bed_size"), ("max_height", "max_height"),
                         ("tip slice", "tip_slice"), ("lattice", "lightweight_style"), ("hollow", "hollow"),
                         ("layer height", "layer_height"), ("plate", "plate_size")):
        if words in low:
            return field
    return None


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
                p, sp = to_engine(cfg)
                e.plan = plan_stacks(p, sp)
            except ApiError as err:
                e.error = err
            except (ValueError, NotImplementedError, KeyError, AssertionError, TypeError) as err:
                msg = str(err).strip("'\"") or type(err).__name__
                e.error = ApiError(msg, guess_field(msg))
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
    """desc.key -> letter, ordered by stack then plate area (largest first)."""
    seen = []
    for st in plan.stacks:
        for lv in st.levels:
            d = lv.plate.desc
            if d.key not in [s.key for s in seen]:
                seen.append(d)
    seen.sort(key=lambda d: (-round(d.size[0] * d.size[1], 3), d.segi))
    return {d.key: (chr(ord("A") + i) if i < 26 else f"S{i}") for i, d in enumerate(seen)}, seen


def _tower_json(t, host_index=None):
    if t is None:
        return None
    return {"x": _r(t.corner[0]), "y": _r(t.corner[1]), "w": _r(t.width), "d": _r(t.depth or t.width),
            "inside_cell": bool(t.inside), "brim": _r(t.brim), "host": host_index}


def build_contract(e: Entry) -> dict:
    plan, checks = e.plan, _ensure_checks(e)
    sp = plan.stack_params
    ids, descs = segment_ids(plan)
    e.ids = ids
    sidx = {st.name: i for i, st in enumerate(plan.stacks)}
    first_stack = {}
    for si, st in enumerate(plan.stacks):
        for lv in st.levels:
            first_stack.setdefault(lv.plate.desc.key, si)
    segments = [{
        "id": ids[d.key], "size": [_r(v) for v in d.size],
        "cells": [_r(sum(d.trace[0]), 2), _r(sum(d.trace[1]), 2)],
        "count": sp.sets, "stack": first_stack[d.key], "segi": list(d.segi),
        "build_plate": plan.stacks[first_stack[d.key]].build_plate,
    } for d in descs]

    st_status = {c["name"]: c["status"] for c in checks["stacks"]}
    bp_status = {c["index"]: c["status"] for c in checks.get("build_plates", [])}
    plates = []
    for bpl in plan.build_plates:
        t = bpl.tower
        host = sidx.get(t.host) if (t is not None and getattr(t, "host", None)) else None
        members = [sidx[st.name] for st in bpl.stacks]
        stats = [st_status.get(st.name) for st in bpl.stacks] + [bp_status.get(bpl.index)]
        plates.append({
            "index": bpl.index, "stacks": members, "height_mm": _r(bpl.height, 3),
            "height_limit_mm": _r(sp.max_height), "swaps": bpl.swaps, "separator_layers": bpl.separator_layers,
            "pla_g": _r(sum(st.grams.get("pla", 0) for st in bpl.stacks), 2),
            "petg_g": _r(sum(st.grams.get("petg", 0) for st in bpl.stacks), 2),
            "prime_tower": _tower_json(t, host),
            "status": "FAIL" if "FAIL" in stats else ("WARN" if "WARN" in stats else "PASS"),
        })
    tower_of = {}
    for bp in plates:
        if bp["prime_tower"] and bp["prime_tower"]["host"] is not None:
            tower_of[bp["prime_tower"]["host"]] = bp["prime_tower"]

    stacks = []
    for si, st in enumerate(plan.stacks):
        stacks.append({
            "index": si, "name": st.name, "size": [_r(v) for v in st.levels[0].plate.desc.size],
            "plates": st.n, "height_mm": _r(st.height, 3),
            "pla_g": _r(st.grams.get("pla", 0), 2), "petg_g": _r(st.grams.get("petg", 0), 2),
            "build_plate": st.build_plate, "rotation": st.stack_rotation,
            "position": [_r(v) for v in st.position],
            "prime_tower": tower_of.get(si),          # set on the stack hosting its build plate's tower
            "height_limit_mm": _r(sp.max_height), "swaps": st.swaps,
            "segments": [ids[lv.plate.desc.key] for lv in st.levels],
            "separator_layers": [lv.separator_layers for lv in st.levels[1:]],
            "status": st_status.get(st.name),
        })

    # warnings: FAIL checks first, then plan/build-plate/stack warnings, then WARN checks
    fails, warns = [], []
    for cs in checks["stacks"]:
        label = f"Stack {sidx[cs['name']] + 1}"
        for c in cs["checks"]:
            if c["status"] == "FAIL":
                fails.append(f"FAIL · {label}: check {c['id']} {c['check']}")
            elif c["status"] == "WARN":
                warns.append(f"Check · {label}: {c['check']}")
    for cs in checks.get("build_plates", []):
        label = f"Plate {cs['index'] + 1}"
        for c in cs["checks"]:
            if c["status"] == "FAIL":
                fails.append(f"FAIL · {label}: check {c['id']} {c['check']}")
            elif c["status"] == "WARN":
                warns.append(f"Check · {label}: {c['check']}")
    other = list(plan.warnings)
    for bpl in plan.build_plates:
        other += [f"Plate {bpl.index + 1}: {w}" for w in bpl.warnings]
    for si, st in enumerate(plan.stacks):
        other += [f"Stack {si + 1}: {w}" for w in st.warnings]

    seg = dict(plan.segmentation)
    search = []
    for c in plan.search:
        if c["rank"] <= 6 or c["chosen"]:
            search.append({k: c[k] for k in ("rank", "plan_x", "plan_y", "build_plates", "segments",
                                             "max_height", "swaps", "valid", "chosen")}
                          | {"stacks": len(c["stacks"])})

    return {
        "segments": segments, "stacks": stacks, "build_plates": plates,
        "drawer": {"size": [_r(v) for v in plan.params.plate_size]},
        "bed": {"size": [_r(v) for v in sp.bed_size]},
        "warnings": fails + other + warns,
        "segmentation": {"strategy": seg.get("strategy"), "plan_x": list(seg.get("plan_x", [])),
                         "plan_y": list(seg.get("plan_y", [])), "searched": bool(seg.get("searched")),
                         "candidates": len(plan.search)},
        "search": search,
        "checks": {"overall": checks["overall"], "with_warnings": checks["with_warnings"],
                   "stacks": [{"name": c["name"], "status": c["status"],
                               "checks": [{k: c2[k] for k in ("id", "check", "status")} for c2 in c["checks"]]}
                              for c in checks["stacks"]],
                   "build_plates": [{"index": c["index"], "status": c["status"],
                                     "checks": [{k: c2[k] for k in ("id", "check", "status")} for c2 in c["checks"]]}
                                    for c in checks.get("build_plates", [])]},
        "tip_slice": plan.tip_slice, "plate_height": plan.plate_height, "plate_layers": plan.plate_layers,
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
            placed.setdefault(lv.plate.desc.key, lv.plate)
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
        nodes.append((f"plate:{lv.index}:{ids[pp.desc.key]}@{si}", _tm(pp.manifold),
                      {"level": lv.index, "z0": _r(pp.z0, 4), "z1": _r(pp.z1, 4), "segment": ids[pp.desc.key],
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
        if lv.props_pla is not None and not lv.props_pla.is_empty():
            bb = lv.props_pla.bounding_box()
            nodes.append((f"prop:{below}@{si}", _tm(lv.props_pla),
                          {"level": below, "z0": _r(bb[2], 4), "z1": _r(bb[5], 4), "stack": si}))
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
    """Job name when the config is a job preset (so the 3MF matches gridflock-stack's), else a descriptive stem."""
    for pr in SCHEMA["presets"]:
        if pr.get("job") and normalize(pr["config"]) == cfg:
            return pr["job"]
    dx, dy = cfg["plate_size"]
    return f"gridflock_{dx:g}x{dy:g}_{cfg['sets']}sets"


# ============================================================================ HTTP
def create_app():
    app = FastAPI(title="GridFlock configurator", docs_url="/api/docs", openapi_url="/api/openapi.json")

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

    @app.get("/api/timings")
    def timings():
        return {k[:10]: e.timings for k, e in _CACHE.items()}

    @app.api_route("/api/{rest:path}", methods=["GET", "POST"])
    def not_found(rest: str):
        return JSONResponse({"error": "Not found"}, status_code=404)

    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
    return app


def warm(presets=(0,)):
    for i in presets:
        cfg = SCHEMA["presets"][i]["config"]
        try:
            t = time.perf_counter()
            e = get_entry(cfg)
            get_contract(e)
            e.ids = e.ids or segment_ids(e.plan)[0]
            get_glb(e, "layout", 0)
            print(f"warmed preset {i} in {time.perf_counter() - t:.2f} s", flush=True)
        except Exception as ex:  # noqa: BLE001
            print(f"warming preset {i} failed: {ex}", flush=True)


def main(argv=None):
    import uvicorn
    ap = argparse.ArgumentParser(prog="gridflock-web", description="GridFlock web configurator")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-warm", action="store_true", help="do not pre-compute the first preset at startup")
    a = ap.parse_args(argv)
    if not a.no_warm:
        threading.Thread(target=warm, kwargs={"presets": (0, 1)}, daemon=True).start()
    print(f"GridFlock configurator: http://{a.host}:{a.port}/", flush=True)
    uvicorn.run(create_app(), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
