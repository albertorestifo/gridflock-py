"""Render a single upstream segment() (or any module call) via an include-wrapper, compare with ours."""
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import trimesh

HERE = Path(__file__).resolve().parent
UPSTREAM = HERE.parent / "upstream" / "gridflock.scad"
CACHE = HERE / "seg_cache"
sys.path.insert(0, str(HERE.parent / "parity"))
from cases import scad_value  # noqa: E402
import compare  # noqa: E402


def render_call(p: dict, call: str, fmt="stl"):
    key = hashlib.sha1((json.dumps(p, sort_keys=True) + call).encode()).hexdigest()[:12]
    CACHE.mkdir(exist_ok=True)
    out = CACHE / f"{key}.{fmt}"
    if not out.exists():
        with tempfile.TemporaryDirectory() as td:
            w = Path(td) / "w.scad"
            w.write_text(f"include <{UPSTREAM}>\ntest_pattern = 99;\n{call}\n")
            cmd = ["openscad", "--backend", "manifold", "-o", str(out)]
            if fmt == "stl":
                cmd.append("--export-format=binstl")
            for k, v in p.items():
                cmd += ["-D", f"{k}={scad_value(v)}"]
            cmd.append(str(w))
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0 or not out.exists():
                raise RuntimeError(r.stderr[-2000:])
    return out


def load(path):
    tm = trimesh.load(path)
    tm.merge_vertices(digits_vertex=5)
    return compare.to_manifold(tm)


def seg_call(d):
    def v(x):
        return scad_value(list(x) if isinstance(x, tuple) else x)
    tr = "[" + v(list(d.trace[0])) + "," + v(list(d.trace[1])) + "]"
    return (f"segment(trace={tr}, padding={v(list(d.padding))}, connector={v(list(d.connector))}, "
            f"global_cell_index={v(list(d.global_cell_index))}, global_cell_count={v(list(d.global_cell_count))});")


def xor_report(ref, ours, label=""):
    a = (ref - ours)
    b = (ours - ref)
    print(f"{label} vol ref={ref.volume():.3f} ours={ours.volume():.3f} ref-ours={a.volume():.3f} ours-ref={b.volume():.3f}")
    return a, b


def big_pieces(m, min_vol=0.05):
    out = []
    for piece in m.decompose():
        if piece.volume() > min_vol:
            out.append((round(piece.volume(), 3), [round(x, 3) for x in piece.bounding_box()]))
    return out
