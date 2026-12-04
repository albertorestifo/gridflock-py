"""Summarise analysis/bridges/results/*.json: longest Bridge line, worst unsupported span (Bridge /
floating shell), lines over the gate, grams and time.   uv run python analysis/bridges/table.py [GLOB]"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
pat = sys.argv[1] if len(sys.argv) > 1 else "*"
print(f"| run | gate | bridge line max mm | bridge span max mm | floating span max mm | lines over 6 mm | PLA g | PETG g | time |")
print("|---|---|---|---|---|---|---|---|---|")
for f in sorted(HERE.glob(f"results/{pat}.json")):
    r = json.loads(f.read_text())
    for p in r["plates"]:
        b = p["bridges"] or {}
        def mx(kind, key):
            return max((v[key] for v in b.get(kind, {}).values()), default=0.0)
        over = sum(v["over_limit"] for k in ("bridge", "floating") for v in b.get(k, {}).values())
        print(f"| {f.stem} | {'PASS' if b.get('ok') else 'FAIL'} | {mx('bridge', 'max_len_mm'):.0f} | "
              f"{mx('bridge', 'max_span_mm'):.1f} | {mx('floating', 'max_span_mm'):.1f} | {over} | "
              f"{p['grams_pla']:.1f} | {p['grams_petg']:.1f} | {p['time'].split(';')[0]} |")
