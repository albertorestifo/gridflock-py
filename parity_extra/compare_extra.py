"""Extra parity cases (beyond parity/cases.py), same checks as parity/compare.py.

References are rendered to OFF instead of binary STL: OFF keeps the mesh topology, whereas the
float32 STL round trip can fuse upstream's near-coincident internal faces into non-manifold edges
(see README / report: this is what breaks parity/compare.py's 'dynamic' case).

    uv run python parity_extra/compare_extra.py              # extra cases
    uv run python parity_extra/compare_extra.py --official   # parity/cases.py cases, OFF references
    uv run python parity_extra/compare_extra.py name ...
"""
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import trimesh

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "parity"))
import compare  # noqa: E402
from cases import BASE, CASES, scad_value  # noqa: E402
from cases import params as official_params  # noqa: E402

REF = HERE / "ref"
UPSTREAM = HERE.parent / "upstream" / "gridflock.scad"

EXTRA = {
    "chamfer": {"plate_size": [200, 150], "bed_size": [120, 256], "bottom_chamfer": [1, 2, 0.5, 1.5],
                "top_chamfer": [0.5, 1, 1.5, 0.8]},
    "solid_base": {"plate_size": [130, 100], "bed_size": [256, 256], "solid_base": 1.6},
    "top_slice": {"plate_size": [130, 100], "bed_size": [256, 256], "top_slice": 0.4},
    "override": {"plate_size": [170, 130], "bed_size": [100, 256], "cell_override": "cseccsseecsscece"},
    "radius0": {"plate_size": [130, 100], "bed_size": [256, 256], "plate_corner_radius": 0},
    "radius7": {"plate_size": [140, 110], "bed_size": [256, 256], "plate_corner_radius": 7},
    # KNOWN FAIL (reference import artifact): raw upstream OFF body volume 8142.99 == ours 8143.00, but
    # Manifold's mesh import of upstream's mesh (which has a zero-volume sliver sheet) yields 8228.87.
    "open_frame": {"plate_size": [200, 170], "bed_size": [130, 256], "hollow": True, "hollow_padding": 1,
                   "alignment": [0.3, 0.6], "bottom_chamfer": [0, 1, 0, 0]},
    # same as open_frame with hollow_wall 0.81: isolates upstream's boolean artifact at 0.8 (see report)
    "open_frame_081": {"plate_size": [200, 170], "bed_size": [130, 256], "hollow": True, "hollow_padding": 1,
                       "alignment": [0.3, 0.6], "bottom_chamfer": [0, 1, 0, 0], "hollow_wall": 0.81},
    "open_frame2": {"plate_size": [200, 180], "bed_size": [256, 256], "hollow": True, "hollow_padding": 1,
                    "edge_adjust": [5, 8, 4, 10], "top_chamfer": [1, 0, 2, 0], "bottom_chamfer": [0, 1.5, 0, 0.5]},
    "open_frame_aly": {"plate_size": [200, 170], "bed_size": [130, 256], "hollow": True, "hollow_padding": 1,
                       "alignment": [0.3, 0.5], "bottom_chamfer": [0, 1, 0, 0]},
    "dod_hollow": {"plate_size": [280, 504], "bed_size": [256, 256], "hollow": True},
    "hollow_stacked": {"plate_size": [280, 504], "bed_size": [256, 256], "hollow": True, "stacked_print": True},
    "hollow_override": {"plate_size": [170, 130], "bed_size": [100, 256], "hollow": True,
                        "cell_override": "cseccsseecsscece"},
    "hollow_sep_open": {"plate_size": [300, 250], "bed_size": [180, 180], "hollow": True, "hollow_padding": 1,
                        "separate_edge_padding": True, "edge_adjust": [6, 6, 6, 6]},
    "nolip_solid": {"plate_size": [130, 100], "bed_size": [256, 256], "remove_bottom_lip": True, "solid_base": 1.2},
    "fn96": {"plate_size": [130, 100], "bed_size": [256, 256], "hollow": True, "$fn": 96},
    # KNOWN FAIL (upstream crack): dynamic-filler rows are separated by a ~1e-14 mm gap in upstream, so
    # upstream has 2 bodies (2057.23 + 5581.57) where ours has 1 (7638.80); whole-plate XOR 0.35 mm3.
    "hollow_wall": {"plate_size": [130, 100], "bed_size": [256, 256], "hollow": True, "hollow_wall": 1.2,
                    "filler_x": 2, "filler_y": 2},
    "sep_padding": {"plate_size": [300, 250], "bed_size": [180, 180], "separate_edge_padding": True,
                    "filler_x": 0, "filler_y": 0, "alignment": [0.3, 0.7]},
    "neg_adjust": {"plate_size": [180, 130], "bed_size": [256, 256], "edge_adjust": [-3, 4, 2, -5]},
    "stack_flip": {"plate_size": [250, 260], "bed_size": [150, 150], "stacked_print": True,
                   "stacked_print_flip_first": 2, "stacked_print_flip": 1, "stacked_print_duplicates": 2,
                   "stacked_print_layer_height": 0.15, "stacked_print_slice": 0.2},
    "stack_flipy": {"plate_size": [200, 130], "bed_size": [120, 120], "stacked_print": True,
                    "stacked_print_flip_first": 1, "stacked_print_flip": 2, "solid_base": 1},
    "rows_override": {"plate_size": [400, 400], "bed_size": [200, 200], "y_row_count_first": [2, 3],
                      "x_segment_algorithm": 1, "x_column_count_first": 2},
    "fn24": {"plate_size": [130, 100], "bed_size": [256, 256], "remove_bottom_lip": True, "$fn": 24},
    "fn41": {"plate_size": [130, 100], "bed_size": [256, 256], "hollow": True, "$fn": 41},
}


def case_params(name):
    if name in EXTRA:
        p = dict(BASE)
        p.update(EXTRA[name])
        return p
    return official_params(name)


def render_off(p):
    h = hashlib.sha1(json.dumps(p, sort_keys=True).encode()).hexdigest()[:10]
    REF.mkdir(exist_ok=True)
    out = REF / f"{h}.off"
    if not out.exists():
        cmd = ["openscad", "--backend", "manifold", "-o", str(out)]
        for k, v in p.items():
            cmd += ["-D", f"{k}={scad_value(v)}"]
        cmd.append(str(UPSTREAM))
        subprocess.run(cmd, check=True, capture_output=True)
    return out


def ours_params(p):
    q = dict(p)
    if "$fn" in q:
        q["fn"] = q.pop("$fn")
    return q


def to_manifold64(tm):
    """Like compare.to_manifold but float64: compare.to_manifold casts to float32, which fuses upstream's
    near-coincident vertices and lets Manifold's merge drop volume (open_frame: 8228.9 vs raw 8143.0)."""
    import manifold3d as mf
    return mf.Manifold(mf.Mesh64(vert_properties=np.asarray(tm.vertices, np.float64),
                                 tri_verts=np.asarray(tm.faces, np.uint64)))


def run(name):
    import gridflock

    p = case_params(name)
    tm = trimesh.load(render_off(p), process=False)
    ref = compare.split_manifold(to_manifold64(tm))
    t0 = time.time()
    ours = [b for seg in gridflock.generate(ours_params(p)) for b in compare.split_manifold(seg)]
    dt = time.time() - t0
    fail = []
    if len(ref) != len(ours):
        fail.append(f"body count ref={len(ref)} py={len(ours)}")
    centres = [sum(compare.bbox(m)) / 2 for m in ours]
    used, worst = set(), 0.0
    for i, r in enumerate(ref):
        rc = sum(compare.bbox(r)) / 2
        j = min((k for k in range(len(ours)) if k not in used), key=lambda k: np.linalg.norm(centres[k] - rc),
                default=None)
        if j is None:
            fail.append(f"ref body {i} unmatched")
            continue
        used.add(j)
        o = ours[j]
        (rl, rh), (ol, oh) = compare.bbox(r), compare.bbox(o)
        d = max(np.abs(rl - ol).max(), np.abs(rh - oh).max())
        xor = (r - o).volume() + (o - r).volume()
        tol = compare.XOR_REL * r.volume() + compare.XOR_ABS
        worst = max(worst, xor / tol)
        if d > compare.BBOX_TOL or xor > tol:
            fail.append(f"body {i} @({rc[0]:.1f},{rc[1]:.1f},{rc[2]:.1f}) bbox_dev={d:.4f} xor={xor:.3f} "
                        f"(tol {tol:.3f}) vol ref={r.volume():.2f} py={o.volume():.2f}")
    status = "PASS" if not fail else "FAIL"
    print(f"{status:5} {name:14} bodies={len(ref):3} worst_xor_ratio={worst:.4f} py_time={dt:.2f}s"
          + ("" if not fail else "\n      " + "\n      ".join(fail[:8])))
    return not fail


def main():
    args = sys.argv[1:]
    if args == ["--official"]:
        names = list(CASES)
    else:
        names = args or list(EXTRA)
    ok = all([run(n) for n in names])
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
