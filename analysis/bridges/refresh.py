"""Recompute the "bridges" entry of every results/*.json from its G-code (after metric changes)."""
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from gridflock.job import bridge_summary

HERE = Path(__file__).resolve().parent

def one(f):
    r = json.loads(Path(f).read_text())
    tag = Path(f).stem
    for i, p in enumerate(r["plates"]):
        g = HERE / "runs" / f"{tag}-slice" / f"plate_{i + 1}.gcode"
        if g.exists():
            p["bridges"] = bridge_summary(g, 6.0)
    Path(f).write_text(json.dumps(r, indent=1))
    return tag

if __name__ == "__main__":
    with ProcessPoolExecutor(6) as ex:
        for t in ex.map(one, sorted(str(p) for p in HERE.glob("results/*.json"))):
            pass
