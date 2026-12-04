"""Re-measure the bridge gate on already-sliced runs: rescan.py GLOB [threshold]."""
import json, sys, time
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
from gridflock.job import bridge_summary

HERE = Path(__file__).resolve().parent

def one(g, thr):
    t = time.time(); s = bridge_summary(g, thr); return g, s, time.time() - t

if __name__ == "__main__":
    thr = float(sys.argv[2]) if len(sys.argv) > 2 else 6.0
    gs = sorted(str(p) for p in HERE.glob(f"runs/{sys.argv[1]}-slice/plate_*.gcode"))
    with ProcessPoolExecutor(6) as ex:
        for g, s, dt in ex.map(one, gs, [thr] * len(gs)):
            row = []
            for k in ("bridge", "floating"):
                for t, v in s[k].items():
                    row.append(f"{k[:2]}{t}: len {v['max_len_mm']:.0f} span {v['max_span_mm']:.1f} n>{thr:g} {v['over_limit']}")
            print(f"{Path(g).parent.name[:-6]:28} ok={s['ok']!s:5} {dt:4.0f}s | " + " | ".join(row))
            if len(sys.argv) > 3:
                for k in ("bridge", "floating"):
                    for t, v in s[k].items(): print("   ", k, t, v["worst"])
