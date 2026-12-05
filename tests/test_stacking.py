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
    # optimizer: [4,4,4] rows fit ONE build plate; biggest pieces first -> [6,1] (255.5 mm), and
    # max_stack_aspect 3 splits the 24.5 mm strip (aspect 3.5) into two 9-plate stacks
    assert pl.segmentation["plan_x"] == [6, 1] and pl.segmentation["plan_y"] == [4, 4, 4]
    assert len(pl.build_plates) == 1
    assert sorted(st.n for st in pl.stacks) == [9, 9, 18]
    assert sorted(st.stack_rotation for st in pl.stacks) == [0, 90, 90]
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
    t = bpl.tower
    assert t.inside and t.keepout_square >= 26 + 2 + 3
    host = [st for st in pl.stacks if st.tower is t]
    assert len(host) == 1 and host[0].name == t.host


def test_dod_search_table(dod_plan):
    s = dod_plan.summary()
    cands = s["segmentation_search"]
    assert cands[0]["chosen"] and cands[0]["build_plates"] == 1
    greedy = [c for c in cands if c["plan_x"] == [6, 1] and c["plan_y"] == [6, 6]][0]
    assert all("max_aspect" in c and "aspect_violations" in c for c in cands)
    assert greedy["build_plates"] == 2  # 255.5 + 24.5 > 256: the [6,6] split needs two build plates
    assert all(c["build_plates"] >= 1 for c in cands)
    assert s["build_plates"][0]["tower"]["inside_cell"]


def test_no_optimizer_keeps_greedy_split():
    pl = plan_stacks(Params.from_dict(DOD), StackParams(sets=1, optimize_segments=False))
    assert pl.segmentation["plan_y"] == [6, 6] and len(pl.build_plates) == 2
    assert check_plan(pl)["overall"] == "PASS"


def test_pack_stacks():
    sp = StackParams()
    b = pack_stacks([(255.5, 168, True, 18), (24.5, 168, False, 18)], sp)
    assert len(b) == 1 and sorted(i[3] for i in b[0]["items"]) == [0, 90]
    b = pack_stacks([(255.5, 252, True, 12), (24.5, 252, False, 12)], sp)
    assert len(b) == 2 and b[1]["tower_box"] is not None  # strip-only plate reserves tower space
    with pytest.raises(ValueError):
        pack_stacks([(300, 10, True, 1)], sp)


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
    # 252 x 504: the two 6x6 segments are 180-degree copies of each other (one class, no corner mismatch)
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": [252, 504], "bed_size": [256, 256],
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
    # 680 = 16 cells + 8 mm padding: a 6-cell + 4 mm segment (256 mm) must not be planned on a
    # bed that only allows 255.5 mm (bed_margin 0.25 per side)
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": [680, 504], "bed_size": [256, 256],
                                       "segment_strategy": "max"}), StackParams(sets=1))
    assert all(max(st.levels[0].plate.desc.size) <= 255.5 + 1e-9 for st in pl.stacks)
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
    pl = plan_stacks(Params.from_dict({**BASE, "plate_size": list(size), "bed_size": [256, 256],
                                       "segment_strategy": "max", "lightweight_style": 1}), StackParams(sets=sets))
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
    p = Params.from_dict({**DOD, "segment_plan_x": [6, 1], "segment_plan_y": [4, 4, 4]})
    pl = plan_stacks(p, StackParams(sets=6))
    assert len(pl.build_plates) == 1
    assert sorted(st.n for st in pl.stacks) == [9, 9, 18]       # strip 18 -> 2 x 9 siblings
    assert pl.build_plates[0].swaps == 34                       # tallest stack sets the swaps
    for st in pl.stacks:
        assert st.height / min(st.levels[0].plate.desc.size) <= 3.0
    rep = check_plan(pl)
    assert rep["overall"] == "PASS"


def test_aspect_disabled_keeps_tall_strip():
    p = Params.from_dict({**DOD, "segment_plan_x": [6, 1], "segment_plan_y": [4, 4, 4]})
    pl = plan_stacks(p, StackParams(sets=6, max_stack_aspect=0))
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
    p = Params.from_dict({**BASE, "plate_size": [480, 504], "bed_size": [256, 256], "remove_bottom_lip": True})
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
    st = dod_plan.stacks[0]
    assert [lv.plate.desc.segi for lv in st.levels] == [(0, 1)] * 6 + [(0, 0)] * 6 + [(0, 2)] * 6
    assert all(lv.plate.desc.round_corners == ("SW",) for lv in st.levels[12:])
    assert all(lv.plate.desc.round_corners == () for lv in st.levels[:12])
    rep = check_plan(dod_plan)
    for cs in rep["stacks"]:
        for c in cs["checks"]:
            if "within the outline below" in c["check"]:
                assert c["status"] == "PASS" and c["outside_mm2"] < 1e-6, (cs["name"], c)
    assert max(lv.info.get("outside_lower_outline_area", 0) for s_ in dod_plan.stacks for lv in s_.levels) < 1e-6
