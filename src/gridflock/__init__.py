"""GridFlock (Gridfinity baseplate generator) ported from OpenSCAD.

    generate(params: dict) -> list[Manifold]      # every segment, placed like upstream main()
    Params.from_dict(dict)                         # upstream names/defaults (+ `fn`)
    plan(params) -> list[SegmentDescriptor]        # planning only
    build_segment(desc, params) -> Manifold        # one segment, segment-local frame
    placements(descs, params) -> [(desc, 4x4)]     # layout transforms
"""
from __future__ import annotations

import manifold3d as mf

from . import scad
from .geometry import build_segment
from .layout import flip_matrix, placements
from .params import Params, check_supported
from .planning import PlateLayout, SegmentDescriptor, StackedPlacement, plan, plan_layout

__all__ = ["Params", "SegmentDescriptor", "StackedPlacement", "PlateLayout", "plan", "plan_layout",
           "build_segment", "placements", "flip_matrix", "generate"]


def generate(params: dict | Params) -> list[mf.Manifold]:
    """Every segment placed exactly as upstream main() places it (normal or stacked_print layout)."""
    p = params if isinstance(params, Params) else Params.from_dict(params)
    check_supported(p)
    descs = plan(p)
    cache = {}
    out = []
    for d, m in placements(descs, p):
        if d.key not in cache:
            cache[d.key] = build_segment(d, p)
        out.append(scad.apply(cache[d.key], m))
    return out
