"""Bambu Studio project (.3mf) export for multi-part, multi-filament, multi-plate prints.

Each :class:`StackObject` becomes one Bambu object made of several *normal parts*
(``subtype="normal_part"``), each with its own filament (``extruder`` part metadata).
``plates`` is a list of plates, each a list of objects; objects are centred on their plate.

The layout mirrors what Bambu Studio 2.x itself writes (checked against files saved by the
GUI and by the ``--export-3mf`` CLI, and against ``src/libslic3r/Format/bbs_3mf.cpp``):

* ``3D/3dmodel.model``: one root ``<object>`` per stack whose ``<components>`` reference the
  part meshes in ``3D/Objects/object_<n>.model`` (3MF production extension, ``p:path``).
  The ``<build>`` item transform places the object on its plate in "virtual bed" coordinates:
  plate ``i`` sits at ``(col * W * 1.2, -row * D * 1.2)`` with ``cols = ceil(sqrt(n_plates))``
  (``PartPlateList::compute_shape_position`` / ``LOGICAL_PART_PLATE_GAP = 1/5``).
* ``Metadata/model_settings.config``: per object/part names, part subtype and ``extruder``
  (1-based filament index), and ``<plate>`` entries listing which object instance is on which
  plate (``model_instance`` with ``object_id``/``instance_id``).
* ``Metadata/project_settings.config``: a *fully flattened* print config (machine + process +
  every filament, per-filament values concatenated). Bambu Studio lays a project config over
  ``FullPrintConfig::defaults()`` (not over the named system preset) when it opens a project,
  so a partial config would silently reset most printer/process values. The presets are
  therefore flattened here (``inherits`` chain + ``include`` templates) from the Bambu Studio
  profile library installed on this machine.

Prime tower: ``wipe_tower_x`` / ``wipe_tower_y`` are per-plate arrays holding the plate-local
position of the tower's left-front corner (``Print.cpp``: ``wipe_tower_x.get_at(plate_index)
+ plate_origin``). ``prime_tower_width`` is global; with ``prime_tower_rib_wall`` enabled the
slicer ignores it (the tower becomes ``depth x depth``), so it is disabled when a width is given.
"""

from __future__ import annotations

import glob
import io
import json
import math
import os
import struct
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from xml.sax.saxutils import escape, quoteattr

import numpy as np

__all__ = [
    "Part",
    "StackObject",
    "write_bambu_3mf",
    "write_part_stls",
    "build_project_settings",
    "find_profiles_dir",
    "plate_origin",
    "DEFAULT_FILAMENTS",
    "DEFAULT_COLORS",
    "MIXED_PLA_PETG_DEFAULTS",
]

# Version string written as the generator. Bambu Studio only treats a 3MF as its own project
# (reads model_settings.config) when the "Application" metadata starts with "BambuStudio-"
# (bbs_3mf.cpp, _handle_end_metadata). Must not be newer than the installed app.
BAMBU_APP_VERSION = "02.09.01.70"

DEFAULT_PRINTER = "Bambu Lab P2S 0.4 nozzle"
DEFAULT_PROCESS = "0.20mm Standard @BBL P2S"
DEFAULT_FILAMENTS = ("Bambu PLA Basic @BBL P2S", "Bambu PETG Basic @BBL P2S 0.4 nozzle")
DEFAULT_COLORS = ("#F2F2F2", "#161616")
DEFAULT_BED_TYPE = "Textured PEI Plate"

_PLATE_GAP = 1.0 / 5.0  # PartPlate.cpp LOGICAL_PART_PLATE_GAP

_WIKI_PLA_PETG = "https://wiki.bambulab.com/en/filament-acc/filament/h2d-pla-and-petg-mutual-support"
_WIKI_FLUSH = "https://wiki.bambulab.com/en/software/bambu-studio/reduce-wasting-during-filament-change"
_WIKI_TOWER = "https://wiki.bambulab.com/en/software/bambu-studio/parameter/prime-tower"

# Defaults for PLA plates (filament 1) separated by PETG layers (filament 2) on one nozzle.
# Bambu wiki "Scenario B - PLA Basic model + PETG support" (_WIKI_PLA_PETG): PLA Basic 230 C
# all layers, PETG Basic default nozzle temperature, bed 60 C for both on Smooth/Textured PEI,
# PETG max volumetric speed 10 mm^3/s. Flush volumes follow Bambu Studio's own rule for
# support/interface filaments (Plater.cpp auto_calc_flushing_volumes_internal +
# FlushVolCalc.cpp: 230 mm^3 into a support filament, >= 700 mm^3 out of it) because the wiki
# (_WIKI_FLUSH) says support-filament flushes are sized "to prevent contamination which would
# cause sticking". No flushing into the parts' infill/objects: either direction mixes the
# materials whose non-adhesion the separators rely on (_WIKI_FLUSH). Prime tower stays on: the
# wiki (_WIKI_TOWER) uses it to stabilise nozzle pressure after every filament change.
MIXED_PLA_PETG_DEFAULTS: dict[str, Any] = {
    "bed_type": "Textured PEI Plate",  # wiki: Smooth PEI or Textured PEI required
    "settings": {
        "enable_prime_tower": True,
        "flush_into_infill": False,
        "flush_into_objects": False,
    },
    "filament_settings": [
        {  # 1: PLA Basic (plates)
            "nozzle_temperature": 230,
            "nozzle_temperature_initial_layer": 230,
            "textured_plate_temp": 60,
            "textured_plate_temp_initial_layer": 60,
            "hot_plate_temp": 60,  # "Smooth PEI Plate / High Temp Plate"
            "hot_plate_temp_initial_layer": 60,
        },
        {  # 2: PETG Basic (separators); nozzle temperature stays at the preset default
            "textured_plate_temp": 60,
            "textured_plate_temp_initial_layer": 60,
            "hot_plate_temp": 60,
            "hot_plate_temp_initial_layer": 60,
            "filament_max_volumetric_speed": 10,
        },
    ],
    "flush_volumes": {(1, 2): 230, (2, 1): 700},
}

# UUID suffixes used by Bambu Studio (bbs_3mf.cpp)
_OBJECT_UUID_SUFFIX = "-61cb-4c03-9d28-80fed5dfa1dc"
_SUB_OBJECT_UUID_SUFFIX = "-81cb-4c03-9d28-80fed5dfa1dc"
_COMPONENT_UUID_SUFFIX = "-b206-40ff-9872-83e8017abed1"
_BUILD_UUID = "2c7c17d8-22b5-4d84-8835-1976022ea369"
_BUILD_UUID_SUFFIX = "-b1ec-4553-aec9-835e5b724bb4"

_PROFILE_DIR_CANDIDATES = (
    # Updated system profiles downloaded by the app (preferred: same as what the GUI uses).
    "~/Library/Application Support/BambuStudio/system/BBL",
    "/Applications/BambuStudio.app/Contents/Resources/profiles/BBL",
    "~/.config/BambuStudio/system/BBL",
)

# Preset bookkeeping keys that are not part of a project config.
_META_KEYS = {
    "type", "name", "inherits", "include", "from", "setting_id", "instantiation",
    "description", "compatible_printers", "compatible_printers_condition",
    "compatible_prints", "compatible_prints_condition",
}
# Project-level options (PresetBundle::project_config), not part of any preset.
_PROJECT_ONLY_KEYS = {
    "wipe_tower_x", "wipe_tower_y", "curr_bed_type", "flush_volumes_matrix", "flush_volumes_vector",
    "flush_multiplier", "filament_colour", "filament_multi_colour", "filament_map", "filament_map_mode",
}
# Filament-preset scalars that Bambu does not store in the project config.
_FILAMENT_DROP = {"filament_id", "filament_contact_safe", "filament_emission_safe", "filament_ingredients_safe"}


# ----------------------------------------------------------------------------------------------
# data model

@dataclass
class Part:
    """One solid of a stack. ``filament`` is the 1-based filament (AMS slot in the project)."""

    name: str
    vertices: np.ndarray  # (N, 3) float, object-local coordinates (mm)
    faces: np.ndarray  # (M, 3) int, counter-clockwise seen from outside
    filament: int = 1
    settings: dict[str, Any] | None = None  # per-part slicer overrides, e.g. {"wall_loops": 1}
    # "normal_part" (printed) or "modifier_part" (not printed: its settings apply to the object's
    # printed parts inside its volume)
    subtype: str = "normal_part"


@dataclass
class StackObject:
    name: str
    parts: list[Part]
    settings: dict[str, Any] | None = None  # per-object slicer overrides
    # True: vertices are already plate-local bed coordinates (several objects arranged on one
    # plate); the object is only lifted onto the bed, not re-centred.
    absolute_xy: bool = False


# ----------------------------------------------------------------------------------------------
# presets / project settings

def find_profiles_dir(profiles_dir: str | os.PathLike | None = None) -> Path:
    """Return the Bambu Studio ``BBL`` profile directory (machine/, process/, filament/)."""
    env = os.environ.get("GRIDFLOCK_BAMBU_PROFILES")  # e.g. a container with profiles fetched at build
    candidates = [profiles_dir] if profiles_dir else ([env] if env else []) + list(_PROFILE_DIR_CANDIDATES)
    for cand in candidates:
        p = Path(os.path.expanduser(str(cand)))
        if (p / "machine").is_dir() and (p / "filament").is_dir() and (p / "process").is_dir():
            return p
    raise FileNotFoundError(
        "Bambu Studio profile library not found (looked in: "
        + ", ".join(str(c) for c in candidates)
        + "). Install Bambu Studio or pass profiles_dir= pointing at its profiles/BBL folder."
    )


class _PresetIndex:
    def __init__(self, root: Path):
        self.root = root
        self._index: dict[str, dict[str, Path]] = {}

    def _kind(self, kind: str) -> dict[str, Path]:
        if kind not in self._index:
            idx: dict[str, Path] = {}
            for f in glob.glob(str(self.root / kind / "*.json")):
                try:
                    with open(f, encoding="utf-8") as fh:
                        name = json.load(fh).get("name")
                except (OSError, ValueError):
                    continue
                if name:
                    idx[name] = Path(f)
            self._index[kind] = idx
        return self._index[kind]

    def load(self, kind: str, name: str) -> dict:
        idx = self._kind(kind)
        if name not in idx:
            raise KeyError(f"Bambu {kind} preset {name!r} not found in {self.root / kind}")
        with open(idx[name], encoding="utf-8") as fh:
            return json.load(fh)

    def flatten(self, kind: str, name: str) -> dict:
        """Resolve the ``inherits`` chain and ``include`` templates like PresetBundle does."""
        stack = []
        cur: str | None = name
        while cur:
            row = self.load(kind, cur)
            stack.append(row)
            cur = row.get("inherits") or None
        merged: dict = {}
        for row in reversed(stack):
            for tmpl in row.get("include") or []:
                merged.update(self.load(kind, tmpl))
            merged.update(row)
        merged.pop("include", None)
        return merged


def _as_list(v: Any) -> list:
    return list(v) if isinstance(v, list) else [v]


def _fmt(v: Any) -> Any:
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        return f"{v:.6g}"
    if isinstance(v, (list, tuple)):
        return [_fmt(x) for x in v]
    return str(v)


def _same(a: Any, b: Any) -> bool:
    a, b = _as_list(a), _as_list(b)
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        try:
            if float(x) != float(y):
                return False
        except (TypeError, ValueError):
            if str(x) != str(y):
                return False
    return True


def build_project_settings(
    *,
    printer: str = DEFAULT_PRINTER,
    process: str = DEFAULT_PROCESS,
    filament_names: Sequence[str] = DEFAULT_FILAMENTS,
    filament_colors: Sequence[str] = DEFAULT_COLORS,
    n_plates: int = 1,
    layer_height: float | None = None,
    bed_type: str | None = None,
    prime_tower_xy: Sequence[tuple[float, float] | None] | None = None,
    prime_tower_width: float | None = None,
    prime_tower_brim_width: float | None = None,
    prime_tower_rib_wall: bool | None = None,
    flush_volume: float = 280.0,
    extra_settings: Mapping[str, Any] | None = None,
    profiles_dir: str | os.PathLike | None = None,
    material_defaults: Mapping[str, Any] | str | None = "auto",
    filament_settings: Sequence[Mapping[str, Any] | None] | None = None,
    flush_volumes: Mapping[tuple[int, int], float] | None = None,
    filament_map: Sequence[int] | None = None,
) -> dict:
    """Build a flattened ``Metadata/project_settings.config`` dict from Bambu system presets.

    Precedence (lowest first): system presets < ``material_defaults`` < named arguments <
    ``extra_settings`` (global keys) / ``filament_settings[i]`` (filament ``i+1`` only) /
    ``flush_volumes[(from, to)]`` (1-based filament pair, mm^3). ``material_defaults="auto"``
    applies :data:`MIXED_PLA_PETG_DEFAULTS` when filament 1 is PLA and filament 2 is PETG.
    ``flush_volume`` is the fallback for pairs nobody specified.
    ``filament_map[i]`` is the 1-based extruder (nozzle) of filament ``i+1`` on printers with
    several extruders; it is written with ``filament_map_mode = "Manual"`` (None: every filament
    on extruder 1, as on single-nozzle printers).
    """
    n_fil = len(filament_names)
    if n_fil < 1:
        raise ValueError("need at least one filament")
    if len(filament_colors) < n_fil:
        raise ValueError("filament_colors must have one entry per filament")
    idx = _PresetIndex(find_profiles_dir(profiles_dir))
    mach = idx.flatten("machine", printer)
    proc = idx.flatten("process", process)
    fils = [idx.flatten("filament", n) for n in filament_names]

    cfg: dict[str, Any] = {}
    for src in (mach, proc):
        for k, v in src.items():
            if k not in _META_KEYS:
                cfg[k] = v

    # Per-filament keys: concatenate each filament's values (a filament preset may hold one
    # value per extruder variant, e.g. 3 for P2S "Direct Drive Standard/High Flow/E3D").
    fil_keys: list[str] = []
    for f in fils:
        for k in f:
            if k not in _META_KEYS and k not in _FILAMENT_DROP and k not in fil_keys:
                fil_keys.append(k)
    spans: dict[str, list[int]] = {}  # key -> number of values contributed by each filament
    for k in fil_keys:
        vals: list = []
        counts: list[int] = []
        for f in fils:
            if k in f:
                add = _as_list(f[k])
            elif k in cfg:  # e.g. pre_start_fan_time also lives in the process preset
                add = _as_list(cfg[k])[:1]
            else:
                vals = []
                break
            vals.extend(add)
            counts.append(len(add))
        if vals:
            cfg[k] = vals
            spans[k] = counts
        else:
            cfg.pop(k, None)  # leave it to FullPrintConfig defaults (resized per filament)

    self_index: list[str] = []
    for i, f in enumerate(fils):
        nvar = len(_as_list(f.get("filament_extruder_variant", ["Direct Drive Standard"])))
        self_index.extend([str(i + 1)] * nvar)
    if "filament_extruder_variant" not in cfg:
        cfg["filament_extruder_variant"] = ["Direct Drive Standard"] * n_fil
        self_index = [str(i + 1) for i in range(n_fil)]
    cfg["filament_self_index"] = self_index

    # ---- material defaults (e.g. MIXED_PLA_PETG_DEFAULTS) merged under the caller's overrides
    if isinstance(material_defaults, str):
        if material_defaults != "auto":
            raise ValueError("material_defaults must be 'auto', None or a dict")
        types = [str(_as_list(f.get("filament_type", [""]))[0]).upper() for f in fils]
        material_defaults = MIXED_PLA_PETG_DEFAULTS if types[:2] == ["PLA", "PETG"] else None
    md = material_defaults or {}
    merged_fil: list[dict[str, Any]] = []
    for i in range(n_fil):
        d: dict[str, Any] = {}
        md_f = md.get("filament_settings") or []
        if i < len(md_f) and md_f[i]:
            d.update(md_f[i])
        if filament_settings is not None and i < len(filament_settings) and filament_settings[i]:
            d.update(filament_settings[i])
        merged_fil.append(d)
    merged_flush: dict[tuple[int, int], float] = dict(md.get("flush_volumes", {}))
    merged_flush.update(flush_volumes or {})
    if bed_type is None:
        bed_type = md.get("bed_type", DEFAULT_BED_TYPE)

    colors = [c.upper() if c.startswith("#") else c for c in filament_colors[:n_fil]]
    flush = []
    for a in range(n_fil):
        for b in range(n_fil):
            v = 0.0 if a == b else float(merged_flush.get((a + 1, b + 1), flush_volume))
            flush.append(_fmt(v))

    cfg.update(
        {
            "name": "project_settings",
            "from": "project",
            "version": BAMBU_APP_VERSION,
            "printer_settings_id": printer,
            "print_settings_id": process,
            "filament_settings_id": list(filament_names),
            "filament_ids": [str(f.get("filament_id", "")) for f in fils],
            "filament_colour": colors,
            "filament_multi_colour": colors,
            "filament_map": ["1"] * n_fil if filament_map is None else [str(int(e)) for e in filament_map],
            "flush_volumes_matrix": flush,
            "flush_volumes_vector": ["140"] * (2 * n_fil),
            "print_compatible_printers": _as_list(proc.get("compatible_printers", [printer])),
            "inherits_group": [""] * (n_fil + 2),
            "curr_bed_type": bed_type,
        }
    )

    # ---- overrides (tracked so different_settings_to_system matches what the GUI writes)
    overrides: dict[str, Any] = {}
    if layer_height is not None:
        overrides["layer_height"] = float(layer_height)
    if prime_tower_width is not None:
        overrides["prime_tower_width"] = float(prime_tower_width)
        if prime_tower_rib_wall is None:
            prime_tower_rib_wall = False
    if prime_tower_rib_wall is not None:
        overrides["prime_tower_rib_wall"] = bool(prime_tower_rib_wall)
    if prime_tower_brim_width is not None:
        overrides["prime_tower_brim_width"] = float(prime_tower_brim_width)
    # precedence: material defaults < named arguments < extra_settings
    overrides = {**md.get("settings", {}), **overrides, **(extra_settings or {})}

    proc_diff, mach_diff = [], []
    fil_diff: list[list[str]] = [[] for _ in range(n_fil)]

    # Per-filament overrides: replace only that filament's slice of the concatenated array.
    for i, d in enumerate(merged_fil):
        for k, v in d.items():
            if k not in spans:
                raise KeyError(f"filament setting {k!r} is not a per-filament key of the presets")
            start = sum(spans[k][:i])
            n = spans[k][i]
            new = _fmt(_as_list(v))
            if len(new) == 1:
                new = new * n
            if len(new) != n:
                raise ValueError(f"filament {i + 1} setting {k!r} needs 1 or {n} values")
            old = cfg[k][start:start + n]
            cfg[k] = cfg[k][:start] + new + cfg[k][start + n:]
            if not _same(old, new):
                fil_diff[i].append(k)
    for k, v in overrides.items():
        old = cfg.get(k)
        cfg[k] = _fmt(v)
        if (old is not None and _same(old, cfg[k])) or k in _PROJECT_ONLY_KEYS:
            continue
        # When opening a project the GUI resets every preset key *not* listed here to the
        # system preset value (PresetCollection::load_external_preset ->
        # update_non_diff_values_to_base_config), so every override must be listed. Keys that
        # live in no preset file (e.g. prime_tower_rib_wall, a FullPrintConfig default) are
        # print/process options, as in the GUI-written files.
        if k in mach and k not in proc:
            mach_diff.append(k)
        elif k in fil_keys and k not in proc:
            for i in range(n_fil):
                fil_diff[i].append(k)
        else:
            proc_diff.append(k)
    if filament_map is not None:
        if len(filament_map) != n_fil:
            raise ValueError("filament_map needs one extruder per filament")
        cfg["filament_map_mode"] = "Manual"
    cfg["different_settings_to_system"] = (
        [";".join(sorted(proc_diff))] + [";".join(sorted(d)) for d in fil_diff] + [";".join(sorted(mach_diff))]
    )

    # Per-plate prime tower positions (plate-local left-front corner).
    xs, ys = [], []
    default_xy = (15.0, 220.0)  # PrintConfig.cpp defaults for wipe_tower_x / wipe_tower_y
    bed_w, bed_d = _bed_size(cfg)
    if bed_d < 256.0:  # smaller beds (A1 mini): keep the fallback tower on the bed
        default_xy = (15.0, max(15.0, bed_d - 36.0))
    for p in range(max(1, n_plates)):
        xy = None
        if prime_tower_xy is not None and p < len(prime_tower_xy):
            xy = prime_tower_xy[p]
        x, y = xy if xy is not None else default_xy
        xs.append(_fmt(float(x)))
        ys.append(_fmt(float(y)))
    if "wipe_tower_x" not in overrides:
        cfg["wipe_tower_x"] = xs
    if "wipe_tower_y" not in overrides:
        cfg["wipe_tower_y"] = ys
    return cfg


# ----------------------------------------------------------------------------------------------
# geometry helpers

def _bed_size(cfg: Mapping[str, Any]) -> tuple[float, float]:
    pts = [tuple(float(c) for c in s.lower().split("x")) for s in cfg.get("printable_area", ["0x0", "256x256"])]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return max(xs) - min(xs), max(ys) - min(ys)


def _plate_cols(n_plates: int) -> int:
    """PartPlate.hpp compute_colum_count."""
    value = math.sqrt(n_plates)
    r = round(value)
    return int(r + 1 if value > r else r)


def plate_origin(index: int, n_plates: int, bed_w: float = 256.0, bed_d: float = 256.0) -> tuple[float, float]:
    """World origin of plate ``index`` (0-based) in Bambu's virtual multi-plate bed."""
    cols = _plate_cols(n_plates)
    row, col = divmod(index, cols)
    return col * bed_w * (1.0 + _PLATE_GAP), -row * bed_d * (1.0 + _PLATE_GAP)


def _check_mesh(part: Part) -> tuple[np.ndarray, np.ndarray]:
    v = np.asarray(part.vertices, dtype=np.float64)
    f = np.asarray(part.faces, dtype=np.int64)
    if v.ndim != 2 or v.shape[1] != 3 or len(v) == 0:
        raise ValueError(f"part {part.name!r}: vertices must be a non-empty (N,3) array")
    if f.ndim != 2 or f.shape[1] != 3 or len(f) == 0:
        raise ValueError(f"part {part.name!r}: faces must be a non-empty (M,3) array")
    if f.min() < 0 or f.max() >= len(v):
        raise ValueError(f"part {part.name!r}: face index out of range")
    if not np.all(np.isfinite(v)):
        raise ValueError(f"part {part.name!r}: non-finite vertex")
    return v, f


def _mesh_xml(v: np.ndarray, f: np.ndarray) -> str:
    buf = io.StringIO()
    buf.write("    <mesh>\n     <vertices>\n")
    np.savetxt(buf, v, fmt='      <vertex x="%.9g" y="%.9g" z="%.9g"/>')
    buf.write("     </vertices>\n     <triangles>\n")
    np.savetxt(buf, f, fmt='      <triangle v1="%d" v2="%d" v3="%d"/>')
    buf.write("     </triangles>\n    </mesh>\n")
    return buf.getvalue()


def _uuid(n: int, suffix: str) -> str:
    return f"{n & 0xFFFFFFFF:08x}{suffix}"


_MODEL_NS = (
    'unit="millimeter" xml:lang="en-US" '
    'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
    'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
    'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" '
    'requiredextensions="p"'
)

_IDENTITY_3MF = "1 0 0 0 1 0 0 0 1 0 0 0"
_IDENTITY_4x4 = "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"


def _meta(key: str, value: Any, indent: str) -> str:
    return f"{indent}<metadata key={quoteattr(key)} value={quoteattr(str(_fmt(value)))}/>\n"


# ----------------------------------------------------------------------------------------------
# writer

def write_bambu_3mf(
    path: str | os.PathLike,
    plates: Sequence[Sequence[StackObject]],
    filament_names: Sequence[str] = DEFAULT_FILAMENTS,
    filament_colors: Sequence[str] = DEFAULT_COLORS,
    printer: str = DEFAULT_PRINTER,
    layer_height: float | None = 0.2,
    extra_settings: Mapping[str, Any] | None = None,
    *,
    process: str = DEFAULT_PROCESS,
    plate_names: Sequence[str] | None = None,
    bed_type: str | None = None,
    prime_tower_xy: Sequence[tuple[float, float] | None] | None = None,
    prime_tower_width: float | None = None,
    prime_tower_brim_width: float | None = None,
    prime_tower_rib_wall: bool | None = None,
    flush_volume: float = 280.0,
    profiles_dir: str | os.PathLike | None = None,
    project_settings: Mapping[str, Any] | None = None,
    material_defaults: Mapping[str, Any] | str | None = "auto",
    filament_settings: Sequence[Mapping[str, Any] | None] | None = None,
    flush_volumes: Mapping[tuple[int, int], float] | None = None,
    filament_map: Sequence[int] | None = None,
) -> Path:
    """Write a Bambu Studio project with one or more objects per plate.

    ``plates[i]`` lists the objects on plate ``i``; every object is centred on its plate unless
    ``StackObject.absolute_xy`` is set (vertices are then plate-local bed coordinates, so several
    objects can be arranged on one plate). Part meshes stay in object-local coordinates; the object is
    lifted so its lowest point is on the bed.

    ``prime_tower_xy[i]`` is the plate-local (x, y) of the prime tower's left-front corner on
    plate ``i`` (``None`` = Bambu default). ``prime_tower_width`` is the tower width (X); its
    depth (Y) is computed by the slicer from the purge volume.

    ``project_settings`` bypasses preset flattening (a complete project config dict, e.g. read
    from another Bambu project); per-plate prime tower positions are still applied.

    Material settings: with the default ``material_defaults="auto"`` a PLA + PETG filament pair
    gets :data:`MIXED_PLA_PETG_DEFAULTS` (Bambu wiki temperatures, bed 60 C, PETG 10 mm^3/s,
    support-style flush volumes, no flushing into objects/infill). Override single values with
    ``filament_settings=[{...}, {...}]``, ``flush_volumes={(1, 2): v, (2, 1): v}`` or
    ``extra_settings``; pass ``material_defaults=None`` to keep the plain system presets.

    ``filament_map`` (several-nozzle printers, e.g. ``[1, 2]``): extruder of each filament. Bambu
    Studio takes the assignment from each plate's ``filament_map_mode`` / ``filament_maps``
    metadata in model_settings.config (the project-level keys alone are overridden by its "Auto
    For Flush" mapping when slicing), so both are written.
    """
    path = Path(path)
    plates = [list(p) for p in plates]
    if not plates:
        raise ValueError("need at least one plate")
    n_plates = len(plates)
    n_fil = len(filament_names)

    if project_settings is None:
        cfg = build_project_settings(
            printer=printer, process=process, filament_names=filament_names,
            filament_colors=filament_colors, n_plates=n_plates, layer_height=layer_height,
            bed_type=bed_type, prime_tower_xy=prime_tower_xy, prime_tower_width=prime_tower_width,
            prime_tower_brim_width=prime_tower_brim_width, prime_tower_rib_wall=prime_tower_rib_wall,
            flush_volume=flush_volume, extra_settings=extra_settings, profiles_dir=profiles_dir,
            material_defaults=material_defaults, filament_settings=filament_settings, flush_volumes=flush_volumes,
            filament_map=filament_map,
        )
    else:
        cfg = dict(project_settings)
        n_fil = len(cfg.get("filament_settings_id", filament_names))
        if prime_tower_xy is not None:
            cfg["wipe_tower_x"] = [_fmt(float((xy or (15.0, 220.0))[0])) for xy in prime_tower_xy]
            cfg["wipe_tower_y"] = [_fmt(float((xy or (15.0, 220.0))[1])) for xy in prime_tower_xy]
        if extra_settings:
            cfg.update({k: _fmt(v) for k, v in extra_settings.items()})
    bed_w, bed_d = _bed_size(cfg)

    next_id = 1
    object_files: list[tuple[str, str]] = []  # (zip path, xml)
    root_objects: list[str] = []
    build_items: list[str] = []
    settings_objects: list[str] = []
    plate_entries: list[list[int]] = [[] for _ in plates]
    obj_counter = 0

    for pi, plate in enumerate(plates):
        ox, oy = plate_origin(pi, n_plates, bed_w, bed_d)
        for obj in plate:
            if not obj.parts:
                raise ValueError(f"object {obj.name!r} has no parts")
            obj_counter += 1
            meshes = [_check_mesh(p) for p in obj.parts]
            allv = np.concatenate([m[0] for m in meshes])
            lo, hi = allv.min(axis=0), allv.max(axis=0)
            if obj.absolute_xy:
                tx, ty = ox + 0.0, oy + 0.0
            else:
                tx = ox + bed_w / 2.0 - (lo[0] + hi[0]) / 2.0
                ty = oy + bed_d / 2.0 - (lo[1] + hi[1]) / 2.0
            tz = -lo[2] + 0.0  # + 0.0 turns -0.0 into 0.0

            sub_path = f"3D/Objects/object_{obj_counter}.model"
            sub_xml = [f'<?xml version="1.0" encoding="UTF-8"?>\n<model {_MODEL_NS}>\n',
                       ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources>\n']
            comps = []
            part_ids = []
            for part, (v, f) in zip(obj.parts, meshes):
                if not (1 <= int(part.filament) <= n_fil):
                    raise ValueError(f"part {part.name!r}: filament {part.filament} not in 1..{n_fil}")
                sid = next_id
                next_id += 1
                part_ids.append(sid)
                sub_xml.append(f'  <object id="{sid}" p:UUID="{_uuid(sid, _SUB_OBJECT_UUID_SUFFIX)}" type="model">\n')
                sub_xml.append(_mesh_xml(v, f))
                sub_xml.append("  </object>\n")
                comps.append(
                    f'    <component p:path="/{sub_path}" objectid="{sid}" '
                    f'p:UUID="{_uuid(sid, _COMPONENT_UUID_SUFFIX)}" transform="{_IDENTITY_3MF}"/>\n'
                )
            sub_xml.append(" </resources>\n <build/>\n</model>\n")
            object_files.append((sub_path, "".join(sub_xml)))

            rid = next_id
            next_id += 1
            root_objects.append(
                f'  <object id="{rid}" p:UUID="{_uuid(obj_counter, _OBJECT_UUID_SUFFIX)}" type="model">\n'
                f"   <components>\n{''.join(comps)}   </components>\n  </object>\n"
            )
            build_items.append(
                f'  <item objectid="{rid}" p:UUID="{_uuid(obj_counter, _BUILD_UUID_SUFFIX)}" '
                f'transform="1 0 0 0 1 0 0 0 1 {tx:.6f} {ty:.6f} {tz:.6f}" printable="1"/>\n'
            )

            s = [f'  <object id="{rid}">\n', _meta("name", obj.name, "    "),
                 _meta("extruder", int(obj.parts[0].filament), "    ")]
            for k, val in (obj.settings or {}).items():
                s.append(_meta(k, val, "    "))
            for part, sid, (v, f) in zip(obj.parts, part_ids, meshes):
                s.append(f'    <part id="{sid}" subtype="{part.subtype}">\n')
                s.append(_meta("name", part.name, "      "))
                s.append(_meta("matrix", _IDENTITY_4x4, "      "))
                s.append(_meta("extruder", int(part.filament), "      "))
                for k, val in (part.settings or {}).items():
                    s.append(_meta(k, val, "      "))
                s.append(
                    f'      <mesh_stat face_count="{len(f)}" edges_fixed="0" degenerate_facets="0" '
                    'facets_removed="0" facets_reversed="0" backwards_edges="0"/>\n'
                )
                s.append("    </part>\n")
            s.append("  </object>\n")
            settings_objects.append("".join(s))
            plate_entries[pi].append(rid)

    # ---- 3D/3dmodel.model
    model = [f'<?xml version="1.0" encoding="UTF-8"?>\n<model {_MODEL_NS}>\n']
    model.append(f' <metadata name="Application">BambuStudio-{BAMBU_APP_VERSION}</metadata>\n')
    model.append(' <metadata name="BambuStudio:3mfVersion">1</metadata>\n')
    model.append(f" <metadata name=\"Title\">{escape(path.stem)}</metadata>\n")
    model.append(" <resources>\n" + "".join(root_objects) + " </resources>\n")
    model.append(f' <build p:UUID="{_BUILD_UUID}">\n' + "".join(build_items) + " </build>\n</model>\n")

    # ---- Metadata/model_settings.config
    ms = ['<?xml version="1.0" encoding="UTF-8"?>\n<config>\n']
    ms.extend(settings_objects)
    for pi, rids in enumerate(plate_entries):
        ms.append("  <plate>\n")
        ms.append(_meta("plater_id", pi + 1, "    "))
        name = plate_names[pi] if plate_names and pi < len(plate_names) else ""
        ms.append(_meta("plater_name", name, "    "))
        ms.append(_meta("locked", "false", "    "))
        if filament_map is not None:
            ms.append(_meta("filament_map_mode", "Manual", "    "))
            ms.append(_meta("filament_maps", " ".join(str(int(e)) for e in filament_map), "    "))
        for rid in rids:
            ms.append("    <model_instance>\n")
            ms.append(_meta("object_id", rid, "      "))
            ms.append(_meta("instance_id", 0, "      "))
            ms.append("    </model_instance>\n")
        ms.append("  </plate>\n")
    ms.append("</config>\n")

    rels_objects = "".join(
        f' <Relationship Target="/{p}" Id="rel-{i + 1}" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        for i, (p, _) in enumerate(object_files)
    )
    files: list[tuple[str, str]] = [
        ("[Content_Types].xml",
         '<?xml version="1.0" encoding="UTF-8"?>\n'
         '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
         ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
         ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
         ' <Default Extension="png" ContentType="image/png"/>\n'
         ' <Default Extension="gcode" ContentType="text/x.gcode"/>\n'
         "</Types>\n"),
        ("_rels/.rels",
         '<?xml version="1.0" encoding="UTF-8"?>\n'
         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
         ' <Relationship Target="/3D/3dmodel.model" Id="rel-1" '
         'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
         "</Relationships>\n"),
        ("3D/3dmodel.model", "".join(model)),
        ("3D/_rels/3dmodel.model.rels",
         '<?xml version="1.0" encoding="UTF-8"?>\n'
         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
         + rels_objects + "</Relationships>\n"),
        *object_files,
        ("Metadata/model_settings.config", "".join(ms)),
        ("Metadata/project_settings.config", json.dumps(cfg, indent=4, sort_keys=True) + "\n"),
        ("Metadata/slice_info.config",
         '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <header>\n'
         '    <header_item key="X-BBL-Client-Type" value="slicer"/>\n'
         f'    <header_item key="X-BBL-Client-Version" value="{BAMBU_APP_VERSION}"/>\n'
         "  </header>\n</config>\n"),
    ]

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files:
            zf.writestr(name, data)
    os.replace(tmp, path)
    return path


# ----------------------------------------------------------------------------------------------
# STL fallback

def _write_binary_stl(path: Path, v: np.ndarray, f: np.ndarray, header: str) -> None:
    tri = v[f].astype(np.float32)  # (M,3,3)
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    ln = np.linalg.norm(n, axis=1, keepdims=True)
    n = np.divide(n, ln, out=np.zeros_like(n), where=ln > 0)
    rec = np.zeros(len(f), dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])
    rec["n"] = n
    rec["v"] = tri
    with open(path, "wb") as fh:
        fh.write(header.encode("ascii", "replace")[:80].ljust(80, b" "))
        fh.write(struct.pack("<I", len(f)))
        fh.write(rec.tobytes())


def write_part_stls(directory: str | os.PathLike, obj: StackObject) -> list[Path]:
    """Write one binary STL per part, all in the object's shared coordinate frame.

    Files are named ``<object>_<NN>_<part>_f<filament>.stl``; import them together into Bambu
    Studio ("load as a single object with multiple parts") and assign filaments per part.
    Modifier parts are written as ``<object>_<NN>_<part>_modifier.stl``: add them to the object as
    a modifier (not a part) and give them the part's settings (the 3MF carries them).
    """
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    out = []

    def safe(s: str) -> str:
        return "".join(c if c.isalnum() or c in "-_." else "_" for c in s)

    for i, part in enumerate(obj.parts):
        v, f = _check_mesh(part)
        tail = "modifier" if part.subtype == "modifier_part" else f"f{int(part.filament)}"
        p = d / f"{safe(obj.name)}_{i + 1:02d}_{safe(part.name)}_{tail}.stl"
        _write_binary_stl(p, v, f, f"{obj.name}/{part.name} filament {part.filament}")
        out.append(p)
    return out
