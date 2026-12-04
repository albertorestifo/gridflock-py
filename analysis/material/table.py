"""Summary table of all variant results vs their baseline: uv run python analysis/material/table.py"""
import json
from pathlib import Path

R = Path(__file__).resolve().parent / "results"
rows = {}
for f in sorted(R.glob("*.json")):
    if f.name in ("checks.json", "baseline.json"):
        continue
    d = json.loads(f.read_text())
    if "slice" in d and d["slice"]:
        rows[d["name"]] = d
base = {"std": rows.get("std"), "lat": rows.get("lat")}
print(f"{'variant':16s} {'chk':4s} {'slc':4s} {'H':>5s} {'PLA':>6s} {'PETG':>5s} {'sum':>6s} {'dPLA':>6s} {'dPETG':>6s} "
      f"{'dsum':>6s} {'time':>5s} {'dtime':>6s}  tower(T0/T1) flush")
for n, d in rows.items():
    s = d["slice"]
    b = base["lat" if n.startswith("lat") else "std"]
    bs = b["slice"] if b else s
    pla, petg = s["pla_total_g"], s["petg_total_g"]
    print(f"{n:16s} {d['checks']:4s} {d['slice_verify']:4s} {d['plan']['heights'][0]:5.1f} {pla:6.1f} {petg:5.1f} {pla + petg:6.1f} "
          f"{pla - bs['pla_total_g']:6.1f} {petg - bs['petg_total_g']:6.1f} {pla + petg - bs['pla_total_g'] - bs['petg_total_g']:6.1f} "
          f"{s['time_h']:5.2f} {s['time_h'] - bs['time_h']:6.2f}  {s['tower_g'].get('T0', 0):.1f}/{s['tower_g'].get('T1', 0):.1f} "
          f"{s['flush_g'].get('T0', 0):.1f}/{s['flush_g'].get('T1', 0):.1f}")
