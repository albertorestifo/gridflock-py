"""Per-feature gram/time diff between two variant results: uv run python analysis/material/diff.py A B"""
import json, sys
from pathlib import Path
R = Path(__file__).resolve().parent / "results"
a, b = (json.loads((R / f"{n}.json").read_text())["slice"] for n in sys.argv[1:3])
feats = sorted(set(a["features_g"]) | set(b["features_g"]))
print(f"{'feature':26s} {'T0 a':>8s} {'T0 b':>8s} {'dT0':>8s} {'T1 a':>7s} {'T1 b':>7s}   time a/b h")
for f in feats:
    x, y = a["features_g"].get(f, {}), b["features_g"].get(f, {})
    print(f"{f:26s} {x.get('T0',0):8.1f} {y.get('T0',0):8.1f} {y.get('T0',0)-x.get('T0',0):8.1f} {x.get('T1',0):7.1f} {y.get('T1',0):7.1f}"
          f"   {a['feature_time_h'].get(f,0):.2f}/{b['feature_time_h'].get(f,0):.2f}")
for k in ("pla_total_g", "petg_total_g", "time_h", "flush_g", "tower_g"):
    print(k, a[k], b[k])
