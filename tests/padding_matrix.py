"""Padding / edge-strip bridge sweep: drawer sizes that give edge paddings of 0-21 mm, half-cell
fillers and cut (connector) edges, x plate styles, 1 set, each sliced with the Bambu Studio CLI and
put through the bridge gate (job.verify_slice: no Bridge / Floating-vertical-shell line may have an
unsupported span > StackParams.max_bridge = 6 mm).

    uv run python tests/padding_matrix.py [--full] [--styles standard lattice hollow] [-j 4]
        [--printer p2s]         # gridflock.printers id
        [--sizes WxD ...]       # explicit drawer sizes instead of the built-in list
        [--set key=value ...]   # extra per-part plate settings (profile experiments)
        [--band off | key=value ...]  # no padding_band modifier / its settings (experiments)
        [--tag name]            # output out/padding/<tag>.json (and out/padding/<tag>/)

Why (docs/material-analysis.md section 0, "Edge strips"): a solid edge strip 2.6-2.9 mm wide
(standard padding 0.48-0.72 mm, hollow 2.65-2.85 mm) leaves a ~1 mm slot between its walls that
12 % crosshatch does not cross, and Bambu bridged it lengthwise (10-41 mm spans) on every bed
position tried. stacking.padding_band puts a solid-infill modifier over such strips.

The default list is the regression set: every size of it failed the gate without the modifier
(standard p = 0.5 / 0.6 / 0.7 on whole and half-cell grids and at cut edges, hollow p = 2.7 /
2.8), plus sizes just outside the modifier's window (strip 2.3 / 3.2 mm) and the window edges.
--full: square drawers 126..188 (padding 0..10 mm, 1 mm steps, whole and half-cell grids) and
cut-edge drawers 262..322 x 130. Writes out/padding/<tag>.json: per case the edge paddings of
every segment, the worst span and where it is (z, x0, y0, x1, y1 in bed coordinates).
"""
import argparse
import json
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

OUT = Path("out/padding")
STYLES = {"standard": {}, "lattice": {"lightweight_style": 1}, "hollow": {"hollow": True},
          "nofiller": {"filler_x": 0, "filler_y": 0},   # job-JSON only: paddings up to 21 mm
          # all padding on one side (plan_stacks picks alignment 0 / 1 when split padding cannot nest)
          "standard-a0": {"alignment": [0, 0]}, "hollow-a0": {"hollow": True, "alignment": [0, 0]},
          "lattice-a0": {"lightweight_style": 1, "alignment": [0, 0]}}

# full sweep: square drawers 126..188 (3 cells + 0..10 mm padding, 3.5 cells + 0.5..9.5, 4 cells +
# 0..10) and drawers wider than the bed (cut edges between segments, half-cell fillers)
FULL_SIZES = ([(w, w) for w in range(126, 190, 2)]
              + [(w, 130) for w in (262, 268, 274, 280, 286, 292, 298, 304, 310, 316, 322)])
# regression set (style, size): failed without the modifier / just outside and at its window
DEFAULT_CASES = ([("standard", s) for s in ((127, 127), (127.2, 127.2), (127.4, 127.4), (169, 169), (148.2, 148.2),
                                            (274, 130), (316, 130), (652, 316),   # 0.5 mm padding, cut edges
                                            (126.2, 126.2), (126.3, 126.3), (128.1, 128.1), (128.2, 128.2))]
                 + [("hollow", s) for s in ((131.4, 131.4), (131.6, 131.6), (173.6, 173.6), (173.6, 130),
                                            (130.5, 130.5), (130.6, 130.6), (132.4, 132.4), (132.5, 132.5))]
                 + [("lattice", s) for s in ((127, 127), (148.2, 148.2), (131.6, 131.6))]
                 # one-sided padding: 0.6 (in window), 2.0, 2.8 (hollow window), 0.3 / 1.2 (edges)
                 + [("standard-a0", s) for s in ((126.6, 126.6), (128, 128), (126.3, 126.3), (127.2, 130), (298, 130))]
                 + [("hollow-a0", s) for s in ((128.8, 128.8), (128, 128), (128.6, 128.6))]
                 + [("lattice-a0", s) for s in ((126.6, 126.6), (128, 128))])


def run_case(size, style, extra, tag="padding", band=None, printer="p2s", do_slice=True):
    from gridflock import job
    from gridflock.params import Params
    from gridflock.planning import plan as _plan
    from gridflock.printers import get_printer
    name = f"{size[0]:g}x{size[1]:g}-{style}"
    params = {"plate_size": list(size), "connector_intersection_puzzle": False, "numbering": False,
              "segment_strategy": "max", **STYLES[style]}
    cfg = {"name": name, "out_dir": str(OUT / tag), "printer": printer, "params": params, "sets": 1}
    t = time.time()
    if extra:
        for k in job.PLATE_PROFILES:
            job.PLATE_PROFILES[k] = {**job.PLATE_PROFILES[k], **extra}
        job.LATTICE_LEAN_EXTRA.update({k: v for k, v in extra.items() if k in job.LATTICE_LEAN_EXTRA})
    if band == "off":
        from gridflock import stacking
        stacking.EDGE_STRIP_RISK = (1e9, 1e9)
    elif band:
        job.PADDING_BAND_SETTINGS.clear()
        job.PADDING_BAND_SETTINGS.update(band)
    try:
        rep = job.run_job(cfg, do_slice=do_slice)
    except Exception as e:  # noqa: BLE001
        return {"case": name, "error": f"{type(e).__name__}: {e}", "tb": traceback.format_exc()[-1500:]}
    p = Params.from_dict(job.job_param_defaults({**params, "bed_size": list(get_printer(printer).bed_size)}))
    pads = sorted({tuple(d.padding) for d in _plan(p.replace(stacked_print=False))})
    row = {"case": name, "size": list(size), "style": style, "paddings_NESW": [list(x) for x in pads],
           "checks": rep["overall"], "slice": rep.get("slice", {}).get("overall")}
    if "slice" in rep:
        sl = json.loads(Path(rep["slice"]["file"]).read_text())
        worst, where = 0.0, None
        for pl in sl["plates"]:
            for kind in ("bridge", "floating"):
                for tool, s in pl["bridges"][kind].items():
                    if s["max_span_mm"] > worst:
                        worst = s["max_span_mm"]
                        where = [kind, tool, *(s["worst"][0] if s["worst"] else [])]
        row.update({"bridges_ok": all(pl["bridges"]["ok"] for pl in sl["plates"]), "max_span": worst,
                    "worst": where,
                    "grams": [pl["gcode_header"].get("total filament weight [g]") for pl in sl["plates"]],
                    "time": [pl["gcode_header"].get("model printing time") for pl in sl["plates"]]})
    row["seconds"] = round(time.time() - t, 1)
    return row


def _val(v):
    try:
        return int(v)
    except ValueError:
        return v


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--styles", nargs="+", default=[k for k in STYLES if k != "nofiller"], choices=list(STYLES))
    ap.add_argument("--sizes", nargs="+", help="WxD drawer sizes")
    ap.add_argument("--set", nargs="+", default=[], help="key=value per-part plate settings")
    ap.add_argument("--band", nargs="+", default=[], help="key=value settings of the padding_band modifier, or off (no modifier)")
    ap.add_argument("--printer", default="p2s")
    ap.add_argument("--tag", default="padding")
    ap.add_argument("-j", type=int, default=4)
    a = ap.parse_args(argv)
    if a.sizes or a.full:
        sizes = [tuple(float(v) for v in s.lower().split("x")) for s in a.sizes] if a.sizes else FULL_SIZES
        cases = [(s, st) for s in sizes for st in a.styles]
    else:
        cases = [(s, st) for st, s in DEFAULT_CASES if st in a.styles]
    extra = dict((k, _val(v)) for k, v in (s.split("=", 1) for s in a.set))
    band = "off" if a.band == ["off"] else dict((k, _val(v)) for k, v in (s.split("=", 1) for s in a.band))
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    with ProcessPoolExecutor(a.j) as ex:
        futs = [ex.submit(run_case, s, st, extra, a.tag, band, a.printer) for s, st in cases]
        for f in as_completed(futs):
            r = f.result()
            rows.append(r)
            print(f"{r['case']:22s} pads {r.get('paddings_NESW')} checks {r.get('checks')} slice {r.get('slice')} "
                  f"span {r.get('max_span')} {r.get('worst')} {r.get('error', '')}", flush=True)
    rows.sort(key=lambda r: (r.get("style", ""), r.get("size", [0])))
    path = OUT / f"{a.tag}.json"
    path.write_text(json.dumps({"printer": a.printer, "settings": extra, "band": band, "rows": rows}, indent=1, default=str))
    bad = [r for r in rows if r.get("error") or r.get("checks") != "PASS" or r.get("slice") != "PASS"]
    print(f"{len(rows) - len(bad)}/{len(rows)} PASS -> {path}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
