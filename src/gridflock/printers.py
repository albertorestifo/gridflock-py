"""Bambu Lab printer registry, derived from the installed Bambu Studio profile library.

    from gridflock.printers import get_printer, available_printers
    p = get_printer("a1-mini")        # id, display name ("Bambu Lab A1 mini") or machine preset name
    p.bed_size, p.printable_height, p.bed_exclude_areas, p.process, p.pla, p.petg

Every value comes from the profile JSON (``machine/``, ``process/``, ``filament/`` and the
``machine_model`` file), with the ``inherits`` chain resolved the same way as for the 3MF export
(export3mf._PresetIndex). Only 0.4 mm nozzle machine presets with ``instantiation: true`` are
listed. Presets are matched by ``compatible_printers`` (not by name: P1S / X1 / X1E use
"@BBL X1C" process and PETG presets, A1 mini "@BBL A1M", H2D Pro "@BBL H2DP").

Bed zones:
  * ``bed_exclude_area``: hard keep-out (X1 / P1 front-left corner). Stacks and the prime tower
    stay out of it.
  * ``wrapping_exclude_area``: only reserved by Bambu Studio when the process option
    ``enable_wrapping_detection`` is on (off in every system process, fdm_process_common.json);
    the exported projects keep it off, so it is recorded here but not reserved. Verified: the
    P2S DoD job overlaps it and slices without conflict.
  * ``head_wrap_detect_zone`` (A1 family): the time-lapse G-code skips its nozzle-clump probe
    when an object covers the zone (``{if !in_head_wrap_detect_zone}``); not a keep-out.
  * ``extruder_printable_area`` (dual-nozzle machines): what each nozzle can reach.

Which printers the web page offers is :data:`VERIFIED` (each one sliced with the Bambu Studio
CLI, see README "Printers") intersected with what the installed profiles contain.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

__all__ = ["Printer", "load_printers", "get_printer", "available_printers", "unavailable_printers", "printer_id",
           "VERIFIED", "DEFAULT_PRINTER_ID"]

DEFAULT_PRINTER_ID = "p2s"
NOZZLE = "0.4"
PROCESS_PREFIX = "0.20mm Standard @BBL "
PLA_PREFIX = "Bambu PLA Basic @"
PETG_PREFIX = "Bambu PETG Basic @"

# Printers sliced end to end with the Bambu Studio CLI (small job + bed-filling job, checks and
# slice PASS incl. the bridge gate, T0/T1 per layer, tower and parts inside bed and zones).
# Kept in the order of the dropdown. See README "Printers" for the table and the exclusions.
VERIFIED = ("p2s", "p1s", "x1-carbon", "x1", "x1e", "a1", "a1-mini", "a2l", "h2s")

# Why a printer from the profile library is not offered, when the reason is not derivable
# from the profiles alone (multi-nozzle printers; see README "Printers").
_IFACE = ("several nozzles; its stock process enables enable_tower_interface_features, which widens the "
          "prime tower unpredictably (prime_tower_width 26 -> 43 mm, 35 -> 44.5, 50 -> 59.5 on H2D) so it "
          "cannot be planned into a known spot. With the option off H2D slices PASS (PLA nozzle 1, PETG "
          "nozzle 2), but that changes a Bambu default and is not shipped")
EXCLUDED_REASONS = {i: _IFACE for i in ("h2d", "h2c", "x2d", "h3c", "p3c")}
EXCLUDED_REASONS["h2d-pro"] = (
    "two nozzles; small and bed-filling (28 mm) jobs slice PASS with PLA on nozzle 1 and PETG on nozzle 2, "
    "but its prime tower deepens faster with height than on single-nozzle printers (42.8 mm body at 215 mm "
    "vs 35.2; a 172 mm stack gave a wipe-tower / object G-code conflict). Not offered until that rule is measured")

Rect = tuple  # (x0, y0, x1, y1), bed coordinates (mm)


@dataclass(frozen=True)
class Printer:
    id: str                          # "p2s", "a1-mini", "x1-carbon", "h2d-pro"
    name: str                        # printer_model, e.g. "Bambu Lab A1 mini"
    machine: str                     # machine preset, e.g. "Bambu Lab A1 mini 0.4 nozzle"
    process: str | None              # "0.20mm Standard @BBL A1M"
    pla: str | None                  # "Bambu PLA Basic @BBL A1M"
    petg: str | None                 # "Bambu PETG Basic @BBL A1M 0.4 nozzle"
    printable_area: tuple            # polygon [(x, y), ...] as in the profile
    bed_origin: tuple                # (x, y) of the printable area's min corner
    bed_size: tuple                  # (w, d) of the printable area
    printable_height: float
    bed_exclude_areas: tuple = ()    # hard keep-outs, each a bbox Rect
    wrapping_exclude_area: Rect | None = None
    head_wrap_detect_zone: Rect | None = None
    extruders: int = 1               # len(extruder_type)
    nozzles_per_extruder: tuple = (1,)   # extruder_max_nozzle_count (hotend racks / changers)
    hotend_changer: bool = False     # handle_hotend_as_extruder
    extruder_printable_areas: tuple = ()     # per extruder bbox Rect ((): whole bed)
    extruder_printable_heights: tuple = ()
    bed_type: str = "Textured PEI Plate"     # machine_model default_bed_type
    unsupported_bed_types: tuple = ()
    problems: tuple = field(default=())      # why it cannot be used (missing presets, ...)

    @property
    def short_name(self) -> str:
        return self.name.removeprefix("Bambu Lab ")

    @property
    def multi_nozzle(self) -> bool:
        return self.extruders > 1 or self.hotend_changer or any(n > 1 for n in self.nozzles_per_extruder)

    @property
    def usable(self) -> bool:
        return not self.problems

    @property
    def max_height(self) -> float:
        """Height limit for parts printed with every nozzle (min over the extruders)."""
        hs = [self.printable_height] + list(self.extruder_printable_heights)
        return min(hs)

    def keepouts(self) -> tuple:
        """Bed rectangles no stack or prime tower may touch: bed_exclude_area plus, on machines with
        several nozzles, the strips one nozzle cannot reach (both filaments print every stack)."""
        out = list(self.bed_exclude_areas)
        if self.extruder_printable_areas:
            x0, y0 = self.bed_origin
            X1, Y1 = x0 + self.bed_size[0], y0 + self.bed_size[1]
            ix0 = max(r[0] for r in self.extruder_printable_areas)
            iy0 = max(r[1] for r in self.extruder_printable_areas)
            ix1 = min(r[2] for r in self.extruder_printable_areas)
            iy1 = min(r[3] for r in self.extruder_printable_areas)
            for r in ((x0, y0, ix0, Y1), (ix1, y0, X1, Y1), (x0, y0, X1, iy0), (x0, iy1, X1, Y1)):
                if r[2] - r[0] > 1e-9 and r[3] - r[1] > 1e-9:
                    out.append(tuple(float(v) for v in r))
        return tuple(out)

    def hint(self) -> str:
        """Short bed-size text for the dropdown, e.g. "256 × 256 × 256 mm"."""
        w, d = self.bed_size
        return f"{w:g} × {d:g} × {self.max_height:g} mm"

    def to_json(self) -> dict:
        return {"id": self.id, "name": self.name, "short_name": self.short_name, "hint": self.hint(),
                "bed": [*self.bed_size, self.max_height], "keepouts": [list(r) for r in self.keepouts()]}


def printer_id(model_name: str) -> str:
    """"Bambu Lab X1 Carbon" -> "x1-carbon"."""
    return model_name.removeprefix("Bambu Lab ").strip().lower().replace(" ", "-")


def _points(v) -> list:
    """Bambu point list ("0x0", "256x0", ...) or one "0x0,325x0,..." string -> [(x, y)]."""
    items = v if isinstance(v, list) else [v]
    pts = []
    for it in items:
        for s in str(it).split(","):
            s = s.strip()
            if s:
                x, y = s.lower().split("x")
                pts.append((float(x), float(y)))
    return pts


def _bbox(pts) -> Rect | None:
    if not pts:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    if max(xs) - min(xs) <= 0 or max(ys) - min(ys) <= 0:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _true(v) -> bool:
    return str(v).strip().lower() in ("1", "true")


def _compatible(idx, kind: str, prefix: str) -> dict:
    """machine preset name -> [instantiable presets of ``kind`` named prefix* listing it]."""
    out: dict = {}
    for name in sorted(idx._kind(kind)):
        if not name.startswith(prefix):
            continue
        raw = idx.load(kind, name)
        if not _true(raw.get("instantiation", "true")):
            continue
        for m in raw.get("compatible_printers") or []:
            out.setdefault(m, []).append(name)
    return out


def _pick(cands: list, preferred: str | None) -> str | None:
    if not cands:
        return None
    if preferred in cands:
        return preferred
    return sorted(cands, key=len)[0]


def build_registry(profiles_dir: str | os.PathLike | None = None) -> dict:
    """{id: Printer} for every Bambu Lab 0.4 mm nozzle machine preset in the profile library."""
    from .export3mf import _PresetIndex, find_profiles_dir
    root = find_profiles_dir(profiles_dir)
    idx = _PresetIndex(root)
    procs = _compatible(idx, "process", PROCESS_PREFIX)
    plas = _compatible(idx, "filament", PLA_PREFIX)
    petgs = _compatible(idx, "filament", PETG_PREFIX)
    models = {}
    for f in (root / "machine").glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("type") == "machine_model" and d.get("name"):
            models[d["name"]] = d
    out = {}
    for name in sorted(idx._kind("machine")):
        if not (name.startswith("Bambu Lab ") and name.endswith(f" {NOZZLE} nozzle")):
            continue
        raw = idx.load("machine", name)
        if not _true(raw.get("instantiation", "false")):
            continue
        m = idx.flatten("machine", name)
        if [str(x) for x in m.get("nozzle_diameter", [])][:1] != [NOZZLE]:
            continue
        model = m.get("printer_model") or name.removesuffix(f" {NOZZLE} nozzle")
        mm = models.get(model, {})
        area = _points(m.get("printable_area", []))
        bb = _bbox(area)
        excl = []
        ex = _points(m.get("bed_exclude_area", []))
        if _bbox(ex):
            excl.append(_bbox(ex))
        ext_areas = tuple(_bbox(_points(a)) for a in (m.get("extruder_printable_area") or []))
        ext_types = m.get("extruder_type") or ["Direct Drive"]
        problems = []
        process = _pick(procs.get(name, []), m.get("default_print_profile"))
        pla = _pick(plas.get(name, []), (m.get("default_filament_profile") or [None])[0])
        petg = _pick(petgs.get(name, []), None)
        for what, v in (("0.20mm Standard process", process), ("Bambu PLA Basic", pla), ("Bambu PETG Basic", petg)):
            if v is None:
                problems.append(f"no {what} preset compatible with {name}")
        if bb is None:
            problems.append("no printable_area")
        nozzle_counts = tuple(int(float(x)) for x in (m.get("extruder_max_nozzle_count") or ["1"] * len(ext_types)))
        p = Printer(
            id=printer_id(model), name=model, machine=name, process=process, pla=pla, petg=petg,
            printable_area=tuple(area), bed_origin=(bb[0], bb[1]) if bb else (0.0, 0.0),
            bed_size=(bb[2] - bb[0], bb[3] - bb[1]) if bb else (0.0, 0.0),
            printable_height=float(m.get("printable_height", 0) or 0),
            bed_exclude_areas=tuple(excl),
            wrapping_exclude_area=_bbox(_points(m.get("wrapping_exclude_area", []))),
            head_wrap_detect_zone=_bbox(_points(m.get("head_wrap_detect_zone", []))),
            extruders=len(ext_types), nozzles_per_extruder=nozzle_counts,
            hotend_changer=_true(m.get("handle_hotend_as_extruder", "0")),
            extruder_printable_areas=tuple(a for a in ext_areas if a) if len(ext_types) > 1 else (),
            extruder_printable_heights=tuple(float(h) for h in (m.get("extruder_printable_height") or [])
                                             ) if len(ext_types) > 1 else (),
            bed_type=mm.get("default_bed_type", "Textured PEI Plate"),
            unsupported_bed_types=tuple(s for s in str(mm.get("not_support_bed_type", "")).split(";") if s),
            problems=tuple(problems),
        )
        out[p.id] = p
    return out


@lru_cache(maxsize=4)
def _registry(root: str | None) -> dict:
    return build_registry(root)


def load_printers(profiles_dir: str | os.PathLike | None = None) -> dict:
    """Cached :func:`build_registry` (the profile library does not change while running)."""
    return _registry(str(profiles_dir) if profiles_dir else os.environ.get("GRIDFLOCK_BAMBU_PROFILES"))


def get_printer(key: str, profiles_dir=None) -> Printer:
    """Look up by id ("a1-mini"), display name ("Bambu Lab A1 mini") or machine preset name."""
    reg = load_printers(profiles_dir)
    k = str(key).strip()
    if k.lower() in reg:
        return reg[k.lower()]
    for p in reg.values():
        if k in (p.name, p.machine, p.short_name):
            return p
    raise KeyError(f"unknown printer {key!r}; known: {', '.join(sorted(reg))}")


def available_printers(profiles_dir=None) -> list:
    """The printers the web page offers: VERIFIED (in that order) that the profiles provide."""
    reg = load_printers(profiles_dir)
    return [reg[i] for i in VERIFIED if i in reg and reg[i].usable]


def unavailable_printers(profiles_dir=None) -> dict:
    """{id: reason} for every registry printer that is not offered."""
    reg = load_printers(profiles_dir)
    out = {}
    for i, p in reg.items():
        if i in VERIFIED and p.usable:
            continue
        out[i] = "; ".join(p.problems) if p.problems else EXCLUDED_REASONS.get(i, "not verified by slicing")
    return out
