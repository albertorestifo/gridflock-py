"""Planning oracle: run upstream main()'s planning in OpenSCAD (segment() replaced by echo) and
compare with gridflock.planning. Usage: uv run python parity_extra/plan_oracle.py [--fuzz N]

The wrapper `include`s upstream unmodified, sets test_pattern=99 to suppress the original main()
and defines main_echo(), a copy of main() whose body echoes the segment() arguments instead.
"""
import hashlib
import json
import random
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
UPSTREAM = HERE.parent / "upstream" / "gridflock.scad"
CACHE = HERE / "plan_cache"
sys.path.insert(0, str(HERE.parent / "parity"))
from cases import CASES, params as case_params, scad_value  # noqa: E402

import gridflock  # noqa: E402
from gridflock.params import Params  # noqa: E402


def _main_echo_source():
    src = UPSTREAM.read_text()
    start = src.index("module main() {")
    end = src.index("module test_pattern_padding()")
    body = src[start:end].replace("module main() {", "module main_echo() {", 1)
    call_start = body.index("translate(stacked_print ? compute_segment_position_stacked")
    call_end = body.index("global_cell_count=[len(global_trace.x), len(global_trace.y)]);") + len(
        "global_cell_count=[len(global_trace.x), len(global_trace.y)]);")
    echo = """echo(PLAN=str("[", i, ",", segi, ",", stacked_print ? compute_segment_position_stacked(i, segi, flip) : compute_segment_position_standard(segi), ",", flip, ",", [
            slice(global_trace.x, plan_x_cumulate[segi.x], plan_x[segi.x]),
            slice(global_trace.y, plan_y_cumulate[segi.y], plan_y[segi.y])
        ], ",", compute_segment_padding(segi), ",", [
            segi.y != len(plan_y) - 1,
            segi.x != len(plan_x) - 1,
            segi.y != 0,
            segi.x != 0
        ], ",", segi.y + ceil(segi.x / 2) * len(plans_y[0]) + floor(segi.x / 2) * len(plans_y[1]), ",",
        [sum_sub_vector(plan_x, segi.x), sum_sub_vector(plan_y, segi.y)], "]"));"""
    return body[:call_start] + echo + body[call_end:]


def upstream_plan(p: dict):
    key = hashlib.sha1(json.dumps(p, sort_keys=True).encode()).hexdigest()[:12]
    CACHE.mkdir(exist_ok=True)
    cf = CACHE / f"{key}.json"
    if cf.exists():
        return json.loads(cf.read_text())
    with tempfile.TemporaryDirectory() as td:
        w = Path(td) / "w.scad"
        w.write_text(f'include <{UPSTREAM}>\ntest_pattern = 99;\n{_main_echo_source()}\nmain_echo();\n')
        cmd = ["openscad", "-o", str(Path(td) / "o.echo")]
        for k, v in p.items():
            cmd += ["-D", f"{k}={scad_value(v)}"]
        cmd.append(str(w))
        r = subprocess.run(cmd, capture_output=True, text=True)
        out = (Path(td) / "o.echo").read_text() if (Path(td) / "o.echo").exists() else ""
    if "ERROR" in out or "ERROR" in r.stderr or "assert" in (out + r.stderr).lower():
        res = {"error": (out + r.stderr)[-500:]}
    else:
        rows = []
        for m in re.finditer(r'ECHO: PLAN = "(.*)"', out):
            s = m.group(1).replace("true", "true").replace("false", "false")
            rows.append(json.loads(s))
        res = {"rows": rows}
    cf.write_text(json.dumps(res))
    return res


def ours(p: dict):
    try:
        descs = gridflock.plan(Params.from_dict(p))
    except (ValueError, AssertionError, IndexError, ZeroDivisionError) as e:
        return {"error": repr(e)}
    rows = []
    stacked = Params.from_dict(p).stacked_print
    for d in descs:
        places = d.stacked if stacked else [None]
        for sp in places:
            i = sp.order_index if sp else None
            pos = list(sp.position) if sp else list(d.position)
            flip = list(sp.flip) if sp else [False, False]
            rows.append([i, list(d.segi), pos, flip, [list(d.trace[0]), list(d.trace[1])], list(d.padding),
                         list(d.connector), d.global_segment_index, list(d.global_cell_index)])
    if stacked:
        rows.sort(key=lambda r: r[0])
    return {"rows": rows}


def close(a, b, tol=2e-4):
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= tol * max(1, abs(a), abs(b))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(close(x, y) for x, y in zip(a, b))
    return a == b


def check(p):
    u = upstream_plan(p)
    o = ours(p)
    if "error" in u:
        return ("error" in o), f"upstream error; ours={'error' if 'error' in o else 'ok'}"
    if "error" in o:
        return False, f"ours error {o['error']}"
    ur, orr = u["rows"], o["rows"]
    if not orr or not orr[0][0] is None:
        pass
    for r in ur:
        pass
    # normal layout: our order index is None; compare everything else positionally
    if len(ur) != len(orr):
        return False, f"row count upstream={len(ur)} ours={len(orr)}"
    for a, b in zip(ur, orr):
        if b[0] is None:
            a = a[1:]
            b = b[1:]
        if not close(a, b):
            return False, f"mismatch\n  upstream {a}\n  ours     {b}"
    return True, f"{len(ur)} rows"


def random_params(rng):
    p = {"connector_intersection_puzzle": False, "numbering": False}
    p["plate_size"] = [round(rng.uniform(60, 700), rng.choice([0, 1, 2])), round(rng.uniform(60, 700), 1)]
    p["bed_size"] = [rng.choice([120, 180, 220, 235, 250, 256, 300, 350]), rng.choice([120, 180, 220, 235, 250, 256, 300])]
    p["filler_x"] = rng.choice([0, 1, 2])
    p["filler_y"] = rng.choice([0, 1, 2])
    p["filler_fraction"] = [rng.choice([2, 3, 4]), rng.choice([2, 3, 4])]
    p["filler_minimum_size"] = [rng.choice([10, 15, 20]), rng.choice([10, 15, 20])]
    p["alignment"] = [rng.choice([0, 0.2, 0.5, 1]), rng.choice([0, 0.3, 0.5, 1])]
    if rng.random() < 0.4:
        p["edge_adjust"] = [rng.choice([0, 2, -3, 10]) for _ in range(4)]
    p["x_segment_algorithm"] = rng.choice([0, 1])
    if rng.random() < 0.2:
        p["x_column_count_first"] = rng.choice([1, 2, 3])
    if rng.random() < 0.2:
        p["y_row_count_first"] = [rng.choice([0, 2, 3]), rng.choice([0, 1, 2])]
    if rng.random() < 0.3:
        p["separate_edge_padding"] = True
    if rng.random() < 0.3:
        p["stacked_print"] = True
        p["stacked_print_duplicates"] = rng.choice([1, 2])
        p["stacked_print_flip_first"] = rng.choice([0, 1, 2])
        p["stacked_print_flip"] = rng.choice([0, 1, 2])
    if rng.random() < 0.2:
        p["connector_intersection_puzzle"] = True  # only changes connector_margin for planning
    return p


def main():
    args = sys.argv[1:]
    todo = [(n, case_params(n)) for n in CASES]
    if args and args[0] == "--fuzz":
        rng = random.Random(int(args[2]) if len(args) > 2 else 1)
        todo = [(f"fuzz{i}", random_params(rng)) for i in range(int(args[1]))]
    bad = 0
    for name, p in todo:
        ok, msg = check(p)
        if not ok:
            bad += 1
            print(f"FAIL {name} {json.dumps(p)}\n     {msg}")
        else:
            print(f"ok   {name} {msg}")
    print(f"{len(todo) - bad}/{len(todo)} ok")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
