"""Build, export and slice material-saving variants of the DoD job; record Bambu's grams/time.

    uv run python analysis/material/variants.py NAME [NAME ...]     # run selected variants
    uv run python analysis/material/variants.py --list

Uses a frozen copy of the package (analysis/material/snap/gridflock, copied 2026-12-04) so the
results do not move while src/gridflock/stacking.py is being edited. Nothing under src/ is touched.
Every variant: plan_stacks -> check_plan(full) -> Bambu 3MF (per-part settings applied) ->
Bambu Studio CLI slice -> job.verify_slice (tool bands, swaps, tower) -> gcode_breakdown.
Results: analysis/material/results/<name>.json (+ variants/<name>/ with 3MF and G-code).
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "snap"))
sys.path.insert(0, str(HERE))

from gridflock import export3mf as ex  # noqa: E402
from gridflock.job import stack_objects, verify_slice  # noqa: E402
from gridflock.params import Params  # noqa: E402
from gridflock.stack_checks import check_plan  # noqa: E402
from gridflock.stacking import StackParams, plan_stacks  # noqa: E402

import gcode_breakdown as gb  # noqa: E402

DOD = {"plate_size": [280, 504], "bed_size": [256, 256], "connector_intersection_puzzle": False,
       "numbering": False, "segment_strategy": "max"}
LAT = {**DOD, "lightweight_style": 1}

# Plate slicer settings that drop sparse infill / thin skins (per part "plates").
LEAN_PLATES = {"sparse_infill_density": "0%", "top_shell_layers": 3, "top_shell_thickness": 0}
LEAN_EVS = {**LEAN_PLATES, "ensure_vertical_shell_thickness": "disabled"}

# name: (params, stack overrides, export dict, per-part settings {part name: {...}})
V = {
    # ---- baselines (same as jobs/dod.json, jobs/dod-lattice.json)
    "std": (DOD, {}, {}, {}),
    "lat": (LAT, {}, {}, {}),
    # ---- slicer settings, standard plates
    "std_inf0": (DOD, {}, {}, {"plates": {"sparse_infill_density": "0%"}}),
    "std_top3": (DOD, {}, {}, {"plates": {"top_shell_layers": 3, "top_shell_thickness": 0}}),
    "std_evs_off": (DOD, {}, {}, {"plates": {"ensure_vertical_shell_thickness": "disabled"}}),
    "std_lean": (DOD, {}, {}, {"plates": LEAN_PLATES}),
    "std_lean_evs": (DOD, {}, {}, {"plates": {**LEAN_PLATES, "ensure_vertical_shell_thickness": "disabled"}}),
    "std_wall1": (DOD, {}, {}, {"plates": {"wall_loops": 1}}),
    # ---- tower / purge (global)
    "std_tower18": (DOD, {"tower_width": 18}, {}, {}),
    "std_notower": (DOD, {}, {"extra_settings": {"enable_prime_tower": False}}, {}),
    "std_flush_lo": (DOD, {}, {"flush_volumes": {"1,2": 150, "2,1": 400}}, {}),
    # ---- separators
    "std_sep2": (DOD, {"separator_layers": 2, "separator_layers_bridge": 2}, {}, {}),
    "std_margin02": (DOD, {"separator_margin": 0.2}, {}, {}),
    # ---- geometry, standard family
    "std_nolip": ({**DOD, "remove_bottom_lip": True}, {}, {}, {}),
    "std_top35": ({**DOD, "plate_top": 3.5}, {}, {}, {}),
    "std_top30": ({**DOD, "plate_top": 3.0}, {}, {}, {}),
    "lowpro": ({**DOD, "plate_top": 3.0, "remove_bottom_lip": True, "open_frame_padding": True}, {}, {}, {}),
    # ---- lattice tuning
    "lat_rib08": ({**LAT, "lattice_rib": 0.84}, {}, {}, {}),
    "lat_post10": ({**LAT, "lattice_post": 10}, {}, {}, {}),
    "lat_rim2": ({**LAT, "lattice_rim": 2}, {}, {}, {}),
    "lat_top28": ({**LAT, "plate_top": 2.8}, {}, {}, {}),
    "lat_inf0": (LAT, {}, {}, {"plates": {"sparse_infill_density": "0%"}}),
    "lat_sep2": (LAT, {"separator_layers": 2, "separator_layers_bridge": 2}, {}, {}),
    # ---- round 2: tower size, separator solidity, combined sets
    "std_tower22": (DOD, {"tower_width": 22}, {}, {}),
    "lat_sepsolid": (LAT, {}, {}, {"separators": {"sparse_infill_density": "100%"}}),
    "lat_lean": (LAT, {}, {}, {"plates": LEAN_EVS}),
    "default_std": ({**DOD, "remove_bottom_lip": True}, {}, {}, {"plates": LEAN_EVS}),
    "default_lat": ({**LAT, "lattice_rib": 0.84}, {}, {}, {"plates": LEAN_EVS}),
    "aggr_lat": ({**LAT, "lattice_rib": 0.84},
                 {"separator_layers": 2, "separator_layers_bridge": 2, "separator_margin": 0.2},
                 {"flush_volumes": {"1,2": 150, "2,1": 450}}, {"plates": LEAN_EVS}),
    "aggr_lat_notower": ({**LAT, "lattice_rib": 0.84},
                         {"separator_layers": 2, "separator_layers_bridge": 2, "separator_margin": 0.2},
                         {"flush_volumes": {"1,2": 150, "2,1": 450}, "extra_settings": {"enable_prime_tower": False}},
                         {"plates": LEAN_EVS}),
    "aggr_std": ({**DOD, "remove_bottom_lip": True},
                 {"separator_layers": 2, "separator_layers_bridge": 2, "separator_margin": 0.2},
                 {"flush_volumes": {"1,2": 150, "2,1": 450}}, {"plates": LEAN_EVS}),
}
SEP_SOLID = {"separators": {"sparse_infill_density": "100%"}}
for _n in ("default_std", "default_lat", "aggr_lat", "aggr_std"):
    _p, _s, _e, _ps = V[_n]
    V[_n + "_solidsep"] = (_p, _s, _e, {**_ps, **SEP_SOLID})


def export(plan, path, export_cfg, part_settings):
    export_cfg = dict(export_cfg)
    sp = plan.stack_params
    objs = stack_objects(plan, export_cfg.get("object_settings"))
    for o in objs:
        for part in o.parts:
            if part.name in part_settings:
                part.settings = dict(part_settings[part.name])
    by_name = {st.name: o for st, o in zip(plan.stacks, objs)}
    plates = [[by_name[st.name] for st in bpl.stacks] for bpl in plan.build_plates]
    towers = [None if bpl.tower is None else tuple(bpl.tower.corner) for bpl in plan.build_plates]
    kw = {}
    if "extra_settings" in export_cfg:
        kw["extra_settings"] = export_cfg["extra_settings"]
    if "flush_volumes" in export_cfg:
        kw["flush_volumes"] = {tuple(int(x) for x in k.split(",")): v for k, v in export_cfg["flush_volumes"].items()}
    ex.write_bambu_3mf(path, plates, layer_height=sp.layer_height,
                       plate_names=["+".join(st.name for st in bpl.stacks) for bpl in plan.build_plates],
                       prime_tower_xy=towers, prime_tower_width=sp.tower_width,
                       prime_tower_brim_width=sp.tower_brim, **kw)


_PLANS = {}


def get_plan(params, stack):
    key = json.dumps([params, stack], sort_keys=True)
    if key not in _PLANS:
        sd = {"sets": 6, **stack}
        _PLANS[key] = plan_stacks(Params.from_dict(params), StackParams.from_dict(sd))
    return _PLANS[key]


def run(name):
    params, stack, export_cfg, part_settings = V[name]
    out = HERE / "variants" / name
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    plan = get_plan(params, stack)
    t_plan = time.time() - t0
    chk = check_plan(plan, full=True)
    summ = plan.summary()
    path = out / f"{name}.3mf"
    export(plan, path, export_cfg, part_settings)
    t1 = time.time()
    sl = verify_slice(plan, path, out)
    t_slice = time.time() - t1
    br = gb.summarize(out) if sl["returncode"] == 0 else None
    if sl["returncode"] != 0:
        raise RuntimeError(json.loads((out / "result.json").read_text()).get("error_string", "slice failed"))
    res = {
        "name": name, "params": params, "stack": stack, "export": export_cfg, "part_settings": part_settings,
        "checks": chk["overall"], "check_warnings": chk.get("with_warnings"),
        "slice_verify": sl["overall"],
        "slice_issues": [{k: p[k] for k in ("n_wrong", "layers_with_mixed_tools", "layers_outside_bands",
                                                "toolchanges", "expected_toolchanges", "max_object_z",
                                                "expected_height", "tower_within_keepout_minus_clearance")}
                         for p in sl["plates"]],
        "plan": {"plate_height": summ["plate_height"], "tip_slice": summ["tip_slice"],
                 "build_plates": len(summ["build_plates"]),
                 "heights": [b["height"] for b in summ["build_plates"]],
                 "swaps": [b["swaps"] for b in summ["build_plates"]],
                 "solid_g": {s["name"]: s["grams"] for s in summ["stacks"]},
                 "solid_mm3": {s["name"]: s["volumes_mm3"] for s in summ["stacks"]}},
        "slice": br, "t_plan_s": round(t_plan, 1), "t_slice_s": round(t_slice, 1),
    }
    # keep disk use down: drop the G-code once analysed
    for g in ([] if os.environ.get("KEEP_GCODE") else out.glob("plate_*.gcode")):
        g.unlink()
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / f"{name}.json").write_text(json.dumps(res, indent=1, default=str))
    s = br or {}
    print(f"{name:14s} checks {res['checks']:4s} slice {res['slice_verify']:4s} "
          f"PLA {s.get('pla_total_g')} (model {s.get('pla_model_g')}) PETG {s.get('petg_total_g')} "
          f"(model {s.get('petg_model_g')}) time {s.get('time_h')} h  H {res['plan']['heights']} "
          f"[plan {t_plan:.0f}s slice {t_slice:.0f}s]", flush=True)
    return res


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a or a == ["--list"]:
        print("\n".join(V))
        sys.exit(0)
    for n in a:
        try:
            run(n)
        except Exception as e:  # keep going: report the failure in the results
            print(f"{n}: ERROR {type(e).__name__}: {e}", flush=True)
            (HERE / "results").mkdir(exist_ok=True)
            (HERE / "results" / f"{n}.json").write_text(json.dumps({"name": n, "error": f"{type(e).__name__}: {e}"}))
