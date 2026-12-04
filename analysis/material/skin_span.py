"""Span the top skin must bridge when plates are sliced with 0 % sparse infill.

Printed flipped, the top skin is the plate's original bottom; with top_shell_layers 3 at 0.2 mm the first
skin layer sits at original z 0.4..0.6 over an empty interior. Interior = section at that height minus
two walls (outer 0.42 + inner 0.45). Span = largest inscribed circle diameter.
    uv run python analysis/material/skin_span.py
"""
import sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "snap")); sys.path.insert(0, str(HERE.parent.parent / "tests"))
import gridflock as g  # noqa: E402
import manifold3d as mf  # noqa: E402
import test_lightweight as T  # noqa: E402
from gridflock import lightweight as lw  # noqa: E402
from gridflock.stacking import StackParams, _tip_and_build_params  # noqa: E402

BASE = {**T.DOD, "segment_strategy": "max", "segment_plan_x": [1, 6], "segment_plan_y": [4, 4, 4]}
for name, kw in {"std": {}, "std_nolip": {"remove_bottom_lip": True}, "lat": {"lightweight_style": 1},
                 "lat_rib08": {"lightweight_style": 1, "lattice_rib": 0.84}}.items():
    p0 = g.Params.from_dict({**BASE, **kw})
    descs = g.plan(p0)
    _, p, h, _ = _tip_and_build_params(lw.for_stacking(p0), StackParams(), descs)
    worst = 0.0
    for d in descs:
        m = g.build_segment(d, p)
        for z in (0.45, 0.65, 0.85):           # first skin layer and the layers just above it
            inner = m.slice(z).offset(-0.87, mf.JoinType.Miter)
            worst = max(worst, T.span(inner))
    print(f"{name:10s} plate {h:.2f} mm  max interior span under the top skin {worst:.2f} mm")
