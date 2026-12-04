"""Render each lightweight style: 3D view of a plate corner + section through a cell row.

    uv run --with matplotlib python docs/lightweight/render.py

Config: 190x150 plate, no fillers (11/12 mm padding, so the open-frame padding shows).
"""
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import manifold3d as mf  # noqa: E402
import numpy as np  # noqa: E402
from mpl_toolkits.mplot3d.art3d import Poly3DCollection  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "tests"))
import test_lightweight as T  # noqa: E402

import gridflock as g  # noqa: E402

CROP = 75.0


def corner(m, desc):
    sx, sy = desc.size
    box = mf.Manifold.cube([CROP, CROP, 20]).translate([-sx / 2 - 0.01, -sy / 2 - 0.01, -5])
    return (m ^ box).translate([sx / 2, sy / 2, 0])


def draw3d(ax, m, title):
    mesh = m.to_mesh()
    v = np.asarray(mesh.vert_properties)[:, :3]
    t = np.asarray(mesh.tri_verts)
    tri = v[t]
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    n /= np.maximum(np.linalg.norm(n, axis=1), 1e-12)[:, None]
    light = np.array([-0.4, -0.6, 0.7]); light /= np.linalg.norm(light)
    shade = 0.35 + 0.65 * np.clip(n @ light, 0, 1)
    base = np.array([0.30, 0.55, 0.85])
    col = np.clip(shade[:, None] * base[None, :] + 0.1, 0, 1)
    pc = Poly3DCollection(tri, facecolors=col, edgecolors="none", linewidths=0)
    ax.add_collection3d(pc)
    ax.set_xlim(0, CROP); ax.set_ylim(0, CROP); ax.set_zlim(0, 6)
    ax.set_box_aspect((CROP, CROP, 6 * 3), zoom=1.45)  # z exaggerated x3
    ax.view_init(elev=38, azim=-62)
    ax.set_axis_off()
    ax.set_title(title, fontsize=10)


def draw_section(ax, m, at_y, x0, x1, title):
    """Section by the plane y = at_y (segment-local), x window [x0, x1]."""
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path as MPath
    sec = m.rotate([90, 0, 0]).slice(at_y)  # polygons in (x, -z)
    verts, codes = [], []
    for poly in sec.to_polygons():
        p = np.asarray(poly) * [1, -1]
        verts += list(p) + [p[0]]
        codes += [MPath.MOVETO] + [MPath.LINETO] * (len(p) - 1) + [MPath.CLOSEPOLY]
    if verts:
        ax.add_patch(PathPatch(MPath(verts, codes), fc="#4a7fc0", ec="#1d3557", lw=0.5, zorder=2))
    ax.axhspan(0.7, 2.5, color="#e9c46a", alpha=0.5, lw=0, zorder=0)  # bin locating band
    ax.set_xlim(x0, x1); ax.set_ylim(-0.2, 4.9)
    ax.set_aspect("equal")
    ax.set_title(title, fontsize=8)
    ax.tick_params(labelsize=7)


def main():
    for style in T.STYLES:
        p, segs = T.segments("padded", style)
        d, m = segs[0]
        sx, sy = d.size
        xs, ys = g.lightweight.grid_lines(d)
        cy = T.cells(d)[(0, 0)][0][1]
        fig = plt.figure(figsize=(10, 8.5))
        gs = fig.add_gridspec(2, 3, height_ratios=[3.2, 1])
        ax = fig.add_subplot(gs[0, :], projection="3d")
        top = m.bounding_box()[5]
        draw3d(ax, corner(m, d), f"{style}: {m.volume() / 1000:.1f} cm3 per 4x3 segment (190x150 plate), "
                                 f"top {top:.2f} mm = {T.layers(m)} layers @0.2   [corner, z x3]")
        draw_section(fig.add_subplot(gs[1, 0]), m, cy, -sx / 2, xs[0] + 8, "plate edge + padding (y = cell centre)")
        draw_section(fig.add_subplot(gs[1, 1]), m, cy, xs[1] - 7, xs[1] + 7, "inner grid line (y = cell centre)")
        draw_section(fig.add_subplot(gs[1, 2]), m, ys[1], xs[1] - 10, xs[1] + 10, "along grid line through post")
        fig.subplots_adjust(left=0.04, right=0.99, top=0.97, bottom=0.04, hspace=0.05, wspace=0.15)
        path = HERE / f"{style}.png"
        fig.savefig(path, dpi=110)
        plt.close(fig)
        print(path)


if __name__ == "__main__":
    main()
