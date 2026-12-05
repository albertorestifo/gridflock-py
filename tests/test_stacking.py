"""Two-material stacked print: segmentation "max", stacking engine, checks, job."""
import json
import zipfile

import numpy as np
import pytest

from gridflock import Params, plan, plan_layout
from gridflock.job import run_job
from gridflock.planning import plan_axis_max
from gridflock.stack_checks import check_plan
from gridflock.stacking import StackParams, area, pack_stacks, plan_stacks

BASE = {"connector_intersection_puzzle": False, "numbering": False}
DOD = {**BASE, "plate_size": [280, 504], "bed_size": [256, 256], "segment_strategy": "max"}
SMALL = {**BASE, "plate_size": [130, 130], "bed_size": [256, 256], "segment_strategy": "max"}
# the layout defaults before the corner-lift change (plates up to 0.25 mm from the bed edge, no brim,
# tower in a cell column first): for tests about something else that use those layouts
OLD_LAYOUT = {"bed_margin": 0.25, "brim_width": 0.0, "tower_outside_margin": 5.0, "prefer_tower_outside": False}


def statuses(rep):
    return {c["status"] for s in rep["stacks"] for c in s["checks"]}


@pytest.fixture(scope="module")
def dod_plan():
    return plan_stacks(Params.from_dict(DOD), StackParams(sets=6))


@pytest.fixture(scope="module")
def dod_report(dod_plan):
    return check_plan(dod_plan)


# ---------------------------------------------------------------- segmentation
def test_upstream_is_default_and_unchanged():
    p = Params.from_dict({**BASE, "plate_size": [280, 504], "bed_size": [256, 256]})
    assert p.segment_strategy == "upstream"
    lay = plan_layout(p)
    assert lay.plan_x == (3, 4) and lay.plans_y == ((6, 6), (2, 6, 4))


def test_max_strategy_dod():
    lay = plan_layout(Params.from_dict(DOD))
    assert lay.plan_x == (6, 1)
    assert lay.plans_y == ((6, 6), (6, 6))  # no stagger
    sizes = sorted({d.size for d in plan(Params.from_dict(DOD))})
    assert sizes == [(24.5, 252.0), (255.5, 252.0)]


def test_plan_axis_max_edge_cases():
    assert plan_axis_max([1] * 12, 256 / 42) == [6, 6]
    assert plan_axis_max([1] * 7, 6.0) == [6, 1]
    # end padding does not fit with the last cell: last cell moves to a strip
    assert plan_axis_max([1] * 6, 6.05, 0, 0.1) == [5, 1]
    assert plan_axis_max([1] * 6, 6.05, 0.1, 0.1, separate_edge_padding=True) == [0, 6, 0]
    with pytest.raises(ValueError):
        plan(Params.from_dict({**BASE, "segment_strategy": "bogus"}))


def test_segment_bed_margin():
    lay = plan_layout(Params.from_dict({**DOD, "segment_bed_margin": 10}))
    assert lay.plan_x == (5, 2)


# ---------------------------------------------------------------- DoD stacks
def test_dod_stacks(dod_plan):
    pl = dod_plan
    assert pl.tip_slice == pytest.approx(0.45) and pl.plate_height == pytest.approx(4.2) and pl.plate_layers == 21
    # optimizer: bed_margin 10 leaves 236 mm, so the biggest piece is 5 cells + 24.5 mm padding
    # (234.5 mm); [4,4,4] rows fit ONE build plate; the 45.5 mm strip (aspect 1.9) is not split
    assert pl.segmentation["plan_x"] == [1, 6] and pl.segmentation["plan_y"] == [4, 4, 4]
    assert sorted({lv.plate.desc.size for st in pl.stacks for lv in st.levels}) == [(45.5, 168), (234.5, 168)]
    assert len(pl.build_plates) == 1
    assert sorted(st.n for st in pl.stacks) == [18, 18]
    assert sorted(st.stack_rotation for st in pl.stacks) == [0, 90]
    assert all(st.height / min(st.levels[0].plate.desc.size) <= 3.0 for st in pl.stacks)
    for st in pl.stacks:
        assert st.height == pytest.approx(st.n * 4.2 + (st.n - 1) * 0.6)
        assert st.swaps == 2 * (st.n - 1)
        assert all(lv.separator_layers == 3 for lv in st.levels[1:])
        # bed plate upright (whole underside on the bed), every other plate flipped
        assert not st.levels[0].plate.flipped and all(lv.plate.flipped for lv in st.levels[1:])
        assert all(lv.props_pla is None and lv.props_petg is None for lv in st.levels)  # props = empty
        for lv in st.levels[1:]:
            assert lv.sep_z0 == pytest.approx(st.levels[lv.index - 1].plate.z1)
            assert lv.sep_z1 == pytest.approx(lv.plate.z0)
            assert lv.plate.z0 / 0.2 == pytest.approx(round(lv.plate.z0 / 0.2), abs=1e-9)
    bpl = pl.build_plates[0]
    assert bpl.swaps == 34
    # the bed has room beside the stacks: the prime tower stands there (prefer_tower_outside), not
    # in a cell column; >= bed_margin from the bed edge, past the stacks' brims
    t = bpl.tower
    assert not t.inside and t.host is None and all(st.tower is None for st in pl.stacks)
    assert t.keepout_square >= 26 + 2 + 3


def test_dod_search_table(dod_plan):
    s = dod_plan.summary()
    cands = s["segmentation_search"]
    assert cands[0]["chosen"] and cands[0]["build_plates"] == 1
    greedy = [c for c in cands if c["plan_x"] == [5, 2] and c["plan_y"] == [5, 5, 2]][0]
    assert all("max_aspect" in c and "aspect_violations" in c for c in cands)
    assert greedy["build_plates"] == 2  # 210 + 210 + 84 rows: the greedy split needs two build plates
    assert all(c["build_plates"] >= 1 for c in cands)
    # no split uses a piece wider than the bed minus bed_margin on both sides
    assert all(max(sz) <= 256 - 2 * 10 + 1e-9 for c in cands for sz in c["segment_sizes"])
    assert not s["build_plates"][0]["tower"]["inside_cell"]


def test_no_optimizer_keeps_greedy_split():
    pl = plan_stacks(Params.from_dict(DOD), StackParams(sets=1, optimize_segments=False))
    assert pl.segmentation["plan_x"] == [5, 2] and pl.segmentation["plan_y"] == [5, 5, 2]
    assert len(pl.build_plates) == 2
    assert check_plan(pl)["overall"] == "PASS"


def test_pack_stacks():
    sp = StackParams()
    assert sp.stack_gap == pytest.approx(11.0)   # 2 x 5 mm brim + 1
    b = pack_stacks([(234.5, 168, True, 18), (45.5, 168, False, 18)], sp)
    assert len(b) == 1 and sorted(i[3] for i in b[0]["items"]) == [0, 90] and b[0]["gap"] == pytest.approx(11.0)
    b = pack_stacks([(234.5, 230, True, 12), (45.5, 230, False, 12)], sp)
    assert len(b) == 2 and b[1]["tower_box"] is not None  # strip-only plate reserves tower space
    tb = b[1]["tower_box"]
    assert min(tb[0], tb[1], 256 - tb[2], 256 - tb[3]) >= sp.tower_edge_margin - 1e-9
    with pytest.raises(ValueError):
        pack_stacks([(300, 10, True, 1)], sp)
    with pytest.raises(ValueError):
        pack_stacks([(240, 10, True, 1)], sp)   # wider than 256 - 2 x bed_margin


def test_pack_stacks_brim_gap_never_costs_a_build_plate():
    sp = StackParams()
    # 180 + 11 + 48 > 236: brims kept apart this needs two build plates, so stack_spacing (5) is used
    b = pack_stacks([(234.5, 180, True, 18), (168, 48, False, 18)], sp)
    assert len(b) == 1 and b[0]["gap"] == pytest.approx(sp.stack_spacing)
    b = pack_stacks([(234.5, 170, True, 18), (168, 48, False, 18)], sp)
    assert len(b) == 1 and b[0]["gap"] == pytest.approx(sp.stack_gap)
    ys = sorted((cy, i) for i, cx, cy, rot in b[0]["items"])
    assert ys[1][0] - 48 / 2 - (ys[0][0] + 170 / 2) >= sp.stack_gap - 1e-6


def test_dod_congruence_classes(dod_plan):
    # per column: bottom / middle / top row segments differ by corner rounding; bottom and top are
    # mirror images (rounded SW vs NW), never merged -> 3 classes per size (2 sizes)
    classes = {lv.plate.congruence_class for st in dod_plan.stacks for lv in st.levels}
    assert len(classes) == 6


def test_dod_checks_pass(dod_report):
    assert dod_report["overall"] == "PASS"
    assert "FAIL" not in statuses(dod_report)


def test_separator_never_inside_plate(dod_plan):
    st = dod_plan.stacks[0]
    for lv in st.levels[1:]:
        lo = st.levels[lv.index - 1].plate.manifold
        assert (lv.separator ^ lv.plate.manifold).volume() < 1e-3
        assert (lv.separator ^ lo).volume() < 1e-3


# ---------------------------------------------------------------- checks have teeth
def test_tampered_separator_fails(dod_plan):
    import copy
    pl = copy.copy(dod_plan)
    st = copy.copy(pl.stacks[0])
    st.levels = list(st.levels)
    lv = copy.copy(st.levels[3])
    lv.separator = lv.separator.translate((3.0, 0, 0))   # slide off the ribs
    st.levels[3] = lv
    pl.stacks = [st]
    rep = check_plan(pl)
    assert rep["overall"] == "FAIL"
    failed = {c["id"] for c in rep["stacks"][0]["checks"] if c["status"] == "FAIL"}
    assert 3 in failed  # coverage

    lv2 = copy.copy(dod_plan.stacks[0].levels[3])
    lv2.separator = lv2.separator.translate((0, 0, -0.1))  # into the lower plate's layers
    st.levels[3] = lv2
    rep = check_plan(pl)
    failed = {c["id"] for c in rep["stacks"][0]["checks"] if c["status"] == "FAIL"}
    assert {1, 6, 7} <= failed


# ---------------------------------------------------------------- variants, options
def test_small_plate_caps_and_layers():
    sp = StackParams(sets=5, max_plates_per_stack=2, separator_layers=2, separator_layers_bridge=3,
                     optimize_segments=False)
    pl = plan_stacks(Params.from_dict(SMALL), sp)
    assert [st.n for st in pl.stacks] == [2, 2, 1]
    assert len(pl.build_plates) == 3  # 130 + 5 + 130 > 256: one 130 mm stack per build plate
    assert all(lv.separator_layers == 2 for st in pl.stacks for lv in st.levels[1:])
    assert check_plan(pl)["overall"] == "PASS"


def test_hollow_tip_slice_and_roof_reported():
    pl = plan_stacks(Params.from_dict({**SMALL, "hollow": True}), StackParams(sets=2))
    assert pl.tip_slice == pytest.approx(0.25) and pl.plate_height == pytest.approx(4.4)
    rep = check_plan(pl, full=True)
    roof = [c for c in rep["stacks"][0]["checks"] if "hollow roof" in c["check"]][0]
    # the 2-layer tip cap (stacking.plate_body) closes the open 4-way intersections in the land
    assert roof["status"] == "PASS"
    assert rep["overall"] == "PASS"


def test_first_plate_upright_escape_hatch():
    pl = plan_stacks(Params.from_dict(SMALL), StackParams(sets=2, first_plate_upright=True))
    st = pl.stacks[0]
    assert not st.levels[0].plate.flipped and st.levels[1].plate.flipped
    rep = check_plan(pl)
    by = {c["check"]: c for c in rep["stacks"][0]["checks"]}
    assert by["coverage: D_if − F empty for every non-bed plate"]["status"] == "PASS"


def test_no_mirror_matrices(dod_plan):
    for st in dod_plan.stacks:
        for lv in st.levels:
            assert np.linalg.det(lv.plate.matrix[:3, :3]) == pytest.approx(1.0)


# ---------------------------------------------------------------- job
def test_job_outputs(tmp_path):
    cfg = {"name": "small", "out_dir": "o", "params": SMALL, "sets": 2}
    rep = run_job(cfg, base_dir=tmp_path, do_slice=False)
    assert rep["overall"] == "PASS"
    out = tmp_path / "o"
    assert (out / "small.3mf").exists() and (out / "small-checks.json").exists()
    stls = sorted(p.name for p in (out / "small-stl").glob("*.stl"))
    assert any("plates_f1" in s for s in stls) and any("separators_f2" in s for s in stls)
    with zipfile.ZipFile(out / "small.3mf") as z:
        ms = z.read("Metadata/model_settings.config").decode()
        cfg3 = json.loads(z.read("Metadata/project_settings.config"))
    assert 'key="extruder" value="2"' in ms
    t = rep["plan"]["build_plates"][0]["tower"]
    assert float(cfg3["wipe_tower_x"][0]) == pytest.approx(t["corner"][0], abs=1e-3)
    assert float(cfg3["wipe_tower_y"][0]) == pytest.approx(t["corner"][1], abs=1e-3)
    assert float(cfg3["prime_tower_width"]) == 26


def test_rotation_congruent_segments():
    # 210 x 420: the two 5x5 segments are 180-degree copies of each other (one class, no corner mismatch)
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": [210, 420], "bed_size": [256, 256],
                                       "segment_strategy": "max"}), StackParams(sets=2))
    st = pl.stacks[0]
    assert {lv.plate.congruence_class for lv in st.levels} == {0}
    assert 180 in [lv.plate.rot for lv in st.levels]
    assert not st.warnings
    assert check_plan(pl)["overall"] == "PASS"


def test_optimizer_reduces_build_plates_small():
    sp = StackParams(sets=5, max_plates_per_stack=2)
    pl = plan_stacks(Params.from_dict(SMALL), sp)
    assert len(pl.build_plates) < 3
    best = pl.search[0]
    assert best["chosen"] and best["build_plates"] == len(pl.build_plates)
    rep = check_plan(pl)
    assert rep["overall"] == "PASS"
    assert all(b["status"] != "FAIL" for b in rep["build_plates"])


# ---------------------------------------------------------------- robustness (drawer matrix fixes)
def test_maximera80_fits_with_bed_margin():
    # 680 = 16 cells + 8 mm padding: no segment may be wider than the bed minus bed_margin on both
    # sides (256 - 2 x 10 = 236 mm; with the old 0.25 mm margin a 6-cell + 4 mm piece was 256 mm)
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": [680, 504], "bed_size": [256, 256],
                                       "segment_strategy": "max"}), StackParams(sets=1))
    assert all(max(lv.plate.desc.size) <= 236 + 1e-9 for st in pl.stacks for lv in st.levels)
    assert check_plan(pl)["overall"] == "PASS"


def test_no_fitting_segmentation_is_a_clear_error():
    with pytest.raises(ValueError, match="no segmentation fits"):
        plan_stacks(Params.from_dict({**BASE, "plate_size": [300, 300], "bed_size": [256, 256],
                                      "segment_strategy": "max"}),
                    StackParams(sets=1, bed_size=(40.0, 40.0)))


@pytest.mark.parametrize("extra", [{}, {"lightweight_style": 1}])
def test_padding_on_opposite_sides_needs_no_props(extra):
    # alex 296 x 430: 1 mm x padding and 5 mm y padding on both sides puts same-size pieces' padding
    # on mirrored sides; plan_stacks moves it to one side so they nest (no props, no plate edge past
    # the plate below, no extra build plate)
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": [296, 430], "bed_size": [256, 256],
                                       "segment_strategy": "max", **extra}), StackParams(sets=2))
    assert all(lv.props_pla is None for st in pl.stacks for lv in st.levels)
    rep = check_plan(pl)
    assert rep["overall"] == "PASS"


@pytest.mark.parametrize("size,sets", [((150, 150), 1), ((200, 300), 2)])
def test_lattice_tower_cell_is_a_closed_cell_column(size, sets):
    # lattice cells are closed by 1.2 mm ribs between 12 mm posts: the tower-cell check must accept
    # them (it used to require a 3 mm band > 50 % plate, which lattice cells never reach)
    # the tower goes beside the stacks when there is room: force the cell column
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": list(size), "bed_size": [256, 256],
                                       "segment_strategy": "max", "lightweight_style": 1}),
                     StackParams(sets=sets, prefer_tower_outside=False))
    assert any(b.tower is not None and b.tower.inside for b in pl.build_plates)
    rep = check_plan(pl)
    tower_checks = [c for s in rep["stacks"] for c in s["checks"] if c["check"].startswith("tower cell")]
    assert tower_checks and all(c["status"] == "PASS" for c in tower_checks)
    assert rep["overall"] == "PASS"


def test_tower_cell_check_rejects_open_regions():
    import manifold3d as mf
    from gridflock.stack_checks import _enclosed_cell
    ring = mf.CrossSection.square((44.0, 44.0)).translate((-22, -22)) - mf.CrossSection.square((40.0, 40.0)).translate((-20, -20))
    assert _enclosed_cell(ring, (0.0, 0.0))
    opened = ring - mf.CrossSection.square((5.0, 50.0)).translate((15, -25))     # one side cut open
    assert not _enclosed_cell(opened, (0.0, 0.0))
    assert not _enclosed_cell(ring, (21.0, 0.0))                                  # centre on the wall


def test_lattice_mirrored_corner_padding_gets_a_prop():
    # 520 x 480, 2 sets, lattice, padding split over both sides (the given alignment): the NW and NE
    # corner pieces (8 mm open-frame padding on opposite sides) share a stack and no rotation lines
    # both paddings up, so the upper piece's 0.8 mm padding wall hangs past the plate below. It
    # needs a prop of at least prop_min_width (it used to be dropped as too thin).
    from gridflock.stacking import _plan_stacks_once, outline_violations
    p = Params.from_dict({**BASE, "plate_size": [520, 480], "bed_size": [256, 256],
                          "segment_strategy": "max", "lightweight_style": 1})
    pl = _plan_stacks_once(p, StackParams(sets=2))
    assert not any("needs a prop but none fits" in w for st in pl.stacks for w in st.warnings)
    assert any(lv.props_pla is not None for st in pl.stacks for lv in st.levels)
    rep = check_plan(pl)
    assert rep["overall"] == "PASS"
    # plan_stacks instead moves all padding to one side: the pieces nest, no prop at all
    pl2 = plan_stacks(p, StackParams(sets=2))
    assert outline_violations(pl2) == 0 and len(pl2.build_plates) <= len(pl.build_plates)
    assert all(lv.props_pla is None for st in pl2.stacks for lv in st.levels)
    assert check_plan(pl2)["overall"] == "PASS"


def test_tower_depth_grows_with_height():
    from gridflock.stacking import bambu_min_tower_depth, tower_fits_cell, tower_size
    sp = StackParams()
    assert tower_size(sp, 85.8) == (26.0, 26.0)
    assert tower_size(sp, 215.4)[1] == pytest.approx(35.4, abs=0.2)   # measured in Bambu Studio
    assert tower_size(sp, 172.2)[1] == pytest.approx(29.6, abs=0.2)
    assert tower_fits_cell(sp, 114.6) and not tower_fits_cell(sp, 229.8)
    assert bambu_min_tower_depth(100) == pytest.approx(20)


def test_tall_plate_moves_tower_outside():
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": [480, 504], "bed_size": [256, 256],
                                       "segment_strategy": "max", "lightweight_style": 1}), StackParams(sets=6))
    for b in pl.build_plates:
        from gridflock.stacking import tower_fits_cell
        if not tower_fits_cell(StackParams(), b.height):
            assert not b.tower.inside and b.tower.depth > 26
    assert check_plan(pl)["overall"] == "PASS"


def test_fast_and_full_checks_agree(dod_plan):
    a, b = check_plan(dod_plan), check_plan(dod_plan, full=True)
    assert a["overall"] == b["overall"] == "PASS" and a["mode"] == "fast" and b["mode"] == "full"


# ---------------------------------------------------------------- stability: max_stack_aspect
def test_aspect_splits_strip_on_same_build_plate():
    # the 255.5 + 24.5 mm split needs the old 0.25 mm bed margin (the strip's aspect is what matters)
    p = Params.from_dict({**DOD, "segment_plan_x": [6, 1], "segment_plan_y": [4, 4, 4]})
    pl = plan_stacks(p, StackParams(sets=6, **OLD_LAYOUT))
    assert len(pl.build_plates) == 1
    assert sorted(st.n for st in pl.stacks) == [9, 9, 18]       # strip 18 -> 2 x 9 siblings
    assert pl.build_plates[0].swaps == 34                       # tallest stack sets the swaps
    for st in pl.stacks:
        assert st.height / min(st.levels[0].plate.desc.size) <= 3.0
    rep = check_plan(pl)
    assert rep["overall"] == "PASS"


def test_aspect_disabled_keeps_tall_strip():
    p = Params.from_dict({**DOD, "segment_plan_x": [6, 1], "segment_plan_y": [4, 4, 4]})
    pl = plan_stacks(p, StackParams(sets=6, max_stack_aspect=0, **OLD_LAYOUT))
    assert sorted(st.n for st in pl.stacks) == [18, 18]


def test_aspect_violation_is_a_warning_not_a_failure():
    # a limit no split can meet without another build plate: keep the stack, warn
    pl = plan_stacks(Params.from_dict(SMALL), StackParams(sets=4, max_stack_aspect=0.05, optimize_segments=False))
    assert len(pl.build_plates) == 1
    assert any("max_stack_aspect" in w for w in pl.warnings)
    rep = check_plan(pl)
    assert rep["overall"] == "PASS"
    asp = [c for s in rep["stacks"] for c in s["checks"] if c["id"] == 13]
    assert asp and all(c["status"] == "WARN" for c in asp)


# ---------------------------------------------------------------- material analysis defaults
def test_part_settings_lip_and_flush_in_3mf(tmp_path):
    cfg = {"name": "small", "out_dir": "o", "params": SMALL, "sets": 2}
    rep = run_job(cfg, base_dir=tmp_path, do_slice=False)
    assert rep["overall"] == "PASS"
    with zipfile.ZipFile(tmp_path / "o" / "small.3mf") as z:
        ms = z.read("Metadata/model_settings.config").decode()
        cfg3 = json.loads(z.read("Metadata/project_settings.config"))
    sep = ms[ms.index('value="separators"'):][:600]
    assert 'key="sparse_infill_density" value="100%"' in sep          # solid separator film
    pl = ms[ms.index('value="plates"'):][:800]
    for k, v in (("sparse_infill_density", "12%"), ("sparse_infill_pattern", "crosshatch"), ("top_shell_layers", "2"),
                 ("ensure_vertical_shell_thickness", "disabled")):
        assert f'key="{k}" value="{v}"' in pl
    # flush (1->2 230, 2->1 700) in the 2x2 matrix
    assert [float(x) for x in cfg3["flush_volumes_matrix"]] == [0, 230, 700, 0]
    # segment_strategy max: bottom lip removed by default
    assert rep["config"]["params"].get("remove_bottom_lip") is None
    from gridflock.job import job_param_defaults
    assert job_param_defaults(SMALL)["remove_bottom_lip"] is True
    assert job_param_defaults({**SMALL, "remove_bottom_lip": False})["remove_bottom_lip"] is False
    assert "remove_bottom_lip" not in job_param_defaults({**BASE, "plate_size": [100, 100]})


def test_slicer_profile_has_no_plate_overrides():
    from gridflock.job import stack_objects
    pl = plan_stacks(Params.from_dict(SMALL), StackParams(sets=2, plate_print_profile="slicer"))
    objs = stack_objects(pl)
    assert objs[0].parts[0].settings is None
    assert objs[0].parts[1].settings == {"sparse_infill_density": "100%"}


def test_plate_top_is_the_printed_height():
    # lattice (plate_top 3.0): the tip cut already exceeds min_edge_land -> no extra tip slice
    pl = plan_stacks(Params.from_dict({**SMALL, "lightweight_style": 1}), StackParams(sets=2))
    assert pl.tip_slice == 0 and pl.plate_height == pytest.approx(3.0)
    pl = plan_stacks(Params.from_dict({**SMALL, "plate_top": 3.4}), StackParams(sets=2))
    assert pl.plate_height == pytest.approx(3.4)
    assert check_plan(pl)["overall"] == "PASS"


def test_custom_stack_universal_piece_and_order():
    import dataclasses
    from gridflock import build_segment
    from gridflock.job import custom_pieces
    from gridflock.stacking import plan_custom_stack
    # the adhoc 480 x 504 re-split (177 | 126 | 177 x 168 | 168 | 168): fits 236 mm with bed_margin 10
    p = Params.from_dict({**BASE, "plate_size": [480, 504], "bed_size": [256, 256], "remove_bottom_lip": True,
                          "segment_strategy": "max", "segment_bed_margin": 20,
                          "segment_plan_x": [4, 3, 4], "segment_plan_y": [4, 4, 4]})
    spec = {"pieces": [{"segi": [0, 0], "count": 2, "connector": [False, True, False, False]},
                       {"segi": [1, 1], "count": 1}, {"segi": [1, 0], "count": 1}]}
    pieces = custom_pieces(p, spec)
    u, d00 = pieces[0][0], [d for d in plan(p) if d.segi == (0, 0)][0]
    a, b = build_segment(d00, p), build_segment(u, p)
    m = a ^ a.mirror((0, 1, 0))                        # universal == (0,0) ∩ its y-mirror
    assert abs(b.volume() + m.volume() - 2 * (b ^ m).volume()) < 1e-6
    pl = plan_custom_stack(pieces, p, StackParams())
    st = pl.stacks[0]
    assert [lv.plate.desc.segi for lv in st.levels] == [(0, 0), (0, 0), (1, 1), (1, 0)]
    assert len(pl.build_plates) == 1 and pl.build_plates[0].tower is not None
    assert check_plan(pl)["overall"] == "PASS"


def test_no_outline_overhang_dod(dod_plan):
    # mirror-image corner pieces (SW- vs NW-rounded): the upper ones get the lower one's rounded
    # corner too, so no plate or separator edge stands past the plate below (was 3.2 mm2 per corner)
    st = dod_plan.stacks[0]   # the 234.5 mm east column: corner pieces rounded SE / NE
    assert [lv.plate.desc.segi for lv in st.levels] == [(1, 1)] * 6 + [(1, 0)] * 6 + [(1, 2)] * 6
    assert all(lv.plate.desc.round_corners == ("SE",) for lv in st.levels[12:])
    assert all(lv.plate.desc.round_corners == () for lv in st.levels[:12])
    rep = check_plan(dod_plan)
    for cs in rep["stacks"]:
        for c in cs["checks"]:
            if "within the outline below" in c["check"]:
                assert c["status"] == "PASS" and c["outside_mm2"] < 1e-6, (cs["name"], c)
    assert max(lv.info.get("outside_lower_outline_area", 0) for s_ in dod_plan.stacks for lv in s_.levels) < 1e-6


# ---------------------------------------------------------------- corner lift: bed margin, brim, tower beside
def _tower_rect(t):
    import manifold3d as mf
    return mf.CrossSection.square((t.width + 2 * t.brim, t.depth + 2 * t.brim)).translate(
        (t.corner[0] - t.brim, t.corner[1] - t.brim))


def test_tower_outside_when_the_bed_has_room(dod_plan):
    from gridflock.stack_checks import _brim_zone, _tower_edge_gap
    sp = dod_plan.stack_params
    assert sp.prefer_tower_outside and sp.tower_cell is None
    t = dod_plan.build_plates[0].tower
    assert not t.inside
    assert _tower_edge_gap(t, sp) >= sp.bed_margin - 1e-9          # tower keeps the bed margin too
    for st in dod_plan.stacks:                                      # and stays off every brim (+ 1 mm)
        assert area(_tower_rect(t) ^ _brim_zone(st.levels[0].plate.manifold, sp)) < 1e-9
    b4 = [c for c in dod_report_for(dod_plan)["build_plates"][0]["checks"] if c["id"] == "B4"][0]
    assert b4["status"] == "PASS" and not b4["inside_cell"]


def dod_report_for(pl):
    return check_plan(pl)


def test_tower_falls_back_to_a_cell_column_without_room():
    # one 236 x 236 stack fills the bed minus bed_margin: no room beside it, the tower goes into a
    # free cell column
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": [236, 236], "bed_size": [256, 256],
                                       "segment_strategy": "max"}), StackParams(sets=3))
    assert len(pl.build_plates) == 1 and len(pl.stacks) == 1
    t = pl.build_plates[0].tower
    assert t.inside and t.host == pl.stacks[0].name
    assert check_plan(pl)["overall"] == "PASS"


def test_explicit_tower_cell_wins_over_outside():
    p = Params.from_dict({**SMALL})
    assert not plan_stacks(p, StackParams(sets=2)).build_plates[0].tower.inside
    pl = plan_stacks(p, StackParams(sets=2, tower_cell=(0, 0)))
    t = pl.build_plates[0].tower
    assert t.inside and t.cell_index == (0, 0)
    assert check_plan(pl)["overall"] == "PASS"


def test_object_settings_carry_the_brim(tmp_path):
    from gridflock.job import DEFAULT_OBJECT_SETTINGS, object_settings_for, stack_objects
    s = object_settings_for(StackParams())
    assert s["brim_type"] == "outer_only" and s["brim_width"] == "5" and s["brim_object_gap"] == "0"
    assert s["interface_shells"] == DEFAULT_OBJECT_SETTINGS["interface_shells"]
    assert object_settings_for(StackParams(brim_width=0))["brim_type"] == "no_brim"
    pl = plan_stacks(Params.from_dict(SMALL), StackParams(sets=2, brim_width=3.5))
    assert all(o.settings["brim_width"] == "3.5" for o in stack_objects(pl))
    cfg = {"name": "small", "out_dir": "o", "params": SMALL, "sets": 2}
    run_job(cfg, base_dir=tmp_path, do_slice=False)
    with zipfile.ZipFile(tmp_path / "o" / "small.3mf") as z:
        ms = z.read("Metadata/model_settings.config").decode()
    n_obj = ms.count("<object ")
    assert n_obj >= 1
    for k, v in (("brim_type", "outer_only"), ("brim_width", "5"), ("brim_object_gap", "0")):
        assert ms.count(f'key="{k}" value="{v}"') == n_obj, k


@pytest.mark.parametrize("printer,size,sets", [("p2s", (280, 504), 6), ("p2s", (480, 504), 2), ("p2s", (275, 307), 1),
                                               ("a1-mini", (352, 176), 3), ("x1-carbon", (504, 252), 1)])
def test_no_plate_within_bed_margin_of_the_edge(printer, size, sets):
    sp = StackParams.for_printer(printer, sets=sets)
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": list(size), "bed_size": list(sp.bed_size),
                                       "segment_strategy": "max"}), sp)
    W, D = sp.bed_size
    for st in pl.stacks:
        for lv in st.levels:
            b = lv.plate.manifold.bounding_box()
            assert min(b[0], b[1], W - b[3], D - b[4]) >= sp.bed_margin - 1e-6, (st.name, lv.index, b)
    for b in pl.build_plates:
        t = b.tower
        if t is not None and not t.inside:
            x0, y0 = t.corner[0] - t.brim, t.corner[1] - t.brim
            x1, y1 = t.corner[0] + t.width + t.brim, t.corner[1] + t.depth + t.brim
            assert min(x0, y0, W - x1, D - y1) >= sp.bed_margin - 1e-6
    assert check_plan(pl)["overall"] == "PASS"


def test_close_stacks_warn_that_brims_merge():
    # kallax 275 x 307: nine stacks fit ONE build plate only 5 mm apart; fewest build plates wins,
    # the merged brims are a warning, not a failure
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": [275, 307], "bed_size": [256, 256],
                                       "segment_strategy": "max"}), StackParams(sets=1))
    assert len(pl.build_plates) == 1
    rep = check_plan(pl)
    assert rep["overall"] == "PASS"
    b1 = [c for c in rep["build_plates"][0]["checks"] if c["id"] == "B1"]
    assert [c["status"] for c in b1] == ["PASS", "WARN"]


def test_tower_on_the_bed_edge_fails_b4(dod_plan):
    import copy
    import dataclasses
    pl = copy.copy(dod_plan)
    b = copy.copy(pl.build_plates[0])
    b.tower = dataclasses.replace(b.tower, corner=(2.0, 2.0), centre=(15.0, 15.0))
    pl.build_plates = [b]
    b4 = [c for c in check_plan(pl)["build_plates"][0]["checks"] if c["id"] == "B4"][0]
    assert b4["status"] == "FAIL" and b4["edge_gap"] == pytest.approx(1.0)


def test_negative_offset_of_slivers_is_empty():
    # manifold's negative offset of 3e-9 mm wide slivers returned a large region (check 5 failed
    # on a clean 520 x 480 lattice stack); stacking.offset drops them first
    import manifold3d as mf
    from gridflock.stacking import offset
    a = mf.CrossSection.square((40.0, 40.0)).translate((157.8, 13.3))
    b = mf.CrossSection.square((40.0 - 3e-9, 40.0 - 3e-9)).translate((157.8 + 3e-9, 13.3 + 3e-9))
    assert area(offset(a - b, -3.0)) < 1e-9


def test_gcode_brim_layers_are_recorded(tmp_path):
    from gridflock.job import analyse_gcode
    g = tmp_path / "x.gcode"
    g.write_text("T0\n; Z_HEIGHT: 0.2\n; FEATURE: Brim\nG1 X10 Y10\nG1 X20 Y10 E1\n"
                 "; FEATURE: Outer wall\nG1 X30 Y10 E1\n; Z_HEIGHT: 0.4\n; FEATURE: Brim\nG1 X30 Y20 E1\n")
    a = analyse_gcode(g)
    assert a["brim_layers"] == {(0.2, 0): 1, (0.4, 0): 1}
    assert a["brim_segments"][0] == (10.0, 10.0, 20.0, 10.0)


def test_mirrored_padding_prefers_nesting_over_aspect():
    # A1 mini 352 x 176, 3 sets (printer matrix "full"): with the split padding the corner pieces
    # need a prop, whose 0.6 mm channel Bambu bridged lengthwise in PETG (90 mm, slice FAIL). All
    # padding on one side nests them; the 3.07 aspect that costs is only a warning.
    from gridflock.stacking import outline_violations
    sp = StackParams.for_printer("a1-mini", sets=3)
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": [352, 176], "bed_size": [180, 180],
                                       "segment_strategy": "max", "remove_bottom_lip": True}), sp)
    assert len(pl.build_plates) == 1 and outline_violations(pl) == 0
    assert all(lv.props_pla is None for st in pl.stacks for lv in st.levels)
    assert check_plan(pl)["overall"] == "PASS"


@pytest.mark.parametrize("size,sets", [((275.5, 307.5), 1), ((280.5, 504), 6)])
def test_quarter_mm_pieces_keep_stack_spacing(size, sets):
    # half-mm drawers give x.xx5 centres: rounding them to 0.01 mm put stacks 4.995 mm apart (B1 FAIL)
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": list(size), "bed_size": [256, 256],
                                       "segment_strategy": "max"}), StackParams(sets=sets))
    assert check_plan(pl)["overall"] == "PASS"
