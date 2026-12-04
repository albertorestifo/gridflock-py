"""Layout: where main() places each segment (normal layout, or stacked_print layout)."""
from __future__ import annotations

import numpy as np

from . import lightweight, scad
from .params import Params
from .planning import SegmentDescriptor


def flip_matrix(flip, total_height: float) -> np.ndarray:
    """flip_segment_conditional(flip)"""
    if flip[0] or flip[1]:
        return (scad.m_translate((0, 0, total_height / 2))
                @ scad.m_rotate((180 if flip[1] else 0, 180 if flip[0] else 0, 0))
                @ scad.m_translate((0, 0, -total_height / 2)))
    return np.eye(4)


def placements(descs: list[SegmentDescriptor], params) -> list[tuple[SegmentDescriptor, np.ndarray]]:
    """(descriptor, 4x4 world transform) for every emitted segment copy, in upstream output order."""
    p = params if isinstance(params, Params) else Params.from_dict(params)
    if not p.stacked_print:
        return [(d, scad.m_translate((d.position[0], d.position[1], 0))) for d in descs]
    # lightweight options change the real plate height; effective_params(p) is p when none is active
    th = lightweight.effective_params(p).total_height
    out = []
    for d in descs:
        for sp in d.stacked:
            out.append((sp.order_index, d, scad.m_translate(sp.position) @ flip_matrix(sp.flip, th)))
    out.sort(key=lambda t: t[0])
    return [(d, m) for _, d, m in out]
