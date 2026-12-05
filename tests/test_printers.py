"""Printer registry (gridflock.printers) and its use by the engine / exporter."""
import json
import zipfile

import pytest

from gridflock import export3mf as ex
from gridflock.job import printer_export
from gridflock.params import Params
from gridflock.printers import VERIFIED, available_printers, get_printer, load_printers, unavailable_printers
from gridflock.stack_checks import check_plan
from gridflock.stacking import StackParams, pack_stacks, plan_stacks

BASE = {"connector_intersection_puzzle": False, "numbering": False, "segment_strategy": "max"}


def test_registry_lists_bambu_04_machines():
    reg = load_printers()
    for i in ("p2s", "p1s", "p1p", "x1", "x1-carbon", "x1e", "a1", "a1-mini", "h2d", "h2s"):
        assert i in reg, i
    for p in reg.values():
        assert p.machine.startswith("Bambu Lab ") and p.machine.endswith(" 0.4 nozzle")
        assert p.bed_size[0] > 0 and p.printable_height > 0


def test_p2s_matches_the_former_hard_wired_values():
    p = get_printer("p2s")
    assert (p.machine, p.process, p.pla, p.petg) == (ex.DEFAULT_PRINTER, ex.DEFAULT_PROCESS, *ex.DEFAULT_FILAMENTS)
    assert p.bed_size == (256.0, 256.0) and p.max_height == 256.0 and p.keepouts() == ()
    assert p.wrapping_exclude_area == (153.0, 235.0, 216.0, 256.0)   # recorded, not reserved
    assert p.bed_type == "Textured PEI Plate" and p.extruders == 1 and not p.multi_nozzle
    # StackParams() literals are the P2S
    assert StackParams.for_printer("p2s") == StackParams()


def test_presets_resolved_by_compatible_printers():
    a1m = get_printer("Bambu Lab A1 mini")
    assert (a1m.process, a1m.pla, a1m.petg) == ("0.20mm Standard @BBL A1M", "Bambu PLA Basic @BBL A1M",
                                                "Bambu PETG Basic @BBL A1M 0.4 nozzle")
    assert a1m.bed_size == (180.0, 180.0) and a1m.max_height == 180.0
    assert a1m.head_wrap_detect_zone == (156.0, 152.0, 180.0, 180.0)   # soft zone: not a keep-out
    assert a1m.keepouts() == ()
    p1s = get_printer("p1s")
    assert (p1s.process, p1s.pla, p1s.petg) == ("0.20mm Standard @BBL X1C", "Bambu PLA Basic @BBL P1S 0.4 nozzle",
                                                "Bambu PETG Basic @BBL X1C")
    assert get_printer("x1").pla == "Bambu PLA Basic @BBL X1"
    for p in load_printers().values():
        if p.usable:   # every named preset exists and flattens
            for kind, name in (("machine", p.machine), ("process", p.process), ("filament", p.pla), ("filament", p.petg)):
                ex._PresetIndex(ex.find_profiles_dir()).flatten(kind, name)


def test_x1_family_bed_exclude_area_is_a_keepout():
    for i in ("x1", "x1-carbon", "x1e", "p1s"):
        p = get_printer(i)
        assert p.bed_exclude_areas == ((0.0, 0.0, 18.0, 28.0),)
        assert p.keepouts() == ((0.0, 0.0, 18.0, 28.0),)
        assert p.max_height == 250.0


def test_dual_nozzle_reach_and_height():
    h = get_printer("h2d")
    assert h.extruders == 2 and h.multi_nozzle
    assert h.extruder_printable_areas == ((0.0, 0.0, 325.0, 320.0), (25.0, 0.0, 350.0, 320.0))
    assert h.keepouts() == ((0.0, 0.0, 25.0, 320.0), (325.0, 0.0, 350.0, 320.0))
    assert h.max_height == 320.0   # lower of the two nozzles
    assert get_printer("h3c").multi_nozzle   # hotend changer


def test_p1p_has_no_pla_basic_and_is_not_offered():
    p = get_printer("p1p")
    assert p.pla is None and not p.usable
    assert "PLA Basic" in unavailable_printers()["p1p"]


def test_dropdown_only_verified_usable_single_nozzle():
    av = available_printers()
    assert av[0].id == "p2s"
    assert [p.id for p in av] == [i for i in VERIFIED if i in load_printers()]
    assert all(p.usable and not p.multi_nozzle for p in av)


def test_printer_export_presets():
    e = printer_export("a1-mini")
    assert e == {"printer": "Bambu Lab A1 mini 0.4 nozzle", "process": "0.20mm Standard @BBL A1M",
                 "filaments": ["Bambu PLA Basic @BBL A1M", "Bambu PETG Basic @BBL A1M 0.4 nozzle"],
                 "bed_type": "Textured PEI Plate"}
    assert printer_export("h2d")["filament_map"] == [1, 2]
    with pytest.raises(ValueError):
        printer_export("p1p")


def test_from_dict_printer_and_overrides():
    sp = StackParams.from_dict({"printer": "a1-mini", "sets": 2, "bed_margin": 1.0})
    assert sp.bed_size == (180.0, 180.0) and sp.max_height == 180.0 and sp.sets == 2 and sp.bed_margin == 1.0
    sp = StackParams.from_dict({"printer": "x1", "keepouts": []})
    assert sp.keepouts == ()


def test_packer_keeps_stacks_and_tower_out_of_keepouts():
    sp = StackParams.for_printer("x1-carbon")
    # a stack without a free cell next to the excluded corner: stack (incl. its brim) and tower
    # must avoid it, the tower also keeps bed_margin from the bed edge
    bins = pack_stacks([(230.0, 100.0, False, 3, 15.0)], sp)
    (i, cx, cy, rot), = bins[0]["items"]
    w, h = (230.0, 100.0) if rot == 0 else (100.0, 230.0)
    box = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
    z = sp.keepouts[0]
    for r, c in ((box, sp.stack_keepout_clearance), (bins[0]["tower_box"], sp.keepout_clearance)):
        assert r[2] + c <= z[0] + 1e-9 or r[0] >= z[2] + c - 1e-9 or r[3] + c <= z[1] + 1e-9 or r[1] >= z[3] + c - 1e-9
    assert sp.stack_keepout_clearance >= sp.brim_width + 1
    tb = bins[0]["tower_box"]
    assert min(tb[0], tb[1], sp.bed_size[0] - tb[2], sp.bed_size[1] - tb[3]) >= sp.bed_margin - 1e-9


def test_x1_plan_avoids_excluded_corner():
    p = Params.from_dict({**BASE, "plate_size": [504, 252], "bed_size": [256, 256]})
    pl = plan_stacks(p, StackParams.for_printer("x1-carbon", sets=1))
    rep = check_plan(pl)
    assert rep["overall"] == "PASS"
    b7 = [c for b in rep["build_plates"] for c in b["checks"] if c["id"] == "B7"]
    assert b7 and all(c["status"] == "PASS" for c in b7)


def test_a1_mini_plan_fits_small_bed():
    p = Params.from_dict({**BASE, "plate_size": [280, 504], "bed_size": [180, 180]})
    pl = plan_stacks(p, StackParams.for_printer("a1-mini", sets=1))
    assert check_plan(pl)["overall"] == "PASS"
    for st in pl.stacks:
        assert max(st.levels[0].plate.desc.size) <= 180 - 0.5


def test_filament_map_written_per_plate(tmp_path):
    import numpy as np
    v = np.array([[0, 0, 0], [10, 0, 0], [0, 10, 0], [0, 0, 10]], float)
    f = np.array([[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]])
    obj = ex.StackObject("o", [ex.Part("a", v, f, 1), ex.Part("b", v + [20, 0, 0], f, 2)])
    pr = get_printer("h2d")
    path = ex.write_bambu_3mf(tmp_path / "x.3mf", [[obj]], filament_names=[pr.pla, pr.petg], printer=pr.machine,
                              process=pr.process, filament_map=[1, 2])
    z = zipfile.ZipFile(path)
    cfg = json.loads(z.read("Metadata/project_settings.config"))
    assert cfg["filament_map"] == ["1", "2"] and cfg["filament_map_mode"] == "Manual"
    ms = z.read("Metadata/model_settings.config").decode()
    assert '<metadata key="filament_map_mode" value="Manual"/>' in ms
    assert '<metadata key="filament_maps" value="1 2"/>' in ms
