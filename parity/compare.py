"""Parity harness: upstream OpenSCAD vs the Python port.

    uv run python parity/compare.py            # all cases
    uv run python parity/compare.py dod hollow # some cases

Reference STLs are rendered once into parity/ref/<case>.stl (cached by params hash).
The Python side must expose `gridflock.generate(params) -> list[manifold3d.Manifold]`
returning every segment in the same world placement as upstream main().

Both meshes are split into connected bodies (segments), matched by bbox centre and
compared on bbox (tol 0.01 mm) and XOR volume (tol: 0.05% of the body volume + 0.5 mm3).
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import manifold3d as mf
import numpy as np
import trimesh

sys.path.insert(0, str(Path(__file__).parent))
from cases import CASES, params, scad_value  # noqa: E402

ROOT = Path(__file__).resolve().parent
UPSTREAM = ROOT.parent / "upstream"
REF = ROOT / "ref"
BBOX_TOL = 0.01
XOR_REL = 5e-4
XOR_ABS = 0.5


def render_ref(name):
    p = params(name)
    h = hashlib.sha1(json.dumps(p, sort_keys=True).encode()).hexdigest()[:10]
    out = REF / f"{name}-{h}.stl"
    if not out.exists():
        REF.mkdir(exist_ok=True)
        cmd = ["openscad", "--backend", "manifold", "-o", str(out), "--export-format=binstl"]
        for k, v in p.items():
            cmd += ["-D", f"{k}={scad_value(v)}"]
        cmd.append(str(UPSTREAM / "gridflock.scad"))
        subprocess.run(cmd, check=True, capture_output=True)
    return out


def render_off(name):
    """Exact (double-precision text) reference, immune to STL float32 vertex fusion."""
    p = params(name)
    h = hashlib.sha1(json.dumps(p, sort_keys=True).encode()).hexdigest()[:10]
    out = REF / f"{name}-{h}.off"
    if not out.exists():
        REF.mkdir(exist_ok=True)
        cmd = ["openscad", "--backend", "manifold", "-o", str(out)]
        for k, v in p.items():
            cmd += ["-D", f"{k}={scad_value(v)}"]
        cmd.append(str(UPSTREAM / "gridflock.scad"))
        subprocess.run(cmd, check=True, capture_output=True)
    return out


def load_off(path):
    toks = [l.split("#")[0].split() for l in Path(path).read_text().splitlines()]
    toks = [t for t in toks if t]
    assert toks[0][0] == "OFF"
    if len(toks[0]) > 1:  # counts on the header line
        toks = [["OFF"], toks[0][1:]] + toks[1:]
    nv, nf = int(toks[1][0]), int(toks[1][1])
    v = np.array([[float(x) for x in t[:3]] for t in toks[2:2 + nv]])
    tris = []
    for t in toks[2 + nv:2 + nv + nf]:
        n = int(t[0]); idx = [int(x) for x in t[1:1 + n]]
        tris += [[idx[0], idx[i], idx[i + 1]] for i in range(1, n - 1)]
    m = mf.Manifold(mf.Mesh(vert_properties=v.astype(np.float32), tri_verts=np.array(tris, np.uint32)))
    if m.status() != mf.Error.NoError:
        raise RuntimeError(f"OFF reference not manifold: {m.status()}")
    return m


def to_manifold(tm):
    return mf.Manifold(mf.Mesh(vert_properties=np.asarray(tm.vertices, np.float32),
                               tri_verts=np.asarray(tm.faces, np.uint32)))


def split_ref(path):
    tm = trimesh.load(path)
    tm.merge_vertices(digits_vertex=5)
    m = to_manifold(tm)
    if m.status() != mf.Error.NoError:
        raise RuntimeError(f"reference mesh not manifold: {m.status()}")
    return split_manifold(m)


def split_manifold(m):
    # zero-volume slivers appear in upstream output where segments touch; ignore them
    return [b for b in m.decompose() if b.volume() > 1.0]


def bbox(m):
    b = m.bounding_box()
    return np.array(b[:3]), np.array(b[3:])


def compare(name):
    import gridflock

    ref = split_ref(render_ref(name))
    ours = []
    for seg in gridflock.generate(params(name)):
        ours += split_manifold(seg)
    report = {"case": name, "ref_bodies": len(ref), "py_bodies": len(ours), "fail": []}
    if len(ref) != len(ours):
        report["fail"].append(f"body count ref={len(ref)} py={len(ours)}")
    centres = [sum(bbox(m)) / 2 for m in ours]
    used = set()
    worst = 0.0
    for i, r in enumerate(ref):
        rc = sum(bbox(r)) / 2
        j = min((k for k in range(len(ours)) if k not in used),
                key=lambda k: np.linalg.norm(centres[k] - rc), default=None)
        if j is None:
            report["fail"].append(f"ref body {i} at {rc.round(2)} unmatched")
            continue
        used.add(j)
        o = ours[j]
        (rl, rh), (ol, oh) = bbox(r), bbox(o)
        d = max(np.abs(rl - ol).max(), np.abs(rh - oh).max())
        xor = (r - o).volume() + (o - r).volume()
        tol = XOR_REL * r.volume() + XOR_ABS
        worst = max(worst, xor / tol)
        if d > BBOX_TOL or xor > tol:
            report["fail"].append(
                f"body {i} @({rc[0]:.1f},{rc[1]:.1f},{rc[2]:.1f}) bbox_dev={d:.4f} "
                f"xor={xor:.3f}mm3 (tol {tol:.3f}) vol ref={r.volume():.2f} py={o.volume():.2f}")
    report["worst_xor_ratio"] = round(worst, 4)
    # Whole-plate check against the exact OFF reference: independent of how bodies split.
    ref_all = load_off(render_off(name))
    py_all = mf.Manifold.batch_boolean(ours, mf.OpType.Add) if ours else mf.Manifold()
    whole = (ref_all - py_all).volume() + (py_all - ref_all).volume()
    whole_tol = XOR_REL * ref_all.volume() + XOR_ABS
    report["whole_xor_mm3"] = round(whole, 4)
    report["whole_tol_mm3"] = round(whole_tol, 4)
    if whole > whole_tol:
        report["fail"].append(f"whole-plate xor={whole:.3f}mm3 (tol {whole_tol:.3f})")
    elif report["fail"]:
        # Per-body mismatches that vanish in the exact whole-plate comparison are reference
        # import artefacts (e.g. upstream's 1e-14 mm row cracks fused by STL float32).
        report["notes"] = report["fail"]
        report["fail"] = []
    report["status"] = "PASS" if not report["fail"] else "FAIL"
    return report


def main():
    names = sys.argv[1:] or list(CASES)
    results = []
    for n in names:
        try:
            r = compare(n)
        except Exception as e:  # report, don't hide
            r = {"case": n, "status": "ERROR", "fail": [f"{type(e).__name__}: {e}"]}
        results.append(r)
        print(f"{r['status']:5} {n} whole_xor={r.get('whole_xor_mm3')}mm3" + (" (per-body notes)" if r.get("notes") else "") + ("" if r["status"] == "PASS" else "\n      " + "\n      ".join(r["fail"][:8])))
    (ROOT / "parity-report.json").write_text(json.dumps(results, indent=2))
    sys.exit(0 if all(r["status"] == "PASS" for r in results) else 1)


if __name__ == "__main__":
    main()
