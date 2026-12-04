"""Stacked-print job: JSON config -> Bambu 3MF + STLs + checks (+ optional slice verification).

    uv run gridflock-stack job.json [--slice]
    uv run python -m gridflock.job job.json [--slice]

Config (JSON):
    {
      "name": "dod",                       # output base name
      "out_dir": "out",                    # relative to the current directory
      "params": {...},                     # gridflock Params (upstream names + port additions)
      "sets": 6,                           # copies of the whole plate (e.g. drawers)
      "stack": {...},                      # StackParams overrides (layer_height, separator_layers, ...)
      "export": {                          # optional write_bambu_3mf options
        "printer": "...", "process": "...", "filaments": [...], "colors": [...],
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
# Plates cover (nearly) the whole bed: a brim would leave it. Lands-only bed contact is a [verify].
DEFAULT_OBJECT_SETTINGS = {"brim_type": "no_brim"}


# Per-part slicer settings (verified by slicing the DoD job, docs/material-analysis.md).
# Separators: Bambu treats the faces shared with the plates as internal and would fill the separator
# with 15 % sparse infill; it must be a solid PETG film.
SEPARATOR_SETTINGS = {"sparse_infill_density": "100%"}
# Plates "lean": no sparse infill, 3 top layers, no ensure-vertical-shell (-167 g PLA, -4.9 h on DoD;
# walls unchanged; top skin bridges <= 5.9 mm at the 4-way nodes without the lip).
PLATE_PROFILES = {
    "lean": {"sparse_infill_density": "0%", "top_shell_layers": 3, "top_shell_thickness": 0,
             "ensure_vertical_shell_thickness": "disabled"},
    "slicer": {},
}


def _part(name, man, filament, settings=None):
    v, f = mesh_arrays(man)
    return ex.Part(name, v, f, filament, dict(settings) if settings else None)


def stack_objects(plan: StackPlan, object_settings=None) -> list:
    objs = []
    prof = plan.stack_params.plate_print_profile
    if prof not in PLATE_PROFILES:
        raise ValueError(f"plate_print_profile must be one of {sorted(PLATE_PROFILES)}, not {prof!r}")
    for st in plan.stacks:
        parts = [_part("plates", st.part("plates"), 1, PLATE_PROFILES[prof])]
        sep = st.part("separator")
        if sep is not None:
            parts.append(_part("separators", sep, 2, SEPARATOR_SETTINGS))
        props = st.part("props")
        if props is not None:
            parts.append(_part("props", props, 1))
        objs.append(ex.StackObject(st.name, parts, settings=dict(object_settings or DEFAULT_OBJECT_SETTINGS),
                                   absolute_xy=True))  # vertices are bed coordinates of its build plate
    return objs


def export_plan(plan: StackPlan, path, export: dict | None = None) -> dict:
    """Write the Bambu project. Returns what was written (tower positions per plate etc.)."""
    export = dict(export or {})
    sp = plan.stack_params
    objs = stack_objects(plan, export.get("object_settings"))
    by_name = {st.name: o for st, o in zip(plan.stacks, objs)}
    plates = [[by_name[st.name] for st in bpl.stacks] for bpl in plan.build_plates]
    # one prime tower per build plate; objects keep their bed xy (absolute_xy), so the tower
    # corner is used as planned
    towers = [None if bpl.tower is None else tuple(bpl.tower.corner) for bpl in plan.build_plates]
    kw = {}
    for k_src, k_dst in (("printer", "printer"), ("process", "process"), ("extra_settings", "extra_settings"),
                         ("filament_settings", "filament_settings")):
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
def analyse_gcode(path) -> dict:
    """Per Z: tools that extrude object features; prime tower extent; tool changes."""
    tool, z, feat = None, 0.0, None
    x = y = None
    obj_tools = defaultdict(set)
    feat_by_tool = defaultdict(lambda: defaultdict(int))   # tool -> feature -> extrusion moves
    e_by_tool = defaultdict(float)                          # tool -> filament mm into object features (M83)
    tower = [1e9, 1e9, -1e9, -1e9]
    toolchanges = []
    header = {}
    for line in open(path, encoding="utf-8", errors="replace"):
        s = line.strip()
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
            if t < 1000:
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
    return {"obj_tools": {k: sorted(v) for k, v in obj_tools.items()}, "tower_bbox": tower,
            "features_by_tool": {t: dict(f) for t, f in feat_by_tool.items()},
            "object_filament_mm3": {t: e * math.pi * 0.875 ** 2 for t, e in e_by_tool.items()},
            "toolchanges": toolchanges, "header": header}


def verify_slice(plan: StackPlan, threemf, outdir, cli=BAMBU_CLI, tower_xy=None) -> dict:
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
        a = analyse_gcode(g)
        bands = []   # (z0, z1, tool) for every stack on the plate
        for st in bpl.stacks:
            for lv in st.levels:
                if lv.index > 0:
                    bands.append((lv.sep_z0, lv.sep_z1, 1))
                bands.append((lv.plate.z0, lv.plate.z1, 0))
        wrong, unknown, mixed = [], [], []
        sep_layers = plate_layers = 0
        for z, tools in sorted(a["obj_tools"].items()):
            if len(tools) > 1:
                mixed.append(z)
            want = sorted({b[2] for b in bands if b[0] + 1e-6 < z <= b[1] + 1e-6})
            if not want:
                unknown.append(z)
                continue
            if tools != want:
                wrong.append({"z": z, "tools": tools, "expected": want})
            if want == [1]:
                sep_layers += 1
            else:
                plate_layers += 1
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
        res["plates"].append({
            "build_plate": pi, "stacks": names, "gcode": str(g),
            "max_object_z": max(a["obj_tools"]) if a["obj_tools"] else None, "expected_height": bpl.height,
            "separator_layers_T1": sep_layers, "plate_layers_T0": plate_layers,
            "expected_separator_layers": sum(lv.separator_layers for lv in tall.levels[1:]),
            "expected_plate_layers": sum(lv.plate.z1_layers - lv.plate.z0_layers for lv in tall.levels),
            "layers_with_wrong_tool": wrong[:10], "n_wrong": len(wrong), "layers_with_mixed_tools": mixed[:10],
            "layers_outside_bands": unknown[:10],
            "toolchanges": len(a["toolchanges"]), "expected_toolchanges": bpl.swaps,
            "tower_bbox_incl_brim": [round(v, 2) for v in tb],
            "tower_keepout": [round(v, 2) for v in t.keepout.bounds()] if t is not None else None,
            "tower_inside_cell": None if t is None else t.inside, "tower_host": None if t is None else t.host,
            "tower_within_keepout_minus_clearance": tower_ok,
            "gcode_header": a["header"],
            # separators must be a solid film. Bambu labels 100 % infill "Sparse infill" too, so the
            # test is volumetric: PETG extruded into the object / separator model volume (>= 0.88;
            # measured on DoD: 0.91 standard / 0.92 lattice solid, 0.80 / 0.65 with 15 % sparse)
            "separator_features": a["features_by_tool"].get(1, {}),
            "separator_fill_ratio": (None if sep_vol <= 0 else   # plate without separators (1-plate stacks)
                                     round(a["object_filament_mm3"].get(1, 0.0) / sep_vol, 4)),
            "plate_features": a["features_by_tool"].get(0, {}),
        })
    ok = res["returncode"] == 0 and all(
        p.get("gcode") and p["n_wrong"] == 0 and not p["layers_with_mixed_tools"] and not p["layers_outside_bands"]
        and p["toolchanges"] == p["expected_toolchanges"] and p["tower_within_keepout_minus_clearance"] is not False
        and (p.get("separator_fill_ratio") is None or p["separator_fill_ratio"] >= 0.88)
        and abs((p["max_object_z"] or 0) - p["expected_height"]) < lh / 2
        for p in res["plates"])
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
    params = Params.from_dict(job_param_defaults(cfg.get("params", {})))
    sd = dict(cfg.get("stack", {}))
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
        sl = verify_slice(plan, path3mf, out / f"{name}-slice")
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
