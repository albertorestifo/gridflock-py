"""Planning unit tests. Expected values were cross-checked against upstream OpenSCAD
(parity_extra/plan_oracle.py, which echoes upstream main()'s segment() arguments)."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "parity"))
from cases import CASES, params as case_params  # noqa: E402

import gridflock  # noqa: E402
from gridflock import Params, plan, plan_layout  # noqa: E402
from gridflock.planning import (AxisPlanner, compute_global_trace, cumulate, least_index,  # noqa: E402
                                quicksort)

UPSTREAM = ROOT / "upstream" / "gridflock.scad"


def P(name):
    return Params.from_dict(case_params(name))


def r(v, nd=4):
    return tuple(round(x, nd) for x in v)


# (plan_x, plans_y, [(segi, size, normal position)]) per parity case
EXPECTED = {
    "dod": ((3, 4), ((6, 6), (2, 6, 4)), [
        ((0, 0), (129.5, 252.0), (-80.25, -131.0)), ((0, 1), (129.5, 252.0), (-80.25, 131.0)),
        ((1, 0), (150.5, 84.0), (69.75, -220.0)), ((1, 1), (150.5, 252.0), (69.75, -42.0)),
        ((1, 2), (150.5, 168.0), (69.75, 178.0))]),
    "default": ((4, 5), ((4, 2), (2, 4)), [
        ((0, 0), (175.0, 169.0), (-103.0, -47.5)), ((0, 1), (175.0, 85.0), (-103.0, 89.5)),
        ((1, 0), (196.0, 85.0), (92.5, -89.5)), ((1, 1), (196.0, 169.0), (92.5, 47.5))]),
    "dynamic": ((2, 3), ((2, 2), (0, 2, 2)), [
        ((0, 0), (84.0, 84.0), (-63.0, -38.0)), ((0, 1), (84.0, 66.0), (-63.0, 47.0)),
        ((1, 0), (116.0, 0.0), (47.0, -85.0)), ((1, 1), (116.0, 84.0), (47.0, -33.0)),
        ((1, 2), (116.0, 66.0), (47.0, 52.0))]),
    "fraction3": ((4, 3), ((4, 2), (2, 4)), [
        ((0, 0), (174.0, 172.0), (-69.5, -35.5)), ((0, 1), (174.0, 61.0), (-69.5, 91.0)),
        ((1, 0), (129.0, 88.0), (92.0, -77.5)), ((1, 1), (129.0, 145.0), (92.0, 49.0))]),
    "nofiller": ((4,), ((2,), (2,)), [((0, 0), (190.0, 100.0), (0.0, 0.0))]),
    "hollow": ((4,), ((3,), (3,)), [((0, 0), (180.0, 130.0), (0.0, 0.0))]),
    "nolip": ((4,), ((3,), (3,)), [((0, 0), (180.0, 130.0), (0.0, 0.0))]),
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_case_plans(name):
    plan_x, plans_y, segs = EXPECTED[name]
    layout = plan_layout(P(name))
    assert layout.plan_x == plan_x
    assert layout.plans_y == plans_y
    descs = plan(P(name))
    assert [(d.segi, r(d.size), r(d.position)) for d in descs] == segs


def test_every_parity_case_is_planned():
    for name in CASES:
        descs = plan(P(name))
        assert descs, name
        for d in descs:
            # connectors are exactly the internal edges
            assert d.connector[2] == (d.segi[1] != 0) and d.connector[3] == (d.segi[0] != 0)
            # padding only on outer edges
            for side, conn in enumerate(d.connector):
                if conn:
                    assert d.padding[side] == 0


def test_dod_traces_and_padding():
    descs = {d.segi: d for d in plan(P("dod"))}
    # 280 = 6.5 cells (half filler at the east end) + 7mm padding split evenly
    assert descs[(0, 0)].trace == ((1, 1, 1), (1, 1, 1, 1, 1, 1))
    assert descs[(1, 0)].trace == ((1, 1, 1, 0.5), (1, 1))
    assert r(descs[(0, 0)].padding) == (0, 0, 0, 3.5)
    assert r(descs[(1, 2)].padding) == (0, 3.5, 0, 0)
    assert descs[(1, 1)].global_cell_index == (3, 2)
    assert descs[(1, 1)].global_cell_count == (7, 12)
    assert [d.global_segment_index for d in plan(P("dod"))] == [0, 1, 2, 3, 4]


def test_dod_stacked_order_flips_and_z():
    p = P("dod_stacked")
    descs = plan(p)
    # sorted by area, descending; ties keep the original order
    assert [d.segi for d in descs] == [(1, 1), (0, 0), (0, 1), (1, 2), (1, 0)]
    places = sorted((sp.order_index, d.segi, r(sp.position), sp.flip) for d in descs for sp in d.stacked)
    assert len(places) == 10  # stacked_print_duplicates = 2
    assert places[0] == (0, (1, 1), (75.25, 126.0, 0.0), (False, False))  # flip_first = 0
    assert places[1] == (1, (1, 1), (71.75, 126.0, 4.6), (True, False))  # flip = east-west
    # layer-aligned z step: ceil(4.35 / 0.2 + 0.5) * 0.2 = 4.6
    assert [round(pl[2][2], 6) for pl in places] == [round(4.6 * i, 6) for i in range(10)]
    assert p.total_height == pytest.approx(4.35)


def test_layout_matrices_follow_plan():
    p = P("dod_stacked")
    pl = gridflock.placements(plan(p), p)
    assert len(pl) == 10
    d, m = pl[1]
    # east-west flip about the plate mid-height, then translate
    assert m[0, 0] == -1 and m[2, 2] == -1 and m[1, 1] == 1
    assert m[2, 3] == pytest.approx(4.6 + p.total_height)


def test_global_traces():
    assert compute_global_trace(1, 2, 15 / 42, 280 / 42) == [1] * 6 + [0.5]
    assert compute_global_trace(0, 2, 15 / 42, 280 / 42) == [1] * 6
    t = compute_global_trace(2, 2, 15 / 42, 200 / 42)
    assert t[:4] == [1] * 4 and t[4] == pytest.approx(32 / 42)
    # dynamic remainder below the minimum is merged into the last cell
    t = compute_global_trace(2, 2, 15 / 42, 130 / 42)
    assert t[:2] == [1, 1] and t[2] == pytest.approx(1 + 4 / 42)
    assert compute_global_trace(1, 3, 15 / 42, 300 / 42) == [1] * 7  # 0.14 left < 1/3
    assert compute_global_trace(1, 3, 15 / 42, 230 / 42) == [1] * 5 + [1 / 3]


def test_axis_planners():
    ap = AxisPlanner(False)
    trace = [1] * 12
    assert ap.plan_axis_staggered(trace, 256 / 42) == [[6, 6], [2, 6, 4]]
    assert ap.plan_axis_ideal([1] * 6 + [0.5], 256 / 42, 3.5 / 42, 3.5 / 42) == [3, 4]
    assert ap.vars_to_incremental([1] * 10, [4, 4, 2]) == [4, 4, 2]
    sep = AxisPlanner(True)
    assert sep.plan_axis_ideal([1] * 6, 180 / 42, 5 / 42, 5 / 42) == [0, 3, 3, 0]


def test_scad_helpers():
    assert cumulate([1, 1, 0.5]) == [0, 1, 2, 2.5]
    assert least_index([3, 1, 2, 1]) == 3  # ties resolve to the last occurrence
    items = [(1, "a"), (2, "b"), (1, "c"), (3, "d"), (2, "e")]
    assert quicksort(items, lambda a, b: a[0] >= b[0]) == [(3, "d"), (2, "b"), (2, "e"), (1, "a"), (1, "c")]


def test_out_of_scope_options_raise():
    with pytest.raises(NotImplementedError, match="connector_intersection_puzzle.*numbering"):
        gridflock.generate({})
    base = {"connector_intersection_puzzle": False, "numbering": False}
    for opt, val in [("magnets", True), ("click", True), ("connector_edge_puzzle", True),
                     ("vertical_screw_other", True), ("horizontal_screw_wall_east", True),
                     ("thumbscrews", True), ("adapter_north", True), ("plate_wall_thickness", [2, 0, 0, 0]),
                     ("test_pattern", 1)]:
        with pytest.raises(NotImplementedError, match=opt):
            gridflock.generate({**base, opt: val})
    with pytest.raises(KeyError):
        Params.from_dict({"plate_sise": [1, 2]})
    with pytest.raises(ValueError):
        gridflock.generate({**base, "hollow": True, "solid_base": 1})


def _scad_value(text):
    text = text.strip()
    if text in ("true", "false"):
        return text == "true"
    if text.startswith('"'):
        return text.strip('"')
    if text.startswith("["):
        return tuple(_scad_value(x) for x in text[1:-1].split(","))
    return float(eval(text))  # numbers only


def test_params_defaults_match_upstream():
    src = UPSTREAM.read_text().split("/* [Hidden] */")[0]
    defaults = Params()
    seen = 0
    for m in re.finditer(r"^([a-z][a-z0-9_]*)\s*=\s*([^;]*);", src, re.M):
        name, value = m.group(1), _scad_value(m.group(2))
        assert hasattr(defaults, name), name
        ours = getattr(defaults, name)
        if isinstance(value, tuple):
            assert tuple(float(x) for x in ours) == value, name
        elif isinstance(value, (bool, str)):
            assert ours == value, name
        else:
            assert float(ours) == value, name
        seen += 1
    assert seen > 100
    assert defaults.fn == 40


def test_params_accept_lists_and_build():
    p = Params(plate_size=[100, 90], bed_size=[256, 256], connector_intersection_puzzle=False, numbering=False)
    assert p.plate_size == (100, 90)
    q = p.replace(edge_adjust=[1, 0, 0, 0])
    assert q.edge_adjust == (1, 0, 0, 0) and hash(q)
    segs = gridflock.generate(q)
    assert len(segs) == 1 and segs[0].volume() > 0
