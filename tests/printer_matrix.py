"""Printer matrix: every printer of the dropdown (or the ones named) x two jobs, sliced with the
Bambu Studio CLI.

    uv run python tests/printer_matrix.py [printer ids...] [--all] [--no-slice] [-j 4]

Jobs per printer (standard style):
  small  150 x 150 mm drawer, 1 set
  full   a drawer (2 x bed width - 8) x (bed depth - 4) mm, 3 sets: bed-sized pieces, prime tower
For every job: engine checks, 3MF export with the printer's presets, slice + G-code checks
(job.verify_slice: tools per layer, tool changes, prime tower inside its keep-out, separator
fill, bridge gate, every extrusion on the bed and none in a keep-out zone). Writes
out/printers/printers.json; the README "Printers" table is made from it.
"""
import argparse
import json
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

OUT = Path("out/printers")


def jobs_for(p, full_size=None) -> list:
    W, D = p.bed_size
    base = {"connector_intersection_puzzle": False, "numbering": False, "segment_strategy": "max"}
    return [
        ("small", {"params": {**base, "plate_size": [150, 150]}, "sets": 1}),
        ("full", {"params": {**base, "plate_size": list(full_size or (2 * W - 8, D - 4))}, "sets": 3}),
    ]


def run_case(pid, kind, cfg, do_slice):
    from gridflock.job import run_job
    t = time.time()
    name = f"{pid}_{kind}"
    cfg = {**cfg, "name": name, "out_dir": str(OUT), "printer": pid}
    try:
        rep = run_job(cfg, do_slice=do_slice)
    except Exception as e:  # noqa: BLE001
        return {"printer": pid, "job": kind, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()}
    row = {"printer": pid, "job": kind, "plate_size": cfg["params"]["plate_size"], "sets": cfg["sets"],
           "checks": rep["overall"], "with_warnings": rep.get("with_warnings"),
           "build_plates": len(rep["plan"]["build_plates"]),
           "stacks": len(rep["plan"]["stacks"]),
           "max_height": max(b["height"] for b in rep["plan"]["build_plates"]),
           "towers": [b["tower"] and {k: b["tower"][k] for k in ("inside_cell", "corner", "width", "depth")}
                      for b in rep["plan"]["build_plates"]],
           "seconds": None}
    if "slice" in rep:
        sl = json.loads(Path(rep["slice"]["file"]).read_text())
        row["slice"] = sl["overall"]
        row["plates"] = [{
            "toolchanges": p["toolchanges"], "expected_toolchanges": p["expected_toolchanges"],
            "T1_layers": p["separator_layers_T1"], "expected_T1": p["expected_separator_layers"],
            "T0_layers": p["plate_layers_T0"], "wrong_tool_layers": p["n_wrong"],
            "mixed_layers": p["layers_with_mixed_tools"], "expected_mixed_layers": p["expected_mixed_layers"],
            "anchors_ok": p["anchors"]["ok"],
            "height": p["max_object_z"], "expected_height": p["expected_height"],
            "tower_bbox": p["tower_bbox_incl_brim"], "tower_keepout": p["tower_keepout"],
            "tower_ok": p["tower_within_keepout_minus_clearance"],
            "extrusion_bbox": p["extrusion_bbox"], "on_bed": p["extrusion_on_bed"],
            "edge_gap": p.get("extrusion_edge_gap_mm"), "brim": p.get("brim_moves_by_layer_tool"),
            "brim_in_tower": p.get("brim_in_tower_keepout"),
            "keepout_zones": p["keepout_zones"], "in_zones": p["extrusions_in_keepout_zones"],
            "bridges_ok": p["bridges"]["ok"],
            "bridge_max_span": max([v["max_span_mm"] for k in ("bridge", "floating")
                                    for v in p["bridges"][k].values()] or [0.0]),
            "separator_fill": p["separator_fill_ratio"],
            "time": p["gcode_header"].get("model printing time"),
        } for p in sl["plates"]]
        row["conflicts"] = sl["conflicts"]
    row["seconds"] = round(time.time() - t, 1)
    return row


def main(argv=None):
    from gridflock.printers import available_printers, load_printers
    ap = argparse.ArgumentParser()
    ap.add_argument("printers", nargs="*")
    ap.add_argument("--all", action="store_true", help="every usable printer of the profile library")
    ap.add_argument("--no-slice", action="store_true")
    ap.add_argument("--only", choices=["small", "full"])
    ap.add_argument("--full-size", type=float, nargs=2, metavar=("W", "D"), help="drawer of the full job")
    ap.add_argument("-j", type=int, default=4)
    a = ap.parse_args(argv)
    reg = load_printers()
    if a.printers:
        ps = [reg[i] for i in a.printers]
    elif a.all:
        ps = [p for p in reg.values() if p.usable]
    else:
        ps = available_printers()
    OUT.mkdir(parents=True, exist_ok=True)
    cases = [(p.id, kind, cfg) for p in ps for kind, cfg in jobs_for(p, a.full_size) if not a.only or kind == a.only]
    rows = []
    with ProcessPoolExecutor(a.j) as ex:
        futs = {ex.submit(run_case, pid, kind, cfg, not a.no_slice): (pid, kind) for pid, kind, cfg in cases}
        for f in as_completed(futs):
            r = f.result()
            rows.append(r)
            pl = r.get("plates") or []
            print(f"{r['printer']:10s} {r['job']:5s} checks {r.get('checks', 'ERR')} slice {r.get('slice', '-')} "
                  f"plates {r.get('build_plates')} h {r.get('max_height')} "
                  f"tc {[p['toolchanges'] for p in pl]}/{[p['expected_toolchanges'] for p in pl]} "
                  f"zones {[p['in_zones'] for p in pl]} tower {[p['tower_ok'] for p in pl]} "
                  f"{r.get('error', '')}", flush=True)
    order = {(pid, kind): i for i, (pid, kind, _) in enumerate(cases)}
    rows.sort(key=lambda r: order[(r["printer"], r["job"])])
    path = OUT / ("printers.json" if not a.printers else f"printers-{'-'.join(a.printers)}.json")
    prev = json.loads(path.read_text()) if path.exists() and a.only else []
    keep = [r for r in prev if (r["printer"], r["job"]) not in order]
    path.write_text(json.dumps(keep + rows, indent=1, default=str))
    bad = [r for r in rows if r.get("error") or r.get("checks") != "PASS" or r.get("slice", "PASS") != "PASS"]
    print(f"{len(rows) - len(bad)}/{len(rows)} PASS -> {path}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
