"""Stacked-print job: JSON config -> Bambu 3MF + STLs + checks (+ optional slice verification).

    uv run gridflock-stack job.json [--slice]
    uv run python -m gridflock.job job.json [--slice]

Config (JSON):
    {
      "name": "dod",                       # output base name
      "out_dir": "out",                    # relative to the current directory
      "printer": "p2s",                    # gridflock.printers id (default p2s): bed, height limit,
                                           # keep-out zones, tower rule and the 3MF presets
      "params": {...},                     # gridflock Params (upstream names + port additions)
      "sets": 6,                           # copies of the whole plate (e.g. drawers)
      "stack": {...},                      # StackParams overrides (layer_height, separator_layers, ...)
      "export": {                          # optional write_bambu_3mf options
        "printer": "...", "process": "...", "filaments": [...], "colors": [...], "bed_type": "...",
        "extra_settings": {...}, "object_settings": {...}
      },
      "slice": false                       # also slice with the Bambu Studio CLI and verify the G-code
    }

Writes out/<name>.3mf (one Bambu plate per build plate, one object per stack; part "plates" = filament 1 PLA, "separators" =
filament 2 PETG, "props" = filament 1 when present), out/<name>-stl/*.stl, out/<name>-checks.json
and, with slicing, out/<name>-slice/ + out/<name>-slice.json.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

from . import export3mf as ex
from .params import Params
from .stack_checks import check_plan
from .stacking import StackParams, StackPlan, mesh_arrays, plan_custom_stack, plan_stacks

BAMBU_CLI = "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"
# The bed plate is upright (StackParams.first_plate_upright: its whole underside on the bed) and gets
# an outer-only brim of StackParams.brim_width against corner lift; bed_margin keeps room for it.
# interface_shells: Bambu treats the faces a plate shares with the separator above / below as
# internal (same object), so a plate's last layers under a separator got only 12 % sparse infill and
# the separator's first PETG layer printed onto open infill (loose PETG loops on the adhoc 480 x 504
# print's 9 mm padding strip; 13.4 mm unsupported, verify_slice "interfaces"). With it, every plate
# gets its top shells (and bottom shells) at each separator, as if printed alone.
DEFAULT_OBJECT_SETTINGS = {"brim_type": "no_brim", "interface_shells": "1"}


# Per-part slicer settings (verified by slicing the DoD job, docs/material-analysis.md).
# Separators: Bambu treats the faces shared with the plates as internal and would fill the separator
# with 15 % sparse infill; it must be a solid PETG film.
SEPARATOR_SETTINGS = {"sparse_infill_density": "100%"}
# Plates "lean": 12 % crosshatch sparse infill, 2 top layers (with interface_shells every plate has them
# under its separator: the first bridges the infill, the second closes the surface the PETG is laid
# on; 3 cost +36 g PLA on DoD), no ensure-vertical-shell (docs/material-
# analysis.md section 0). The earlier 0 % infill left the inside of every rib and edge strip empty and
# Bambu closed it with bridge lines running ALONG the channel, anchored only at its ends (up to 254 mm).
# 12 % crosshatch is the least infill that keeps every Bridge / Floating-vertical-shell line within
# max_bridge (6 mm) of support on standard and hollow plates (verify_slice "bridges"); lattice below.
PLATE_PROFILES = {
    "lean": {"sparse_infill_density": "12%", "sparse_infill_pattern": "crosshatch", "top_shell_layers": 2,
             "top_shell_thickness": 0, "ensure_vertical_shell_thickness": "disabled"},
    "slicer": {},
}
# Lattice plates under "lean" use 30 % grid instead: their rim strips and posts leave slots of
# varying width (0.9-1.8 mm inside the walls, 150x150 / 400x250) that 12 % crosshatch crosses only
# every 10-40 mm (Bambu closes them with one bridge line along the slot). 30 % grid crosses any slot
# within ~3 mm; cheaper than 3 wall loops + 20 % crosshatch or solid (analysis/bridges/results).
LATTICE_LEAN_EXTRA = {"sparse_infill_density": "30%", "sparse_infill_pattern": "grid"}
# Modifier over edge strips of a critical width (stacking.padding_band): solid infill fills the ~1 mm
# slot that 12 % crosshatch leaves unsupported there (10-41 mm bridge spans otherwise).
PADDING_BAND_SETTINGS = {"sparse_infill_density": "100%"}


def plate_settings(plan: StackPlan) -> dict:
    """Per-part settings of the "plates" (and PLA "props") parts for the plan's plate_print_profile."""
    prof = plan.stack_params.plate_print_profile
    if prof not in PLATE_PROFILES:
        raise ValueError(f"plate_print_profile must be one of {sorted(PLATE_PROFILES)}, not {prof!r}")
    out = dict(PLATE_PROFILES[prof])
    if prof == "lean" and getattr(plan.params, "lightweight_style", 0) == 1:
        out.update(LATTICE_LEAN_EXTRA)
    return out


def _part(name, man, filament, settings=None, subtype="normal_part"):
    v, f = mesh_arrays(man)
    return ex.Part(name, v, f, filament, dict(settings) if settings else None, subtype)


def object_settings_for(sp: StackParams) -> dict:
    out = dict(DEFAULT_OBJECT_SETTINGS)
    if sp.brim_width > 0:
        out.update({"brim_type": "outer_only", "brim_width": f"{sp.brim_width:g}", "brim_object_gap": "0"})
    return out


def stack_objects(plan: StackPlan, object_settings=None) -> list:
    objs = []
    plate_set = plate_settings(plan)
    for st in plan.stacks:
        parts = [_part("plates", st.part("plates"), 1, plate_set)]
        sep = st.part("separator")
        if sep is not None:
            parts.append(_part("separators", sep, 2, SEPARATOR_SETTINGS))
        props = st.part("props")
        if props is not None:
            # PLA props are printed like the plates: with process defaults their 15 % grid top left
            # 6.8 mm floating shells (520x480 lattice)
            parts.append(_part("props", props, 1, plate_set))
        band = st.part("padding_band")
        if band is not None and not band.is_empty():
            parts.append(_part("padding_band", band, 1, PADDING_BAND_SETTINGS, "modifier_part"))
        objs.append(ex.StackObject(st.name, parts, settings=dict(object_settings or object_settings_for(plan.stack_params)),
                                   absolute_xy=True))  # vertices are bed coordinates of its build plate
    return objs


def printer_export(printer_id: str) -> dict:
    """write_bambu_3mf presets for a printer (gridflock.printers): machine, process, PLA + PETG
    Basic, bed type. The PLA/PETG wiki settings want a Smooth/Textured PEI plate
    (MIXED_PLA_PETG_DEFAULTS); the printer's default bed type is used only if it cannot take it."""
    from .printers import get_printer
    pr = get_printer(printer_id)
    if not pr.usable:
        raise ValueError(f"{pr.name} cannot be used: {'; '.join(pr.problems)}")
    bed = ex.MIXED_PLA_PETG_DEFAULTS["bed_type"]
    if bed in pr.unsupported_bed_types:
        bed = pr.bed_type
    out = {"printer": pr.machine, "process": pr.process, "filaments": [pr.pla, pr.petg], "bed_type": bed}
    if pr.extruders > 1:
        out["filament_map"] = [1, 2]   # PLA on extruder 1, PETG on extruder 2 (Bambu's numbering)
    return out


def export_plan(plan: StackPlan, path, export: dict | None = None) -> dict:
    """Write the Bambu project. Returns what was written (tower positions per plate etc.).
    Presets come from the plan's printer (StackParams.printer); an ``export`` block overrides them."""
    sp = plan.stack_params
    export = {**printer_export(sp.printer), **dict(export or {})}
    objs = stack_objects(plan, export.get("object_settings"))
    by_name = {st.name: o for st, o in zip(plan.stacks, objs)}
    plates = [[by_name[st.name] for st in bpl.stacks] for bpl in plan.build_plates]
    # one prime tower per build plate; objects keep their bed xy (absolute_xy), so the tower
    # corner is used as planned
    towers = [None if bpl.tower is None else tuple(bpl.tower.corner) for bpl in plan.build_plates]
    kw = {}
    for k_src, k_dst in (("printer", "printer"), ("process", "process"), ("extra_settings", "extra_settings"),
                         ("filament_settings", "filament_settings"), ("bed_type", "bed_type"),
                         ("filament_map", "filament_map")):
        if k_src in export:
            kw[k_dst] = export[k_src]
    if "filaments" in export:
        kw["filament_names"] = export["filaments"]
    if "colors" in export:
        kw["filament_colors"] = export["colors"]
    if "flush_volumes" in export:
        kw["flush_volumes"] = {tuple(int(x) for x in k.split(",")): v for k, v in export["flush_volumes"].items()}
    else:
        kw["flush_volumes"] = {(1, 2): sp.flush_pla_to_petg, (2, 1): sp.flush_petg_to_pla}
    ex.write_bambu_3mf(path, plates, layer_height=sp.layer_height,
                       plate_names=["+".join(st.name for st in bpl.stacks) for bpl in plan.build_plates],
                       prime_tower_xy=towers,
                       prime_tower_width=sp.tower_width, prime_tower_brim_width=sp.tower_brim, **kw)
    return {"objects": objs, "tower_xy": towers}


# ---------------------------------------------------------------------------- G-code verification
def analyse_gcode(path, zones=()) -> dict:
    """Per Z: tools that extrude object features; prime tower extent; tool changes; bounding box of
    every printed (non-"Custom") extrusion and how many of them touch a keep-out zone (x0, y0, x1, y1).
    T255 / T1000 / T65535 etc. are firmware unload / special commands, not filament changes.
    Positions are bed coordinates: Bambu writes G-code XY minus the machine's ``extruder_offset``
    (X1 / P1: 0x2), so it is added back (zones are given in bed coordinates)."""
    tool, z, feat = None, 0.0, None
    x = y = None
    obj_tools = defaultdict(set)
    feat_by_tool = defaultdict(lambda: defaultdict(int))   # tool -> feature -> extrusion moves
    e_by_tool = defaultdict(float)                          # tool -> filament mm into object features (M83)
    tower = [1e9, 1e9, -1e9, -1e9]
    toolchanges = []
    header = {}
    ext_bbox = [1e9, 1e9, -1e9, -1e9]
    brim_layers = defaultdict(int)   # (z, tool) -> Brim extrusion moves
    brim_segs = []                   # Brim extrusion moves in bed coordinates
    in_zones = 0
    zones = [tuple(float(v) for v in z) for z in zones]
    off = (0.0, 0.0)
    zones_g = list(zones)   # zones in G-code coordinates
    for line in open(path, encoding="utf-8", errors="replace"):
        s = line.strip()
        if s.startswith("; extruder_offset = "):
            ox, oy = (float(v) for v in s.split("=", 1)[1].split(",")[0].strip().lower().split("x"))
            off = (ox, oy)
            zones_g = [(z[0] - ox, z[1] - oy, z[2] - ox, z[3] - oy) for z in zones]
            continue
        if s.startswith("; total filament weight") or s.startswith("; total filament length") \
                or s.startswith("; model printing time") or s.startswith("; total filament change"):
            k, _, v = s[2:].partition(":")
            header[k.strip()] = v.strip()
            continue
        if s.startswith("; Z_HEIGHT:"):
            z = round(float(s.split(":")[1]), 3)
            continue
        if s.startswith("; FEATURE:"):
            feat = s.split(":", 1)[1].strip()
            continue
        m = re.match(r"^T(\d+)\b", s)
        if m:
            t = int(m.group(1))
            if t < 255:
                if tool is not None and t != tool:
                    toolchanges.append((z, tool, t))
                tool = t
            continue
        if s.startswith(("G1 ", "G0 ", "G2 ", "G3 ")):
            code = s.split(";")[0]
            mx = re.search(r"X(-?[\d.]+)", code)
            my = re.search(r"Y(-?[\d.]+)", code)
            me = re.search(r"E(-?[\d.]+)", code)
            nx = float(mx.group(1)) if mx else x
            ny = float(my.group(1)) if my else y
            if me and (mx or my) and float(me.group(1)) > 0 and x is not None and feat:
                if feat not in ("Custom", "Undefined", "Flush"):
                    ext_bbox[0] = min(ext_bbox[0], x, nx)
                    ext_bbox[1] = min(ext_bbox[1], y, ny)
                    ext_bbox[2] = max(ext_bbox[2], x, nx)
                    ext_bbox[3] = max(ext_bbox[3], y, ny)
                    for z0, z1_, z2, z3 in zones_g:
                        if (max(x, nx) > z0 and min(x, nx) < z2 and max(y, ny) > z1_ and min(y, ny) < z3):
                            in_zones += 1
                            break
                if feat == "Brim":
                    brim_layers[(z, tool)] += 1
                    brim_segs.append((x + off[0], y + off[1], nx + off[0], ny + off[1]))
                if feat in ("Prime tower", "Wipe tower"):
                    tower[0] = min(tower[0], x, nx)
                    tower[1] = min(tower[1], y, ny)
                    tower[2] = max(tower[2], x, nx)
                    tower[3] = max(tower[3], y, ny)
                elif feat not in ("Custom", "Flush", "Undefined", "Skirt", "Brim"):
                    obj_tools[z].add(tool)
                    feat_by_tool[tool][feat] += 1
                    e_by_tool[tool] += float(me.group(1))
            x, y = nx, ny
    if tower[0] < 1e8:
        tower = [tower[0] + off[0], tower[1] + off[1], tower[2] + off[0], tower[3] + off[1]]
    if ext_bbox[0] < 1e8:
        ext_bbox = [ext_bbox[0] + off[0], ext_bbox[1] + off[1], ext_bbox[2] + off[0], ext_bbox[3] + off[1]]
    return {"obj_tools": {k: sorted(v) for k, v in obj_tools.items()}, "tower_bbox": tower, "extruder_offset": off,
            "features_by_tool": {t: dict(f) for t, f in feat_by_tool.items()},
            "object_filament_mm3": {t: e * math.pi * 0.875 ** 2 for t, e in e_by_tool.items()},
            "toolchanges": toolchanges, "header": header, "extrusion_bbox": ext_bbox, "extrusions_in_zones": in_zones,
            "brim_layers": dict(brim_layers), "brim_segments": brim_segs}


# ---------------------------------------------------------------------------- bridge gate
BRIDGE_FEATURES = ("Bridge", "Internal Bridge")
FLOATING_FEATURES = ("Floating vertical shell",)
_NOT_SUPPORT = ("Prime tower", "Wipe tower", "Custom", "Flush", "Undefined", "Skirt", "Brim")


def _unsupported_span(run, prev, step=0.1, tol=0.05) -> float:
    """Longest stretch (mm) of the straight line run[2:6] with no extrusion of the layer below
    within that extrusion's half width (+ tol). prev = (x0, y0, x1, y1, halfwidth) arrays."""
    x0, y0, x1, y1 = run[2:6]
    L = math.hypot(x1 - x0, y1 - y0)
    if prev is None or len(prev[0]) == 0:
        return L
    n = max(2, int(math.ceil(L / step)) + 1)
    t = np.linspace(0.0, 1.0, n)
    px, py = x0 + t * (x1 - x0), y0 + t * (y1 - y0)
    ax, ay, bx, by, hw = prev
    lo_x, hi_x, lo_y, hi_y = min(x0, x1) - 1, max(x0, x1) + 1, min(y0, y1) - 1, max(y0, y1) + 1
    sel = ((np.maximum(ax, bx) >= lo_x) & (np.minimum(ax, bx) <= hi_x)
           & (np.maximum(ay, by) >= lo_y) & (np.minimum(ay, by) <= hi_y))
    ax, ay, bx, by, hw = ax[sel], ay[sel], bx[sel], by[sel], hw[sel]
    sup = np.zeros(n, dtype=bool)
    if len(ax):
        dx, dy = bx - ax, by - ay
        dd = np.maximum(dx * dx + dy * dy, 1e-12)
        chunk = max(1, int(4e6 // len(ax)))
        for i in range(0, n, chunk):
            qx, qy = px[i:i + chunk, None], py[i:i + chunk, None]
            u = np.clip(((qx - ax) * dx + (qy - ay) * dy) / dd, 0.0, 1.0)
            d2 = (qx - ax - u * dx) ** 2 + (qy - ay - u * dy) ** 2
            sup[i:i + chunk] = (d2 <= (hw + tol) ** 2).any(axis=1)
    if sup.all():
        return 0.0
    # longest run of False
    s = np.concatenate(([True], sup, [True])).astype(np.int8)
    d = np.diff(s)
    starts, ends = np.where(d == -1)[0], np.where(d == 1)[0]
    return float((ends - starts).max() * L / (n - 1))


def bridge_stats(path, threshold: float = 6.0, top: int = 5, angle_tol_deg: float = 5.0) -> dict:
    """Unsupported lines in a Bambu G-code: Bridge and Floating-vertical-shell extrusion runs.

    A run is a chain of consecutive extruding moves of one feature (and tool) whose direction changes
    by less than ``angle_tol_deg``: collinear pieces count as one line, the zig-zag connector between
    two bridge lines ends it. Bambu's labels alone do not mean "unsupported" (a wall above solid infill
    is a "Floating vertical shell"; an internal bridge over sparse infill is a long "Bridge" resting on
    the grid), so every run longer than ``threshold`` is checked against the extrusions of the layer
    below (any feature but tower/flush, any tool): its *span* is the longest stretch with nothing under
    it. Returns {kind ("bridge" | "floating"): {tool: {"runs", "max_mm" (longest line), "max_span_mm",
    "over" (runs with span > threshold), "top" ([span, len, z, x0, y0, x1, y1], longest spans)}}}."""
    cos_tol = math.cos(math.radians(angle_tol_deg))
    kinds = {f: "bridge" for f in BRIDGE_FEATURES}
    kinds.update({f: "floating" for f in FLOATING_FEATURES})
    stats: dict = {}
    tool, z, feat, kind, width = 0, 0.0, None, None, 0.4
    x = y = None
    run = None   # [length, z, x0, y0, x1, y1, ux, uy, tool, kind]
    cur: list = []           # this layer's support segments (x0, y0, x1, y1, halfwidth)
    prev_raw: list = []
    prev_arr = None

    def prev():
        nonlocal prev_arr
        if prev_arr is None:
            a = np.array(prev_raw, dtype=float).reshape(-1, 5)
            prev_arr = tuple(a[:, i] for i in range(5))
        return prev_arr

    def close():
        nonlocal run
        if run is None:
            return
        L = run[0]
        s = stats.setdefault(run[9], {}).setdefault(run[8], {"runs": 0, "max_mm": 0.0, "max_span_mm": 0.0,
                                                              "over": 0, "top": []})
        s["runs"] += 1
        s["max_mm"] = max(s["max_mm"], round(L, 2))
        if L > threshold:
            span = _unsupported_span(run, prev())
            s["max_span_mm"] = max(s["max_span_mm"], round(span, 2))
            if span > threshold:
                s["over"] += 1
            s["top"].append([round(span, 2), round(L, 2), round(run[1], 3), *[round(v, 2) for v in run[2:6]]])
            if len(s["top"]) > 8 * top:
                s["top"] = sorted(s["top"], reverse=True)[:top]
        else:
            s["max_span_mm"] = max(s["max_span_mm"], 0.0)
        run = None

    for line in open(path, encoding="utf-8", errors="replace"):
        if line.startswith(";"):
            if line.startswith("; FEATURE:"):
                close()
                feat = line[10:].strip()
                kind = kinds.get(feat)
            elif line.startswith("; LINE_WIDTH:"):
                width = float(line.split(":", 1)[1])
            elif line.startswith("; Z_HEIGHT:"):
                close()
                z = float(line.split(":", 1)[1])
                prev_raw, cur, prev_arr = cur, [], None
            continue
        if line[0] == "T":
            m = re.match(r"^T(\d+)\b", line)
            if m and int(m.group(1)) < 1000:
                close()
                tool = int(m.group(1))
            continue
        if not line.startswith(("G1 ", "G0 ", "G2 ", "G3 ")):
            continue
        code = line.split(";", 1)[0]
        d = dict((k, float(v)) for k, v in re.findall(r"([XYEIJ])(-?[\d.]+)", code))
        nx, ny = d.get("X", x), d.get("Y", y)
        e = d.get("E", 0.0)
        moved = x is not None and nx is not None and (nx != x or ny != y)
        is_arc = code.startswith(("G2", "G3"))
        if e > 0 and moved and feat not in _NOT_SUPPORT:
            if is_arc and ("I" in d or "J" in d):   # arc fitting (X1 / P1 / A1 processes): as polyline
                px, py = x, y
                for qx, qy in _arc_points(x, y, nx, ny, d.get("I", 0.0), d.get("J", 0.0), code.startswith("G2")):
                    cur.append((px, py, qx, qy, width / 2))
                    px, py = qx, qy
            else:
                cur.append((x, y, nx, ny, width / 2))
        if kind and e > 0 and moved and not is_arc:
            dx, dy = nx - x, ny - y
            L = math.hypot(dx, dy)
            ux, uy = dx / L, dy / L
            if run is not None and run[9] == kind and run[8] == tool and ux * run[6] + uy * run[7] >= cos_tol:
                run[0] += L
                run[4], run[5] = nx, ny
            else:
                close()
                run = [L, z, x, y, nx, ny, ux, uy, tool, kind]
        elif moved or e < 0:
            close()   # travel, wipe, retraction or another feature's extrusion ends the line
        x, y = nx, ny
    close()
    for per_tool in stats.values():
        for s in per_tool.values():
            s["top"] = sorted(s["top"], reverse=True)[:top]
    return stats


def bridge_summary(gcode, max_span: float) -> dict:
    """Bridge gate of one plate: ok = no Bridge / Floating-vertical-shell line has an unsupported
    span longer than ``max_span`` (StackParams.max_bridge)."""
    st = bridge_stats(gcode, max_span)
    out = {"max_span_mm": max_span}
    ok = True
    for kind in ("bridge", "floating"):
        per_tool = st.get(kind, {})
        out[kind] = {f"T{t}": {"runs": s["runs"], "max_len_mm": s["max_mm"], "max_span_mm": s["max_span_mm"],
                               "over_limit": s["over"], "worst": s["top"][:3]}
                     for t, s in sorted(per_tool.items())}
        ok &= all(s["over"] == 0 for s in per_tool.values())
    out["ok"] = ok
    return out


# ---------------------------------------------------------------------------- interface gate
# The first layer of each separator (PETG on the plate below) and the first plate layer on each
# separator (PLA on PETG) must print onto a closed surface. Over 12 % crosshatch the free stretches
# are 3.4-23 mm (the PETG printed there as loose loops: adhoc 480 x 504 print, 9 mm padding strip);
# on a closed surface the longest is 0.6 mm, where a separator wall rounds a corner over its
# 0.4 mm margin (lattice, "Overhang wall"). A line hanging <= 1 mm (about two line widths) between
# supported points is a short bridge; 1 mm separates the two cases with margin on both sides.
INTERFACE_TOL = 1.0         # mm, longest unsupported stretch allowed in an interface layer
_RASTER = 0.05              # mm per pixel


def _arc_points(x, y, nx, ny, i, j, cw, step=0.3):
    """Points (excluding the start) of a G2 (cw) / G3 arc from (x, y) to (nx, ny), centre (x+i, y+j)."""
    cx, cy = x + i, y + j
    r = math.hypot(i, j)
    a0, a1 = math.atan2(y - cy, x - cx), math.atan2(ny - cy, nx - cx)
    sweep = a1 - a0
    if cw and sweep >= 0:
        sweep -= 2 * math.pi
    elif not cw and sweep <= 0:
        sweep += 2 * math.pi
    n = max(1, int(math.ceil(abs(sweep) * r / step)))
    pts = [(cx + r * math.cos(a0 + sweep * k / n), cy + r * math.sin(a0 + sweep * k / n)) for k in range(1, n)]
    return pts + [(nx, ny)]


def _layers(path):
    """Yield (z, [(tool, feature, x0, y0, x1, y1, width)]) per layer: object extrusions only."""
    tool, z, feat, width = 0, None, None, 0.4
    x = y = None
    segs = []
    for line in open(path, encoding="utf-8", errors="replace"):
        if line.startswith(";"):
            if line.startswith("; FEATURE:"):
                feat = line[10:].strip()
            elif line.startswith("; LINE_WIDTH:"):
                width = float(line.split(":", 1)[1])
            elif line.startswith("; Z_HEIGHT:"):
                if z is not None:
                    yield z, segs
                z, segs = float(line.split(":", 1)[1]), []
            continue
        if line[0] == "T":
            m = re.match(r"^T(\d+)\b", line)
            if m and int(m.group(1)) < 255:
                tool = int(m.group(1))
            continue
        if not line.startswith(("G1 ", "G0 ", "G2 ", "G3 ")):
            continue
        code = line.split(";", 1)[0]
        d = dict((k, float(v)) for k, v in re.findall(r"([XYEIJ])(-?[\d.]+)", code))
        nx, ny = d.get("X", x), d.get("Y", y)
        if d.get("E", 0.0) > 0 and x is not None and nx is not None and (nx != x or ny != y) \
                and feat not in _NOT_SUPPORT:
            if code.startswith(("G2", "G3")) and ("I" in d or "J" in d):   # arc fitting (X1 / P1 / A1)
                px, py = x, y
                for qx, qy in _arc_points(x, y, nx, ny, d.get("I", 0.0), d.get("J", 0.0), code.startswith("G2")):
                    segs.append((tool, feat, px, py, qx, qy, width))
                    px, py = qx, qy
            else:
                segs.append((tool, feat, x, y, nx, ny, width))
        x, y = nx, ny
    if z is not None:
        yield z, segs


def _sample(segs, step):
    a = np.array([s[2:6] for s in segs], dtype=float).reshape(-1, 4)
    L = np.hypot(a[:, 2] - a[:, 0], a[:, 3] - a[:, 1])
    n = np.maximum(2, np.ceil(L / step).astype(int) + 1)
    idx = np.repeat(np.arange(len(a)), n)
    t = np.concatenate([np.linspace(0, 1, k) for k in n]) if len(n) else np.zeros(0)
    px = a[idx, 0] + t * (a[idx, 2] - a[idx, 0])
    py = a[idx, 1] + t * (a[idx, 3] - a[idx, 1])
    return idx, px, py, L, n


def interface_support(path, tol: float = INTERFACE_TOL, top: int = 5) -> dict:
    """Unsupported stretches in the layers where the printed tool set changes (separator on plate,
    plate on separator). For each such layer, every extrusion (any feature, tower excluded) is
    sampled every 0.05 mm; a point is supported when the nearest extrusion centreline of the layer
    below is within that line's half width + 0.05 mm (EDT on a 0.05 mm raster). Returns
    {"layers", "max_mm", "over" (extrusions with a stretch > tol), "worst": [[mm, z, tool, feature,
    x0, y0, x1, y1]], "per_layer": [[z, tools_below, tools, max_mm, n_over]]}."""
    from scipy.ndimage import distance_transform_edt
    out = {"tol_mm": tol, "layers": 0, "max_mm": 0.0, "over": 0, "worst": [], "per_layer": []}
    prev_z, prev = None, None
    for z, segs in _layers(path):
        if not segs:
            continue
        tools = sorted({s[0] for s in segs})
        if prev is not None and tools != sorted({s[0] for s in prev}):
            # raster of the layer below, cropped to this layer's extent
            cur = np.array([s[2:6] for s in segs])
            x0, y0 = cur[:, [0, 2]].min() - 2, cur[:, [1, 3]].min() - 2
            x1, y1 = cur[:, [0, 2]].max() + 2, cur[:, [1, 3]].max() + 2
            W, H = int((x1 - x0) / _RASTER) + 2, int((y1 - y0) / _RASTER) + 2
            occ = np.zeros((W, H), dtype=bool)
            _, qx, qy, _, _ = _sample(prev, _RASTER / 2)
            ix, iy = ((qx - x0) / _RASTER).astype(int), ((qy - y0) / _RASTER).astype(int)
            k = (ix >= 0) & (iy >= 0) & (ix < W) & (iy < H)
            occ[ix[k], iy[k]] = True
            dist = distance_transform_edt(~occ) * _RASTER
            hw = float(np.median([s[6] for s in prev])) / 2 + 0.05
            idx, px, py, L, n = _sample(segs, _RASTER)
            jx = np.clip(((px - x0) / _RASTER).round().astype(int), 0, W - 1)
            jy = np.clip(((py - y0) / _RASTER).round().astype(int), 0, H - 1)
            unsup = dist[jx, jy] > hw + _RASTER   # + one pixel of raster error
            worst_layer, n_over = 0.0, 0
            start = 0
            for si, cnt in enumerate(n):
                u = unsup[start:start + cnt]
                start += cnt
                if not u.any():
                    continue
                s_ = np.concatenate(([False], u, [False])).astype(np.int8)
                dd = np.diff(s_)
                runs = (np.where(dd == -1)[0] - np.where(dd == 1)[0]).max()
                mm = float(runs - 1) * L[si] / (cnt - 1) if cnt > 1 else 0.0
                if mm > tol:
                    n_over += 1
                    seg = segs[si]
                    out["worst"].append([round(mm, 2), z, seg[0], seg[1], *[round(v, 2) for v in seg[2:6]]])
                worst_layer = max(worst_layer, mm)
            out["layers"] += 1
            out["over"] += n_over
            out["max_mm"] = max(out["max_mm"], round(worst_layer, 2))
            out["per_layer"].append([z, sorted({s[0] for s in prev}), tools, round(worst_layer, 2), n_over])
            out["worst"] = sorted(out["worst"], reverse=True)[:top]
        prev_z, prev = z, segs
    out["ok"] = out["over"] == 0
    return out


ANCHOR_MIN_T0_MM = 2.0   # mm of T0 extrusion centreline within an anchor's radius per separator layer
                         # (measured: 4.76 mm, outer + inner wall loop of a 1.6 mm anchor)
ANCHOR_BOND_BELOW_MM = 1.0   # mm of T0 within the anchor radius in the plate layer under its first layer
ANCHOR_BOND_ABOVE_MM = 0.5   # ... and in the upper plate's first layer over its top layer (at least partly)
                             # (both for a 1.6 mm anchor; scaled with the diameter below that)
CORNER_MIN_T0_MM = min(ANCHOR_MIN_T0_MM, 0.45 * math.pi * 0.9)  # 1.27 mm: a 0.9 mm corner anchor's one loop
                                                                 # (measured 1.57-1.66 mm, printer matrix X1 / A1 mini)


def interface_corner_points(st, sp=None) -> dict:
    """{interface index: outline corners} of a stack: the corners of the bounding rectangle of the
    outline both plates share (stacking.outline_corners), from the placed meshes, not the anchors.
    With ``sp``: {index: [(corner, upper plate printable near it: stacking.corner_upper_printable)]}."""
    from .stacking import corner_upper_printable, fill_holes, outline_corners
    out, cache = {}, {}
    for lv in st.levels[1:]:
        lo, up = st.levels[lv.index - 1].plate, lv.plate
        key = (lo.desc.key, lo.flipped, tuple(np.round(lo.matrix[:2, [0, 1, 3]], 6).ravel()),
               up.desc.key, up.flipped, tuple(np.round(up.matrix[:2, [0, 1, 3]], 6).ravel()))
        if key not in cache:
            cs = outline_corners(fill_holes(lo.manifold.project()) ^ fill_holes(up.manifold.project()))
            if sp is not None:
                first = up.manifold.slice(up.z0 + sp.layer_height / 2)
                cs = [(c, corner_upper_printable(first, c, sp)) for c in cs]
            cache[key] = cs
        out[lv.index] = cache[key]
    return out


def anchor_gcode_check(path, bpl, sp) -> dict:
    """Anchors in the G-code (bed coordinates; the G-code is shifted back by the machine's
    extruder_offset), matched by position, not by feature name:
    - every planned anchor is printed: in each of its separator layers, at least ANCHOR_MIN_T0_MM of
      T0 (PLA) extrusion lies within the anchor radius of its planned centre;
    - corners (independent of the plan's anchor list): at every outer corner of every interface
      outline (interface_corner_points), each separator layer has T0 extrusion (>= CORNER_MIN_T0_MM)
      within corner_anchor_max of the corner point, inside the outline's rectangle; its centroid is
      the printed corner anchor, whose distance to the corner is reported;
    - bond: under each planned anchor's first layer, ANCHOR_BOND_BELOW_MM of T0 within its radius in
      the plate's top layer, and over its last layer ANCHOR_BOND_ABOVE_MM in the upper plate's first."""
    lh = sp.layer_height
    cmax = getattr(sp, "corner_anchor_max", 6.0)
    want = {}      # z -> [(x, y, r)] anchors
    below, above = {}, {}   # z -> [(x, y, r)] bond probes
    cwant = {}     # z -> [(cx, cy, (x0, y0, x1, y1), tag)] corner probes
    n_planned = n_corner = 0
    for st in bpl.stacks:
        corners = interface_corner_points(st, sp)   # gated even when corner_anchors is off
        for lv in st.levels[1:]:
            k0 = int(round(lv.sep_z0 / lh))
            k1 = int(round(lv.sep_z1 / lh))
            cs = corners.get(lv.index, [])
            if cs and k1 > k0:
                xs, ys = [c[0] for c, _ in cs], [c[1] for c, _ in cs]
                rect = (min(xs), min(ys), max(xs), max(ys))
                for k in range(k0 + 1, k1 + 1):
                    for c, printable in cs:
                        cwant.setdefault(round(k * lh, 3), []).append((c[0], c[1], rect, (st.name, lv.index, printable)))
                        n_corner += 1
            if not lv.anchor_points:
                continue
            d0 = lv.anchor_diameter or sp.anchor_diameter
            ds = lv.anchor_point_diameters if len(lv.anchor_point_diameters) == len(lv.anchor_points) else []
            pr = [(x, y, (ds[j] if ds else d0) / 2) for j, (x, y) in enumerate(lv.anchor_points)]
            for k in range(k0 + 1, k1 + 1):
                want.setdefault(round(k * lh, 3), []).extend(pr)
                n_planned += len(pr)
            below.setdefault(round(k0 * lh, 3), []).extend(pr)
            above.setdefault(round((k1 + 1) * lh, 3), []).extend(pr)
    off = (0.0, 0.0)
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("; extruder_offset = "):
                off = tuple(float(v) for v in line.split("=", 1)[1].split(",")[0].strip().lower().split("x"))
                break
    found, missing, worst = 0, [], math.inf
    cfound, cmissing, cdist, cwarn = 0, [], [], []
    bond_bad, bond_min = [], [math.inf, math.inf]
    n_bond = sum(len(v) for v in below.values()) + sum(len(v) for v in above.values())
    seen = set()
    zs = set(want) | set(cwant) | set(below) | set(above)
    for z, segs in _layers(path):
        zk = round(z, 3)
        if zk not in zs or zk in seen:
            continue
        seen.add(zk)
        t0 = [s for s in segs if s[0] == 0]
        if t0:
            idx, px, py, L, n = _sample(t0, 0.05)
            px, py = px + off[0], py + off[1]
            step = L[idx] / np.maximum(n[idx] - 1, 1)

        def mm_in(x, y, r):
            return float(step[(px - x) ** 2 + (py - y) ** 2 <= r * r].sum()) if t0 else 0.0
        for (x, y, r) in want.get(zk, []):
            mm = mm_in(x, y, r)
            worst = min(worst, mm)
            # a 0.9 mm anchor is one wall loop, 1.57-1.66 mm of centreline measured
            if mm >= min(ANCHOR_MIN_T0_MM, 0.45 * math.pi * 2 * r):
                found += 1
            else:
                missing.append([zk, round(x, 2), round(y, 2), round(mm, 2)])
        for (cx, cy, rect, tag) in cwant.get(zk, []):
            if t0:
                m = (((px - cx) ** 2 + (py - cy) ** 2 <= cmax * cmax) & (px >= rect[0]) & (px <= rect[2])
                     & (py >= rect[1]) & (py <= rect[3]))
                mm = float(step[m].sum())
            else:
                mm = 0.0
            if mm >= CORNER_MIN_T0_MM:
                w = step[m]
                d = math.hypot(float((px[m] * w).sum() / w.sum()) - cx, float((py[m] * w).sum() / w.sum()) - cy)
                cdist.append(d)
                cfound += 1
            elif not tag[2]:
                # the upper plate prints nothing within corner_anchor_max of this corner in its
                # first layer: no anchor can bond there (check 14 WARN), listed, not failed
                cwarn.append([zk, tag[0], tag[1], round(cx, 2), round(cy, 2), round(mm, 2)])
            else:
                cmissing.append([zk, tag[0], tag[1], round(cx, 2), round(cy, 2), round(mm, 2)])
        for j, (probes, need) in enumerate(((below, ANCHOR_BOND_BELOW_MM), (above, ANCHOR_BOND_ABOVE_MM))):
            for (x, y, r) in probes.get(zk, []):
                mm = mm_in(x, y, r)
                bond_min[j] = min(bond_min[j], mm)
                if mm < need * min(1.0, r / 0.8):
                    bond_bad.append(["below" if j == 0 else "above", zk, round(x, 2), round(y, 2), round(mm, 2)])
    missing += [[z, round(p[0], 2), round(p[1], 2), 0.0] for z in sorted(set(want) - seen) for p in want[z]]
    for z in sorted(set(cwant) - seen):
        for c in cwant[z]:
            (cmissing if c[3][2] else cwarn).append([z, c[3][0], c[3][1], round(c[0], 2), round(c[1], 2), 0.0])
    bond_bad += [["below", z, round(p[0], 2), round(p[1], 2), 0.0] for z in sorted(set(below) - seen) for p in below[z]]
    bond_bad += [["above", z, round(p[0], 2), round(p[1], 2), 0.0] for z in sorted(set(above) - seen) for p in above[z]]
    corners_ok = len(cmissing) == 0 and cfound + len(cwarn) == n_corner and all(d <= cmax for d in cdist)
    return {"planned": n_planned, "found": found, "missing": missing[:10], "n_missing": len(missing),
            "min_t0_mm": None if worst == math.inf else round(worst, 2), "min_required_mm": ANCHOR_MIN_T0_MM,
            "corners": {"probes": n_corner, "found": cfound, "n_missing": len(cmissing), "missing": cmissing[:10],
                        "max_corner_distance_mm": round(max(cdist), 3) if cdist else None,
                        "corner_anchor_max_mm": cmax, "ok": corners_ok,
                        # WARN: corners whose upper plate prints nothing near them (no bond possible)
                        "n_warn_upper_unprintable": len(cwarn),
                        "warn_upper_unprintable": sorted({(w[1], w[2], w[3], w[4]) for w in cwarn})[:40]},
            "bond": {"probes": n_bond, "n_bad": len(bond_bad), "bad": bond_bad[:10],
                     "min_below_mm": None if bond_min[0] == math.inf else round(bond_min[0], 2),
                     "min_above_mm": None if bond_min[1] == math.inf else round(bond_min[1], 2),
                     "required_below_mm": ANCHOR_BOND_BELOW_MM, "required_above_mm": ANCHOR_BOND_ABOVE_MM,
                     "ok": len(bond_bad) == 0},
            "ok": len(missing) == 0 and found == n_planned and corners_ok and len(bond_bad) == 0}


def verify_slice(plan: StackPlan, threemf, outdir, cli=BAMBU_CLI, tower_xy=None, expect_brim=True) -> dict:
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([cli, "--slice", "0", "--outputdir", str(outdir), str(threemf)],
                       capture_output=True, text=True)
    res = {"cli": cli, "returncode": r.returncode, "plates": [],
           "conflicts": [l.split("] ")[-1] for l in r.stdout.splitlines() + r.stderr.splitlines()
                         if "conflict" in l.lower()][:10]}
    lh = plan.stack_params.layer_height
    for pi, bpl in enumerate(plan.build_plates):
        g = outdir / f"plate_{pi + 1}.gcode"
        names = [st.name for st in bpl.stacks]
        if not g.exists():
            res["plates"].append({"build_plate": pi, "stacks": names, "gcode": None})
            continue
        sp_ = plan.stack_params
        a = analyse_gcode(g, sp_.keepouts)
        bands = []   # (z0, z1, tool) for every stack on the plate
        for st in bpl.stacks:
            for lv in st.levels:
                if lv.index > 0:
                    bands.append((lv.sep_z0, lv.sep_z1, 1))
                    if lv.anchors is not None and not lv.anchors.is_empty():
                        bands.append((lv.sep_z0, lv.sep_z1, 0))   # PLA anchors in the separator layers
                bands.append((lv.plate.z0, lv.plate.z1, 0))
        wrong, unknown, mixed, mixed_unplanned = [], [], [], []
        sep_layers = plate_layers = 0
        for z, tools in sorted(a["obj_tools"].items()):
            want = sorted({b[2] for b in bands if b[0] + 1e-6 < z <= b[1] + 1e-6})
            if len(tools) > 1:
                mixed.append(z)
                if want != [0, 1]:
                    mixed_unplanned.append(z)
            if not want:
                unknown.append(z)
                continue
            if tools != want:
                wrong.append({"z": z, "tools": tools, "expected": want})
            if 1 in want:
                sep_layers += 1
            else:
                plate_layers += 1
        expect_mixed = sum(1 for z in a["obj_tools"]
                           if sorted({b[2] for b in bands if b[0] + 1e-6 < z <= b[1] + 1e-6}) == [0, 1])
        tall = max(bpl.stacks, key=lambda st: st.n)
        sep_vol = sum(st.volumes.get("separators", 0.0) + st.volumes.get("props_petg", 0.0) for st in bpl.stacks)
        tb = a["tower_bbox"]
        t = bpl.tower
        tower_ok = None
        if t is not None and tb[0] < 1e8:
            k = t.keepout.bounds()
            c = plan.stack_params.tower_clearance if t.inside else 0.0
            tower_ok = (tb[0] >= k[0] + c - 1e-3 and tb[1] >= k[1] + c - 1e-3
                        and tb[2] <= k[2] - c + 1e-3 and tb[3] <= k[3] - c + 1e-3)
        elif bpl.swaps > 0:
            tower_ok = False   # filament swaps but no prime tower extrusion found
        eb = a["extrusion_bbox"]
        W, D = sp_.bed_size
        on_bed = eb[0] >= -1e-3 and eb[1] >= -1e-3 and eb[2] <= W + 1e-3 and eb[3] <= D + 1e-3
        # every printed (non-"Custom": purge line, wipes) extrusion keeps bed_margin - brim_width - 0.5
        # mm from the bed edge: the brim's outer line, BRIM_GAP (1 mm) inside the edge by plan, may
        # reach 0.5 mm further (line width, slicer rounding); 0 when that is negative
        edge_gap = float(min(eb[0], eb[1], W - eb[2], D - eb[3]))
        edge_min = max(0.0, sp_.bed_margin - (sp_.brim_width if expect_brim else 0.0) - 0.5)
        # brim: first layer only, PLA only (filament 1 = T0), never in the tower's keep-out
        first_z = min(a["obj_tools"]) if a["obj_tools"] else None
        brim_bad = sorted({f"z{z:g} T{tl}" for (z, tl) in a["brim_layers"] if z != first_z or tl != 0})
        brim_in_tower = 0
        if t is not None and a["brim_segments"]:
            k = t.keepout.bounds()
            bs = np.array(a["brim_segments"])
            for px, py in ((bs[:, 0], bs[:, 1]), (bs[:, 2], bs[:, 3]), ((bs[:, 0] + bs[:, 2]) / 2, (bs[:, 1] + bs[:, 3]) / 2)):
                brim_in_tower += int(((px > k[0]) & (px < k[2]) & (py > k[1]) & (py < k[3])).sum())
        want_brim = sp_.brim_width > 0 and expect_brim
        res["plates"].append({
            "build_plate": pi, "stacks": names, "gcode": str(g),
            "max_object_z": max(a["obj_tools"]) if a["obj_tools"] else None, "expected_height": bpl.height,
            "separator_layers_T1": sep_layers, "plate_layers_T0": plate_layers,
            "expected_separator_layers": sum(lv.separator_layers for lv in tall.levels[1:]),
            "expected_plate_layers": sum(lv.plate.z1_layers - lv.plate.z0_layers for lv in tall.levels),
            "layers_with_wrong_tool": wrong[:10], "n_wrong": len(wrong),
            "layers_with_mixed_tools": len(mixed), "expected_mixed_layers": expect_mixed,
            "mixed_layers_not_anchored": mixed_unplanned[:10],
            "layers_outside_bands": unknown[:10],
            "toolchanges": len(a["toolchanges"]), "expected_toolchanges": bpl.swaps,
            "tower_bbox_incl_brim": [round(v, 2) for v in tb],
            "tower_keepout": [round(v, 2) for v in t.keepout.bounds()] if t is not None else None,
            "tower_inside_cell": None if t is None else t.inside, "tower_host": None if t is None else t.host,
            "tower_within_keepout_minus_clearance": tower_ok,
            "extrusion_bbox": [round(v, 2) for v in eb], "extrusion_on_bed": on_bed,
            "extrusion_edge_gap_mm": round(edge_gap, 2), "extrusion_edge_gap_min_mm": edge_min,
            "brim_moves_by_layer_tool": {f"z{z:g} T{tl}": n for (z, tl), n in sorted(a["brim_layers"].items())},
            "brim_off_first_layer_or_tool": brim_bad, "brim_in_tower_keepout": brim_in_tower,
            "brim_present": bool(a["brim_layers"]) if want_brim else None,
            "keepout_zones": [list(z) for z in sp_.keepouts], "extrusions_in_keepout_zones": a["extrusions_in_zones"],
            "gcode_header": a["header"],
            # separators must be a solid film. Bambu labels 100 % infill "Sparse infill" too, so the
            # test is volumetric: PETG extruded into the object / separator model volume (>= 0.88;
            # measured on DoD: 0.91 standard / 0.92 lattice solid, 0.80 / 0.65 with 15 % sparse)
            "separator_features": a["features_by_tool"].get(1, {}),
            "separator_fill_ratio": (None if sep_vol <= 0 else   # plate without separators (1-plate stacks)
                                     round(a["object_filament_mm3"].get(1, 0.0) / sep_vol, 4)),
            "plate_features": a["features_by_tool"].get(0, {}),
            "bridges": bridge_summary(g, plan.stack_params.max_bridge),
            # separator on plate / plate on separator layers print onto a closed surface
            "interfaces": interface_support(g),
            # PLA anchors printed (T0) at every planned XY in every separator layer
            "anchors": anchor_gcode_check(g, bpl, plan.stack_params),
        })
    ok = res["returncode"] == 0 and all(
        p.get("gcode") and p["n_wrong"] == 0 and not p["mixed_layers_not_anchored"]
        and p["layers_with_mixed_tools"] == p["expected_mixed_layers"] and not p["layers_outside_bands"]
        and p["anchors"]["ok"]
        and p["toolchanges"] == p["expected_toolchanges"] and p["tower_within_keepout_minus_clearance"] is not False
        and p["extrusion_on_bed"] and p["extrusions_in_keepout_zones"] == 0
        and p["extrusion_edge_gap_mm"] >= p["extrusion_edge_gap_min_mm"] - 0.05
        and not p["brim_off_first_layer_or_tool"] and p["brim_in_tower_keepout"] == 0
        and p["brim_present"] is not False
        and (p.get("separator_fill_ratio") is None or p["separator_fill_ratio"] >= 0.88)
        and abs((p["max_object_z"] or 0) - p["expected_height"]) < lh / 2
        and p["bridges"]["ok"]   # no Bridge / floating-shell line > max_bridge without support below
        and p["interfaces"]["ok"]   # no extrusion of an interface layer > INTERFACE_TOL off the layer below
        for p in res["plates"])
    ok = ok and not res["conflicts"]   # Bambu's "gcode path conflicts" (tower / brim / object)
    res["overall"] = "PASS" if ok else "FAIL"
    return res


# ---------------------------------------------------------------------------- entry point
def custom_pieces(params: Params, spec: dict) -> list:
    """{"pieces": [{"segi": [ix, iy], "count": n, "connector": [N, E, S, W] (optional)}, ...]}
    -> [(SegmentDescriptor, n)] in the listed (bottom-to-top) order. Segments come from
    plan(params); "connector" overrides which sides count as joined (a side without a connector
    gets rounded outline corners), e.g. to make one padded piece fit every position."""
    import dataclasses
    from .planning import plan as _plan
    by_segi = {tuple(d.segi): d for d in _plan(params.replace(stacked_print=False))}
    out = []
    for pc in spec["pieces"]:
        key = tuple(pc["segi"])
        if key not in by_segi:
            raise ValueError(f"segment {list(key)} is not in the plan ({sorted(by_segi)})")
        d = by_segi[key]
        if "connector" in pc:
            d = dataclasses.replace(d, connector=tuple(bool(v) for v in pc["connector"]))
        out.append((d, int(pc["count"])))
    return out


def job_param_defaults(params: dict) -> dict:
    """Stacking-job defaults that differ from upstream: segment_strategy="max" jobs remove the
    bottom lip unless the config says otherwise (-21.7 g, -1.9 h on DoD; band, play and capture
    unchanged, docs/material-analysis.md). Upstream-strategy jobs keep upstream defaults."""
    out = dict(params)
    if out.get("segment_strategy") == "max" and "remove_bottom_lip" not in out:
        out["remove_bottom_lip"] = True
    return out


# ---------------------------------------------------------------------------- entry point
def run_job(cfg: dict, base_dir=".", do_slice=None) -> dict:
    name = cfg.get("name", "stack")
    out = Path(base_dir) / cfg.get("out_dir", "out")
    out.mkdir(parents=True, exist_ok=True)
    pdict = dict(cfg.get("params", {}))
    sd = dict(cfg.get("stack", {}))
    if "printer" in cfg:            # gridflock.printers id: bed, height, keep-outs, presets
        sd.setdefault("printer", cfg["printer"])
    if "printer" in sd and "bed_size" not in pdict:
        from .printers import get_printer
        pdict["bed_size"] = list(get_printer(sd["printer"]).bed_size)
    params = Params.from_dict(job_param_defaults(pdict))
    if "sets" in cfg:
        sd["sets"] = cfg["sets"]
    sp = StackParams.from_dict(sd)
    if "custom_stack" in cfg:
        plan = plan_custom_stack(custom_pieces(params, cfg["custom_stack"]), params, sp, name=name)
    else:
        plan = plan_stacks(params, sp)
    report = check_plan(plan, full=True)
    report["plan"] = plan.summary()
    report["config"] = cfg

    path3mf = out / f"{name}.3mf"
    written = export_plan(plan, path3mf, cfg.get("export"))
    stl_dir = out / f"{name}-stl"
    stls = []
    for o in written["objects"]:
        stls += [str(p) for p in ex.write_part_stls(stl_dir, o)]
    report["outputs"] = {"3mf": str(path3mf), "stls": stls,
                         "prime_tower_xy": [None if t is None else [round(v, 4) for v in t] for t in written["tower_xy"]],
                         "prime_tower_width": sp.tower_width, "prime_tower_brim_width": sp.tower_brim}
    if do_slice if do_slice is not None else cfg.get("slice", False):
        osets = (cfg.get("export") or {}).get("object_settings")
        sl = verify_slice(plan, path3mf, out / f"{name}-slice",
                          expect_brim=osets is None or osets.get("brim_type", "no_brim") != "no_brim")
        (out / f"{name}-slice.json").write_text(json.dumps(sl, indent=1, default=str))
        report["slice"] = {"overall": sl["overall"], "file": str(out / f"{name}-slice.json")}
    (out / f"{name}-checks.json").write_text(json.dumps(report, indent=1, default=str))
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gridflock-stack", description=__doc__.split("\n\n")[0])
    ap.add_argument("config", help="job JSON")
    ap.add_argument("--slice", action="store_true", help="slice with the Bambu Studio CLI and verify the G-code")
    ap.add_argument("--out-dir", help="override out_dir")
    a = ap.parse_args(argv)
    cfg = json.loads(Path(a.config).read_text())
    if a.out_dir:
        cfg["out_dir"] = a.out_dir
    rep = run_job(cfg, do_slice=a.slice or None)
    print(f"{cfg.get('name', 'stack')}: checks {rep['overall']}"
          + (" (with warnings)" if rep.get("with_warnings") else "")
          + (f", slice {rep['slice']['overall']}" if "slice" in rep else ""))
    for b in rep["plan"]["build_plates"]:
        print(f"  build plate {b['index'] + 1}: {b['height']} mm, {b['swaps']} swaps, tower {b['tower']}")
        for s in b["stacks"]:
            st = next(x for x in rep["plan"]["stacks"] if x["name"] == s["name"])
            print(f"    {s['name']} at {s['position']} rot {s['rotation']}: {st['plates']} plates, "
                  f"{st['height']} mm, PLA {st['grams']['pla']} g, PETG {st['grams']['petg']} g")
    print(f"  -> {rep['outputs']['3mf']}")
    return 0 if rep["overall"] == "PASS" and rep.get("slice", {}).get("overall", "PASS") == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
