"""Tests for gridflock.export3mf.

Tests that need the Bambu Studio profile library or the Bambu Studio binary are skipped when
they are not installed.
"""

from __future__ import annotations

import json
import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import numpy as np
import pytest

from gridflock.export3mf import (
    MIXED_PLA_PETG_DEFAULTS,
    Part,
    StackObject,
    build_project_settings,
    find_profiles_dir,
    plate_origin,
    write_bambu_3mf,
    write_part_stls,
)

BAMBU = Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")
CORE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
PPATH = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}path"


def _have_profiles() -> bool:
    try:
        find_profiles_dir()
        return True
    except FileNotFoundError:
        return False


needs_profiles = pytest.mark.skipif(not _have_profiles(), reason="Bambu Studio profiles not installed")
needs_bambu = pytest.mark.skipif(not (BAMBU.exists() and _have_profiles()), reason="Bambu Studio not installed")


def box(x0, y0, z0, x1, y1, z1):
    v = np.array([[x, y, z] for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)], dtype=float)
    # vertex index = 4*ix + 2*iy + iz ; outward-facing triangles
    f = np.array([
        [0, 1, 3], [0, 3, 2],  # x = x0
        [4, 6, 7], [4, 7, 5],  # x = x1
        [0, 4, 5], [0, 5, 1],  # y = y0
        [2, 3, 7], [2, 7, 6],  # y = y1
        [0, 2, 6], [0, 6, 4],  # z = z0
        [1, 5, 7], [1, 7, 3],  # z = z1
    ])
    return v, f


def ring(size, z0, h, hole):
    """Square slab with a square through-hole (hole = x0, y0, w in object coords), one manifold."""
    m3 = pytest.importorskip("manifold3d")
    hx, hy, hw = hole
    s = m3.Manifold.cube([size, size, h]).translate([-size / 2, -size / 2, z0])
    s = s - m3.Manifold.cube([hw, hw, h + 2]).translate([hx, hy, z0 - 1])
    mesh = s.to_mesh()
    return np.asarray(mesh.vert_properties)[:, :3].astype(float), np.asarray(mesh.tri_verts).astype(np.int64)


HOLE = (5.0, 5.0, 40.0)


def stack(name, levels=2, size=100.0, plate_h=4.0, sep_h=0.4):
    parts, z = [], 0.0
    for i in range(levels):
        parts.append(Part(f"plate{i + 1}", *ring(size, z, plate_h, HOLE), filament=1))
        z += plate_h
        if i < levels - 1:
            parts.append(Part(f"separator{i + 1}", *ring(size, z, sep_h, HOLE), filament=2,
                              settings={"wall_loops": 1}))
            z += sep_h
    return StackObject(name, parts)


# --------------------------------------------------------------------------------------- unit

def test_plate_origin_matches_bambu_grid():
    # cols = compute_colum_count(n): 1->1, 2->2, 3->2, 4->2, 5->3 ; stride = 256 * 1.2
    assert plate_origin(0, 1) == (0.0, 0.0)
    assert plate_origin(1, 2) == pytest.approx((307.2, 0.0))
    assert plate_origin(2, 3) == pytest.approx((0.0, -307.2))
    assert plate_origin(2, 5) == pytest.approx((614.4, 0.0))
    assert plate_origin(3, 5) == pytest.approx((0.0, -307.2))


def test_write_part_stls(tmp_path):
    trimesh = pytest.importorskip("trimesh")
    obj = stack("s")
    paths = write_part_stls(tmp_path, obj)
    assert [p.name for p in paths] == ["s_01_plate1_f1.stl", "s_02_separator1_f2.stl", "s_03_plate2_f1.stl"]
    m = trimesh.load(paths[1])
    assert m.bounds[0][2] == pytest.approx(4.0) and m.bounds[1][2] == pytest.approx(4.4)
    assert m.is_watertight and m.volume > 0


@needs_profiles
def test_bad_filament_index_rejected(tmp_path):
    v, f = box(0, 0, 0, 1, 1, 1)
    with pytest.raises(ValueError):
        write_bambu_3mf(tmp_path / "x.3mf", [[StackObject("o", [Part("p", v, f, filament=3)])]])


@needs_profiles
def test_project_settings_shape():
    cfg = build_project_settings(n_plates=3, prime_tower_xy=[(10, 20), None, (30, 40)], prime_tower_width=25)
    n = len(cfg["filament_settings_id"])
    assert n == 2
    assert cfg["printer_settings_id"] == "Bambu Lab P2S 0.4 nozzle"
    assert cfg["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert "P2S" in cfg["machine_start_gcode"]  # include templates were resolved
    assert len(cfg["filament_self_index"]) == len(cfg["filament_extruder_variant"])  # filament_variant_lengths_valid
    assert len(cfg["flush_volumes_matrix"]) == n * n
    assert len(cfg["flush_volumes_vector"]) == 2 * n
    assert len(cfg["different_settings_to_system"]) == n + 2
    assert cfg["wipe_tower_x"] == ["10", "15", "30"] and cfg["wipe_tower_y"] == ["20", "220", "40"]
    assert cfg["prime_tower_width"] == "25" and cfg["prime_tower_rib_wall"] == "0"
    # every overridden preset key must be listed, or the GUI resets it to the system value
    assert {"prime_tower_width", "prime_tower_rib_wall"} <= set(cfg["different_settings_to_system"][0].split(";"))
    assert cfg["filament_type"] == ["PLA", "PETG"]


@needs_profiles
def test_mixed_pla_petg_defaults_applied_and_overridable():
    cfg = build_project_settings()  # PLA + PETG -> MIXED_PLA_PETG_DEFAULTS
    assert cfg["nozzle_temperature"] == ["230"] * 3 + ["250"] * 3  # PLA 230 (wiki), PETG preset default
    assert cfg["textured_plate_temp"] == ["60", "60"] and cfg["textured_plate_temp_initial_layer"] == ["60", "60"]
    assert cfg["filament_max_volumetric_speed"][3:] == ["10"] * 3
    assert cfg["flush_volumes_matrix"] == ["0", "230", "700", "0"]
    assert cfg["flush_into_infill"] == "0" and cfg["flush_into_objects"] == "0"
    assert cfg["curr_bed_type"] == MIXED_PLA_PETG_DEFAULTS["bed_type"]
    diff = cfg["different_settings_to_system"]
    assert "nozzle_temperature" in diff[1].split(";") and "nozzle_temperature" not in diff[2].split(";")
    assert "filament_max_volumetric_speed" in diff[2].split(";")

    cfg = build_project_settings(filament_settings=[{"nozzle_temperature": 225}, None],
                                 flush_volumes={(2, 1): 500}, extra_settings={"flush_into_infill": True})
    assert cfg["nozzle_temperature"][:3] == ["225"] * 3 and cfg["textured_plate_temp"] == ["60", "60"]
    assert cfg["flush_volumes_matrix"] == ["0", "230", "500", "0"] and cfg["flush_into_infill"] == "1"

    plain = build_project_settings(material_defaults=None)
    assert plain["nozzle_temperature"][:3] == ["220"] * 3 and plain["textured_plate_temp"] == ["55", "70"]
    support = build_project_settings(filament_names=["Bambu PLA Basic @BBL P2S", "Bambu Support For PLA @BBL P2S"])
    assert support["nozzle_temperature"][:3] == ["220"] * 3  # 'auto' only for PLA + PETG


@needs_profiles
def test_archive_structure(tmp_path):
    out = write_bambu_3mf(tmp_path / "t.3mf", [[stack("A")], [stack("B", levels=3)], [stack("C")]],
                          plate_names=["a", "b", "c"])
    z = zipfile.ZipFile(out)
    names = set(z.namelist())
    for n in ("[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model", "3D/_rels/3dmodel.model.rels",
              "Metadata/model_settings.config", "Metadata/project_settings.config"):
        assert n in names
    model = ET.fromstring(z.read("3D/3dmodel.model"))
    app = [m.text for m in model.iter(f"{CORE}metadata") if m.get("name") == "Application"]
    assert app and app[0].startswith("BambuStudio-")
    items = {i.get("objectid"): [float(t) for t in i.get("transform").split()] for i in model.iter(f"{CORE}item")}
    ms = ET.fromstring(z.read("Metadata/model_settings.config"))
    objs = ms.findall("object")
    assert [o.find("metadata[@key='name']").get("value") for o in objs] == ["A", "B", "C"]
    for o in objs:
        parts = o.findall("part")
        assert all(p.get("subtype") == "normal_part" for p in parts)
        ext = [p.find("metadata[@key='extruder']").get("value") for p in parts]
        names_ = [p.find("metadata[@key='name']").get("value") for p in parts]
        assert ext == ["2" if n.startswith("separator") else "1" for n in names_]
        # every part id is a component of the root object
        root = next(r for r in model.iter(f"{CORE}object") if r.get("id") == o.get("id"))
        comp_ids = [c.get("objectid") for c in root.iter(f"{CORE}component")]
        assert comp_ids == [p.get("id") for p in parts]
        assert all(c.get(PPATH).startswith("/3D/Objects/") for c in root.iter(f"{CORE}component"))
    plates = ms.findall("plate")
    assert len(plates) == 3
    for i, (p, o) in enumerate(zip(plates, objs)):
        inst = p.findall("model_instance")
        assert [m.find("metadata[@key='object_id']").get("value") for m in inst] == [o.get("id")]
        ox, oy = plate_origin(i, 3)
        tx, ty, tz = items[o.get("id")][9:12]
        assert (tx, ty, tz) == pytest.approx((ox + 128.0, oy + 128.0, 0.0))  # object centred at 0,0
    cfg = json.loads(z.read("Metadata/project_settings.config"))
    assert len(cfg["wipe_tower_x"]) == 3


# --------------------------------------------------------------------------- Bambu Studio CLI

def _gcode_summary(path: Path):
    """Active tool per layer for object extrusions + prime tower XY bbox for layers z >= 1 mm."""
    tool, z, feat, x, y = None, 0.0, None, None, None
    tools_by_z: dict[float, set] = {}
    tower = [1e9, 1e9, -1e9, -1e9]
    for line in path.read_text(errors="replace").splitlines():
        s = line.strip()
        if s.startswith("; Z_HEIGHT:"):
            z = round(float(s.split(":")[1]), 3)
        elif s.startswith("; FEATURE:"):
            feat = s.split(":", 1)[1].strip()
        elif (m := re.match(r"^T(\d+)\b", s)) and int(m.group(1)) < 1000:
            tool = int(m.group(1))
        elif s.startswith(("G1 ", "G2 ", "G3 ")):
            code = s.split(";")[0]
            mx, my, me = (re.search(rf"{a}(-?[\d.]+)", code) for a in "XYE")
            nx = float(mx.group(1)) if mx else x
            ny = float(my.group(1)) if my else y
            if me and (mx or my) and float(me.group(1)) > 0 and x is not None and feat:
                if feat == "Prime tower":
                    if z >= 1.0:
                        tower = [min(tower[0], x, nx), min(tower[1], y, ny), max(tower[2], x, nx), max(tower[3], y, ny)]
                elif feat not in ("Custom", "Flush", "Undefined", "Skirt", "Brim"):
                    tools_by_z.setdefault(z, set()).add(tool)
            x, y = nx, ny
    return tools_by_z, tower


@needs_bambu
def test_bambu_cli_slices_with_per_part_filaments(tmp_path):
    src = write_bambu_3mf(
        tmp_path / "stacks.3mf", [[stack("A")], [stack("B", levels=3)], [stack("C")]],
        # hole spans x/y 133..173 on the bed; the tower + 2 mm brim keeps >= 3 mm from its walls
        # (with the default 3 mm brim Bambu aborts with "gcode path conflicts ... WipeTower").
        prime_tower_xy=[(138.0, 138.0), (140.0, 136.0), (139.0, 136.0)], prime_tower_width=20.0, prime_tower_brim_width=2.0,
    )
    out = tmp_path / "out"
    out.mkdir()
    r = subprocess.run([str(BAMBU), "--slice", "0", "--export-3mf", "sliced.3mf", "--outputdir", str(out), str(src)],
                       capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    res = json.loads((out / "result.json").read_text())
    assert res["return_code"] == 0
    plates = {p["id"]: p for p in res["sliced_plates"]}
    assert [o["name"] for o in plates[1]["objects"]] == ["A"]
    assert [o["name"] for o in plates[2]["objects"]] == ["B"]
    assert [o["name"] for o in plates[3]["objects"]] == ["C"]
    assert plates[1]["filament_change_times"] == 2 and plates[2]["filament_change_times"] == 4
    # object centred on its plate (bbox x/y are virtual-bed coordinates)
    assert plates[1]["objects"][0]["bbox"]["x"] == pytest.approx(78.0, abs=0.01)
    assert plates[2]["objects"][0]["bbox"]["x"] == pytest.approx(307.2 + 78.0, abs=0.01)
    assert plates[3]["objects"][0]["bbox"]["x"] == pytest.approx(78.0, abs=0.01)  # second row
    assert plates[3]["objects"][0]["bbox"]["y"] == pytest.approx(-307.2 + 78.0, abs=0.01)

    seps = {1: [(4.0, 4.4)], 2: [(4.0, 4.4), (8.4, 8.8)], 3: [(4.0, 4.4)]}
    towers = {1: (138.0, 138.0), 2: (140.0, 136.0), 3: (139.0, 136.0)}
    for pid in (1, 2, 3):
        tools_by_z, tower = _gcode_summary(out / f"plate_{pid}.gcode")
        assert tools_by_z
        for z, tools in tools_by_z.items():
            in_sep = any(lo < z <= hi + 1e-6 for lo, hi in seps[pid])
            assert tools == ({1} if in_sep else {0}), (pid, z, tools)
        x0, y0 = towers[pid]
        assert tower[0] == pytest.approx(x0, abs=0.05) and tower[1] == pytest.approx(y0, abs=0.05)
        assert tower[2] - tower[0] == pytest.approx(20.0, abs=0.05)


@needs_bambu
def test_bambu_reexport_keeps_parts_plates_and_filaments(tmp_path):
    src = write_bambu_3mf(tmp_path / "s.3mf", [[stack("A")], [stack("B", levels=3)]], plate_names=["one", "two"])
    out = tmp_path / "out"
    out.mkdir()
    r = subprocess.run([str(BAMBU), "--export-3mf", "re.3mf", "--outputdir", str(out), str(src)],
                       capture_output=True, text=True, timeout=600)
    assert r.returncode == 0
    z = zipfile.ZipFile(out / "re.3mf")
    ms = ET.fromstring(z.read("Metadata/model_settings.config"))
    got = {
        o.find("metadata[@key='name']").get("value"): [
            (p.find("metadata[@key='name']").get("value"), p.find("metadata[@key='extruder']").get("value"), p.get("subtype"))
            for p in o.findall("part")
        ]
        for o in ms.findall("object")
    }
    assert got["A"] == [("plate1", "1", "normal_part"), ("separator1", "2", "normal_part"), ("plate2", "1", "normal_part")]
    assert [e for _, e, _ in got["B"]] == ["1", "2", "1", "2", "1"]
    plate_names = [p.find("metadata[@key='plater_name']").get("value") for p in ms.findall("plate")]
    assert plate_names == ["one", "two"]
    cfg = json.loads(z.read("Metadata/project_settings.config"))
    assert cfg["printer_settings_id"] == "Bambu Lab P2S 0.4 nozzle"
    assert cfg["filament_settings_id"] == ["Bambu PLA Basic @BBL P2S", "Bambu PETG Basic @BBL P2S 0.4 nozzle"]
    assert cfg["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]


def test_module_has_no_package_imports():
    src = Path(__file__).resolve().parents[1] / "src/gridflock/export3mf.py"
    text = src.read_text()
    assert "from gridflock" not in text and "from ." not in text
