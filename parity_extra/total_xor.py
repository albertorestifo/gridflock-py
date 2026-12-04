"""Whole-plate XOR (all bodies unioned) between the OFF reference and ours: uv run python parity_extra/total_xor.py case"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent)); sys.path.insert(0, str(Path(__file__).parent.parent / "parity"))
import compare  # noqa: E402
import compare_extra as ce  # noqa: E402
import gridflock  # noqa: E402
import manifold3d as mf  # noqa: E402
import trimesh  # noqa: E402

for name in sys.argv[1:]:
    p = ce.case_params(name)
    ref = compare.to_manifold(trimesh.load(ce.render_off(p), process=False))
    ours = mf.Manifold.batch_boolean(gridflock.generate(ce.ours_params(p)), mf.OpType.Add)
    a, b = (ref - ours), (ours - ref)
    print(f"{name}: ref={ref.volume():.3f} ours={ours.volume():.3f} ref-ours={a.volume():.3f} ours-ref={b.volume():.3f}")
    for tag, m in (("ref-ours", a), ("ours-ref", b)):
        for piece in m.decompose():
            if piece.volume() > 0.5:
                print("  ", tag, round(piece.volume(), 3), [round(x, 2) for x in piece.bounding_box()])
