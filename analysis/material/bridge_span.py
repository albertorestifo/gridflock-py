"""Longest single extrusion move per bridge-type feature (upper bound of the bridged span, since a
bridge line runs across the gap plus its anchors): uv run python analysis/material/bridge_span.py G.gcode ..."""
import re
import sys
from collections import Counter

FEATS = ("Bridge", "Internal Bridge", "Floating vertical shell")
for path in sys.argv[1:]:
    feat, tool, x, y = None, 0, None, None
    best = {}
    hist = Counter()
    for line in open(path, errors="replace"):
        if line.startswith("; FEATURE:"):
            feat = line.split(":", 1)[1].strip()
            continue
        if line[0] == "T" and line[1:2].isdigit():
            t = int(line[1:].split()[0])
            tool = t if t < 255 else tool
            continue
        if line.startswith(("G1 ", "G0 ")):
            code = line.split(";")[0]
            mx, my, me = re.search(r"X(-?[\d.]+)", code), re.search(r"Y(-?[\d.]+)", code), re.search(r"E(-?[\d.]+)", code)
            nx = float(mx.group(1)) if mx else x
            ny = float(my.group(1)) if my else y
            if me and float(me.group(1)) > 0 and x is not None and feat in FEATS and tool == 0:
                L = ((nx - x) ** 2 + (ny - y) ** 2) ** 0.5
                if L > best.get(feat, 0):
                    best[feat] = L
                hist[(feat, min(int(L), 10))] += 1
            x, y = nx, ny
    print(path)
    for f in FEATS:
        if f in best:
            h = {k[1]: v for k, v in hist.items() if k[0] == f}
            print(f"  {f:24s} longest {best[f]:6.2f} mm; moves by length bin (mm): {dict(sorted(h.items()))}")
