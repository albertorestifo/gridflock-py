"""Slice jobs with candidate plate print profiles and measure unsupported bridge lines.

    uv run python analysis/bridges/variants.py JOB VARIANT [VARIANT ...] [--small]

JOB: dod | adhoc | lattice | hollow (jobs/*.json); --small slices a reduced copy (1 set / 1 piece
each) for fast screening. VARIANT: a key of PROFILES below (per-part settings of the "plates" part,
applied on top of the process defaults). Every run: plan -> 3MF -> Bambu CLI slice ->
job.verify_slice (with the bridge gate) -> results/<job>[-small]-<variant>.json.
"""
from __future__ import annotations

import copy
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

from gridflock import job  # noqa: E402

JOBS = {"dod": "dod.json", "adhoc": "adhoc-480x504-rest.json", "lattice": "dod-lattice.json",
        "hollow": "dod-hollow.json", "lw400": "../analysis/bridges/lw-400x250x2.json",
        "lw520": "../analysis/bridges/lw-520x480x2.json", "lw150": "../analysis/bridges/lw-150x150x1.json"}

OLD_LEAN = {"sparse_infill_density": "0%", "top_shell_layers": 3, "top_shell_thickness": 0,
            "ensure_vertical_shell_thickness": "disabled"}
PROFILES = {
    "slicer": {},
    "old_lean": OLD_LEAN,
    # one lean setting at a time (rest = process defaults)
    "inf0": {"sparse_infill_density": "0%"},
    "top3": {"top_shell_layers": 3, "top_shell_thickness": 0},
    "evs_off": {"ensure_vertical_shell_thickness": "disabled"},
    # old lean with one setting reverted
    "lean_evs_on": {**OLD_LEAN, "ensure_vertical_shell_thickness": "enabled"},
    "lean_inf15": {**OLD_LEAN, "sparse_infill_density": "15%"},
    # candidates
    "lean_ba45": {**OLD_LEAN, "bridge_angle": 45},
    "slicer_ba45": {"bridge_angle": 45},
    "slicer_ibst0": {"internal_bridge_support_thickness": 0},
    "lean_ibst0": {**OLD_LEAN, "internal_bridge_support_thickness": 0},
    "lean_inf5": {**OLD_LEAN, "sparse_infill_density": "5%"},
    "lean_inf10": {**OLD_LEAN, "sparse_infill_density": "10%"},
    "lean_w3": {**OLD_LEAN, "wall_loops": 3},
    "lean_w4": {**OLD_LEAN, "wall_loops": 4},
    "lean_inf20": {**OLD_LEAN, "sparse_infill_density": "20%"},
    "lean_inf25": {**OLD_LEAN, "sparse_infill_density": "25%"},
    "lean_light15": {**OLD_LEAN, "sparse_infill_density": "15%", "sparse_infill_pattern": "lightning"},
    "lean_light25": {**OLD_LEAN, "sparse_infill_density": "25%", "sparse_infill_pattern": "lightning"},
    "lean_tri15": {**OLD_LEAN, "sparse_infill_density": "15%", "sparse_infill_pattern": "triangles"},
    "lean_gyr15": {**OLD_LEAN, "sparse_infill_density": "15%", "sparse_infill_pattern": "gyroid"},
    "lean_honey15": {**OLD_LEAN, "sparse_infill_density": "15%", "sparse_infill_pattern": "honeycomb"},
    "lean_cubic15": {**OLD_LEAN, "sparse_infill_density": "15%", "sparse_infill_pattern": "cubic"},
    "lean_cross15": {**OLD_LEAN, "sparse_infill_density": "15%", "sparse_infill_pattern": "crosshatch"},
    "lean_inf17": {**OLD_LEAN, "sparse_infill_density": "17%"},
    "lean_cross8": {**OLD_LEAN, "sparse_infill_density": "8%", "sparse_infill_pattern": "crosshatch"},
    "lean_cross10": {**OLD_LEAN, "sparse_infill_density": "10%", "sparse_infill_pattern": "crosshatch"},
    "lean_cross12": {**OLD_LEAN, "sparse_infill_density": "12%", "sparse_infill_pattern": "crosshatch"},
    "lean_honey10": {**OLD_LEAN, "sparse_infill_density": "10%", "sparse_infill_pattern": "honeycomb"},
    "cross12_ba45": {**OLD_LEAN, "sparse_infill_density": "12%", "sparse_infill_pattern": "crosshatch", "bridge_angle": 45},
    "cross12_ba90": {**OLD_LEAN, "sparse_infill_density": "12%", "sparse_infill_pattern": "crosshatch", "bridge_angle": 90},
    "c12_evs": {**OLD_LEAN, "sparse_infill_density": "12%", "sparse_infill_pattern": "crosshatch",
                "ensure_vertical_shell_thickness": "enabled"},
    "c12_evsp": {**OLD_LEAN, "sparse_infill_density": "12%", "sparse_infill_pattern": "crosshatch",
                 "ensure_vertical_shell_thickness": "partial"},
    "c12_w3": {**OLD_LEAN, "sparse_infill_density": "12%", "sparse_infill_pattern": "crosshatch", "wall_loops": 3},
    "c12_arachne": {**OLD_LEAN, "sparse_infill_density": "12%", "sparse_infill_pattern": "crosshatch",
                    "wall_generator": "arachne"},
    "c12_minarea": {**OLD_LEAN, "sparse_infill_density": "12%", "sparse_infill_pattern": "crosshatch",
                    "minimum_sparse_infill_area": 300},
    "lat_solid": {**OLD_LEAN, "sparse_infill_density": "100%"},
    "lat_c25": {**OLD_LEAN, "sparse_infill_density": "25%", "sparse_infill_pattern": "crosshatch"},
    "lat_g30": {**OLD_LEAN, "sparse_infill_density": "30%"},
    "lat_c20_w3": {**OLD_LEAN, "sparse_infill_density": "20%", "sparse_infill_pattern": "crosshatch", "wall_loops": 3},
    "solid": {"sparse_infill_density": "100%", "top_shell_layers": 3, "top_shell_thickness": 0},
}


def small_cfg(cfg):
    cfg = copy.deepcopy(cfg)
    if "custom_stack" in cfg:
        for p in cfg["custom_stack"]["pieces"]:
            p["count"] = 1
    else:
        cfg["sets"] = 1
    return cfg


def run(jobkey, variant, small=False, profile=None):
    cfg = json.loads((ROOT / "jobs" / JOBS[jobkey]).read_text())
    if small:
        cfg = small_cfg(cfg)
    tag = f"{jobkey}{'-small' if small else ''}-{variant}"
    if variant != "lean":   # "lean" = the shipped default (job.plate_settings, incl. the lattice extra)
        job.PLATE_PROFILES[variant] = PROFILES[variant] if profile is None else profile
    cfg["name"] = tag
    cfg["out_dir"] = str(HERE / "runs")
    cfg.setdefault("stack", {})["plate_print_profile"] = variant
    t = time.time()
    rep = job.run_job(cfg, do_slice=True)
    sl = json.loads(Path(rep["slice"]["file"]).read_text())
    out = {"job": jobkey, "small": small, "variant": variant, "profile": job.PLATE_PROFILES[variant],
           "overall": sl["overall"], "seconds": round(time.time() - t), "plates": []}
    for p in sl["plates"]:
        h = p["gcode_header"]
        g = [float(v) for v in h.get("total filament weight [g]", "0,0").split(",")]
        out["plates"].append({"grams_pla": g[0], "grams_petg": g[1] if len(g) > 1 else 0.0,
                              "time": h.get("model printing time"), "bridges": p.get("bridges")})
    (HERE / "results" / f"{tag}.json").write_text(json.dumps(out, indent=1))
    b = out["plates"][0]["bridges"] or {}
    print(tag, out["overall"], out["plates"][0]["grams_pla"], out["plates"][0]["grams_petg"],
          out["plates"][0]["time"], b.get("ok"), flush=True)
    for f in Path(rep["slice"]["file"]).with_suffix("").glob("*.gcode"):
        pass
    return out


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    small = "--small" in sys.argv
    for v in args[1:]:
        run(args[0], v, small)
