"""Robustness matrix: common IKEA drawer interiors x plate styles x sets, on a Bambu P2S.

    uv run python tests/drawer_matrix.py [--no-slice] [-j 4]

For every case: plan + engine checks + 3MF/STL export + (optionally) Bambu Studio CLI slice,
plus an independent coverage check on the exported STLs (every down-facing plate triangle
above the bed must have separator directly below it). Writes out/matrix/matrix.json.
Drawer sizes are approximate interior dimensions from community sources (gridmint.net,
gridfinitylayouttool.com, 3dikeahacks.com); measure your own drawer before printing.
"""
import argparse
import glob
import json
import os
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import trimesh

ANCHOR_AREA_MAX = 150.0   # mm2 (30 anchors of 1.6 mm + 4 corner pads of 4.5 mm2, with room): more PLA than this just below a down face = inside a plate, not on anchors

DRAWERS = {
    "alex-5drawer": [296, 522],
    "alex-9drawer": [296, 430],
    "maximera-40": [280, 504],
    "maximera-60": [480, 504],
    "maximera-80": [680, 504],
    "kallax": [275, 307],
}
STYLES = {"standard": {}, "lattice": {"lightweight_style": 1}, "hollow": {"hollow": True}}
SETS = [1, 6]
OUT = Path("out/matrix")


def coverage(stl_dir, plan=None):
    """Down-facing plate triangles above the bed whose downward ray does not reach a separator.

    Returns (uncovered, internal_bridges): a ray that first hits PLA of the SAME plate (by z: at or above that plate's bottom; e.g. the
    closed skin over a hollow core, above the core's 2-layer tip cap) is an internal PLA bridge
    inside one plate - printable, no PETG involved - and is counted separately; a ray that hits a
    lower plate or nothing is uncovered (PLA would weld to PLA / print in air).
    plan (the job report's plan summary): only its stacks are read (stale STLs of an earlier run in
    the same folder are skipped), and faces on its breakaway anchors count as covered."""
    fs = sorted(glob.glob(f"{stl_dir}/*.stl"))
    worst = 0
    bridges = 0
    anchors = {}
    names = {Path(f).name.split("_0")[0] for f in fs}
    if plan is not None:
        names &= {st["name"] for st in plan["stacks"]}
        for st in plan["stacks"]:
            dias = st.get("anchor_diameters") or [st.get("anchor_diameter") or 0.0] * len(st.get("anchor_points", []))
            per = st.get("anchor_point_diameters") or [[d] * len(pts) for pts, d in zip(st.get("anchor_points", []), dias)]
            # per anchor (reduced corner anchors are 0.9 mm)
            anchors[st["name"]] = [(q[0], q[1], dq / 2) for pts, ds in zip(st.get("anchor_points", []), per)
                                   for q, dq in zip(pts, ds)]
    for stack in sorted(names):
        P = trimesh.load([f for f in fs if Path(f).name.startswith(stack) and "plates" in f][0])
        sep = [f for f in fs if Path(f).name.startswith(stack) and "separators" in f]
        c = P.triangles_center
        sel = (P.face_normals[:, 2] < -0.72) & (c[:, 2] > P.bounds[0][2] + 1e-3)
        if not sel.any():
            continue
        idx = np.nonzero(sel)[0]
        o = c[idx] - [0, 0, 1e-4]
        d = np.tile([0, 0, -1.0], (len(o), 1))
        # plate bottoms (z0 of every level), from the plates alone: z of a horizontal down face
        # with no plate material just below it. STL plate meshes are not reliably connected after
        # float32 export, so "same plate" is decided by z, not topology.
        hz = sorted(set(np.round(c[P.face_normals[:, 2] < -0.99, 2], 4)))
        # (the breakaway anchors are in the plates mesh: a plate bottom has at most the anchors'
        # few mm2 of PLA just below it, a plate interior its whole cross-section)
        def below_area(z):
            sec = P.section((0, 0, 1), (0, 0, z - 0.01))
            if sec is None:
                return 0.0
            planar, _ = sec.to_2D()
            return float(planar.area)
        z0s = np.array(sorted({float(P.bounds[0][2])} | {z for z in hz if below_area(z) < ANCHOR_AREA_MAX}))
        sep_z = np.full(len(o), -np.inf)
        if sep:
            S = trimesh.load(sep[0])
            sl, sr, _ = S.ray.intersects_location(o, d, multiple_hits=False)
            sep_z[sr] = sl[:, 2]
            # trimesh's ray-triangle test misses a ray lying exactly on a triangle edge (the anchor
            # holes re-triangulate the separator: maximera 60 hollow, y = 97.000 on an edge, 0.8 mm
            # inside the separator): retry those rays moved by a micron
            miss = np.nonzero(sep_z == -np.inf)[0]
            if len(miss):
                ml, mr, _ = S.ray.intersects_location(o[miss] + [1.3e-3, 0.7e-3, 0], d[miss], multiple_hits=True)
                if len(mr):
                    np.maximum.at(sep_z, miss[mr], np.asarray(ml).reshape(-1, 3)[:, 2])
        own_z0 = z0s[np.searchsorted(z0s, c[idx, 2] + 1e-6, side="right") - 1]
        loc, ray_i, _ = P.ray.intersects_location(o, d, multiple_hits=False)
        plate_z = np.full(len(o), -np.inf)
        plate_z[ray_i] = loc[:, 2]
        # a face resting on a breakaway PLA anchor is held by the anchor, by design
        # (decided by xy against the planned anchor centres: rays started inside the fused float32
        # anchor columns are not reliable)
        on_anchor = np.zeros(len(o), dtype=bool)
        for qx, qy, qr in anchors.get(stack, []):
            on_anchor |= np.hypot(c[idx, 0] - qx, c[idx, 1] - qy) <= qr + 0.05
        # ... or on a corner pad (an anchor grown into the corner's solid, not a disc), by the
        # anchor footprint itself: PLA of the plates mesh in the separator band under each plate
        # bottom z0. A down face in [z0 - 0.7, z0] within it is a plate bottom resting on the
        # anchor (at z0) or the anchor's own bottom on the plate below (inside the band)
        if anchors.get(stack):
            from shapely import prepared
            from shapely.geometry import Point
            for z in z0s[z0s > P.bounds[0][2] + 1e-3]:
                k = np.nonzero(~on_anchor & (c[idx, 2] <= z + 1e-3) & (c[idx, 2] >= z - 0.7))[0]
                if not len(k):
                    continue
                sec = P.section((0, 0, 1), (0, 0, float(z) - 0.1))
                if sec is None:
                    continue
                planar, to3 = sec.to_2D()
                pp = [prepared.prep(pg.buffer(0.05)) for pg in planar.polygons_full]
                if not pp:
                    continue
                q = np.c_[c[idx[k], :2], np.full(len(k), float(z) - 0.1), np.ones(len(k))] @ np.linalg.inv(to3).T
                hit = np.array([any(g.contains(Point(x, y)) for g in pp) for x, y in q[:, :2]])
                on_anchor[k[hit]] = True
        covered = ((sep_z > -np.inf) & (sep_z >= plate_z - 1e-6)) | on_anchor
        internal = ~covered & (plate_z >= own_z0 - 1e-6)
        bridges += int(internal.sum())
        worst += int((~covered & ~internal).sum())
        if os.environ.get("DM_DEBUG"):
            u = np.nonzero(~covered & ~internal)[0]
            print(stack, "uncovered sample", np.round(c[idx[u[:15]]], 2).tolist(), "own_z0", np.round(own_z0[u[:15]], 2).tolist(),
                  "plate_z", np.round(plate_z[u[:15]], 2).tolist(), file=sys.stderr)
    return worst, bridges


def run(case, do_slice):
    from gridflock.job import run_job
    drawer, style, sets = case
    name = f"{drawer}-{style}-{sets}"
    cfg = {"name": name, "out_dir": str(OUT),
           "params": {"plate_size": DRAWERS[drawer], "bed_size": [256, 256],
                      "connector_intersection_puzzle": False, "numbering": False,
                      "segment_strategy": "max", **STYLES[style]},
           "sets": sets, "stack": {}}
    t = time.time()
    try:
        rep = run_job(cfg, do_slice=do_slice)
    except Exception as e:
        return {"case": name, "error": f"{type(e).__name__}: {e}", "tb": traceback.format_exc()[-1500:]}
    plan = rep["plan"]
    fails = []

    def walk(o):
        if isinstance(o, dict):
            if o.get("status") == "FAIL" and "check" in o:
                fails.append(o["check"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(rep)
    return {
        "case": name, "checks": rep["overall"], "fails": sorted(set(fails)),
        "slice": rep.get("slice", {}).get("overall"),
        "build_plates": len(plan["build_plates"]),
        "stacks": len(plan["stacks"]),
        "split": plan.get("segmentation"),
        "max_height": max(b["height"] for b in plan["build_plates"]),
        "max_aspect": max(st.get("aspect", 0) for st in plan["stacks"]),
        "swaps": [b["swaps"] for b in plan["build_plates"]],
        "tower_in_cell": [bool(b["tower"] and b["tower"].get("inside_cell")) for b in plan["build_plates"]],
        **dict(zip(("uncovered_down_faces", "internal_bridge_faces"), coverage(OUT / f"{name}-stl", plan))),
        "seconds": round(time.time() - t, 1),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-slice", action="store_true")
    ap.add_argument("-j", type=int, default=4)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    cases = [(d, s, n) for d in DRAWERS for s in STYLES for n in SETS]
    res = []
    with ProcessPoolExecutor(a.j) as ex:
        futs = [ex.submit(run, c, not a.no_slice) for c in cases]
        for f in as_completed(futs):
            r = f.result()
            res.append(r)
            print(json.dumps({k: v for k, v in r.items() if k != "tb"}, default=str), flush=True)
    res.sort(key=lambda r: r["case"])
    (OUT / "matrix.json").write_text(json.dumps(res, indent=1, default=str))
    bad = [r for r in res if r.get("error") or r.get("uncovered_down_faces") or r.get("slice") not in (None, "PASS")
           or r.get("checks") != "PASS"]
    print(f"\n{len(res)} cases, {len(bad)} unexpected problems")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
