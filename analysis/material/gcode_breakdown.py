"""Material breakdown of a Bambu Studio G-code file: grams per tool x feature, flush, tower split.

    uv run python analysis/material/gcode_breakdown.py out/dod-slice [--json out.json]

Reads <dir>/plate_*.gcode and <dir>/result.json (Bambu's own totals and feature times).
Extrusion is relative (M83). Flush is not G-code extrusion on the P2S: it is the firmware
M620.10 ... L<flush_length mm> of the *new* filament, parsed from the toolchange block.
Masses use the slicer's own densities and 1.75 mm filament (as in Bambu's totals).
"""
from __future__ import annotations

import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path

AREA = math.pi * (1.75 / 2) ** 2


def parse(path: Path) -> dict:
    dens = [1.24, 1.27]
    tool = 0
    feat = "?"
    z = 0.0
    ext = defaultdict(float)                 # (tool, feature) -> mm filament
    tower_layers = defaultdict(float)        # z -> mm filament on the tower
    tc_layers = set()
    flush = defaultdict(float)               # tool -> mm filament
    pending_flush = None
    n_tc = 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith(";"):
                s = line.strip()
                if s.startswith("; filament_density:"):
                    dens = [float(v) for v in s.split(":")[1].split(",")]
                elif s.startswith("; Z_HEIGHT:"):
                    z = round(float(s.split(":")[1]), 3)
                elif s.startswith("; FEATURE:"):
                    feat = s.split(":", 1)[1].strip()
                elif s.startswith("; CP TOOLCHANGE START"):
                    tc_layers.add(z)
                continue
            if line.startswith("M620.10 A1") and " L" in line:
                pending_flush = float(re.search(r" L([\d.]+)", line).group(1))
                continue
            if line[0] == "T" and line[1].isdigit():
                t = int(line[1:].split()[0])
                if t < 255:
                    if t != tool:
                        n_tc += 1
                    tool = t
                    if pending_flush is not None:
                        flush[t] += pending_flush
                        pending_flush = None
                continue
            if line.startswith(("G1 ", "G2 ", "G3 ")) and "E" in line:
                code = line.split(";")[0]
                m = re.search(r"E(-?[\d.]+)", code)
                if not m:
                    continue
                e = float(m.group(1))
                # moves with xy are extrusions; pure-E moves are retract/deretract: skip both signs
                if e <= 0 or not re.search(r"[XYIJ]-?[\d.]", code):
                    continue
                ext[(tool, feat)] += e
                if feat in ("Prime tower", "Wipe tower"):
                    tower_layers[z] += e
    g = lambda t, mm: mm * AREA * dens[t] / 1000.0
    out = {"density": dens, "toolchanges": n_tc, "features": {}, "flush_g": {}, "tower": {}}
    for (t, f), mm in sorted(ext.items()):
        out["features"].setdefault(f, {})[f"T{t}"] = round(g(t, mm), 2)
    for t, mm in flush.items():
        out["flush_g"][f"T{t}"] = round(g(t, mm), 2)
    tc = sum(v for k, v in tower_layers.items() if k in tc_layers)
    sp = sum(v for k, v in tower_layers.items() if k not in tc_layers)
    out["tower"] = {"layers": len(tower_layers), "toolchange_layers": len(tc_layers & set(tower_layers)),
                    "g_on_toolchange_layers": round(g(0, tc), 2), "g_on_sparse_layers": round(g(0, sp), 2)}
    return out


def summarize(d: Path) -> dict:
    res = json.loads((d / "result.json").read_text())
    pl = res["sliced_plates"][0]
    gc = parse(sorted(d.glob("plate_*.gcode"))[0])
    fil = {f["id"]: f for f in pl["filaments"]}
    feats = gc["features"]
    tower = {k: v for k, v in feats.get("Prime tower", {}).items()}
    obj_pla = sum(v.get("T0", 0) for f, v in feats.items() if f not in ("Prime tower", "Custom"))
    obj_petg = sum(v.get("T1", 0) for f, v in feats.items() if f not in ("Prime tower", "Custom"))
    t = pl["feature_type_times"]
    return {
        "dir": str(d),
        "time_h": round(pl["total_predication"] / 3600, 2),
        "pla_total_g": round(fil[1]["total_used_g"], 1), "petg_total_g": round(fil[2]["total_used_g"], 1),
        "pla_model_g": round(fil[1]["main_used_g"], 1), "petg_model_g": round(fil[2]["main_used_g"], 1),
        "swaps": pl["filament_change_times"],
        "gcode_object_g": {"pla": round(obj_pla, 1), "petg": round(obj_petg, 1)},
        "tower_g": tower, "flush_g": gc["flush_g"], "tower_layers": gc["tower"],
        "features_g": feats,
        "feature_time_h": {k: round(v / 3600, 2) for k, v in sorted(t.items(), key=lambda kv: -kv[1])},
        "settings": {k: res.get(k) for k in ("sparse_infill_density", "wall_loops")},
    }


if __name__ == "__main__":
    args = sys.argv[1:]
    js = None
    if "--json" in args:
        i = args.index("--json")
        js = args[i + 1]
        args = args[:i] + args[i + 2:]
    allres = [summarize(Path(a)) for a in args]
    txt = json.dumps(allres if len(allres) > 1 else allres[0], indent=1)
    if js:
        Path(js).write_text(txt)
    print(txt)
