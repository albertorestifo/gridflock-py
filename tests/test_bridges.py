"""G-code bridge gate (job.bridge_stats / bridge_summary) on synthetic Bambu-style G-code."""
from gridflock.job import bridge_stats, bridge_summary

W = 0.4   # line width -> support radius 0.2 (+0.05 tolerance)


def _layer(z, blocks):
    out = [f"; CHANGE_LAYER\n; Z_HEIGHT: {z}\n"]
    for feat, tool, pts in blocks:
        out.append(f"T{tool}\n; FEATURE: {feat}\n; LINE_WIDTH: {W}\n")
        out.append(f"G1 X{pts[0][0]} Y{pts[0][1]} F12000\n")          # travel to the start
        out += [f"G1 X{x} Y{y} E0.1\n" for x, y in pts[1:]]
        out.append("G1 E-0.8 F1800\n")                                 # retract
    return "".join(out)


def _gcode(tmp_path, layers):
    p = tmp_path / "plate_1.gcode"
    p.write_text("; HEADER_BLOCK_START\n" + "".join(layers))
    return p


def _walls():
    # layer below: two walls 3 mm apart (a 2.6 mm gap between the lines' edges) + a cross wall at x = 15
    return _layer(0.2, [("Inner wall", 0, [(0, 0), (20, 0)]), ("Inner wall", 0, [(0, 3), (20, 3)]),
                        ("Inner wall", 0, [(15, 0), (15, 3)])])


def test_cross_bridge_spans_the_gap(tmp_path):
    # zig-zag bridge across the channel: lines of 3.4 mm, connectors of 0.4 mm along it
    pts = [(2, -0.2), (2, 3.2), (2.4, 3.2), (2.4, -0.2), (2.8, -0.2), (2.8, 3.2)]
    g = _gcode(tmp_path, [_walls(), _layer(0.4, [("Bridge", 0, pts)])])
    s = bridge_stats(g, threshold=1.0)["bridge"][0]
    assert s["runs"] == 5 and abs(s["max_mm"] - 3.4) < 1e-6
    span = s["max_span_mm"]
    assert 2.4 < span < 2.7, span          # 3.0 - 2 * (0.2 + 0.05) = 2.5 (sampling 0.1 mm)
    assert s["over"] == 3 and bridge_summary(g, 6.0)["ok"]   # 3 lines > 1 mm, all within 6


def test_lengthwise_bridge_is_unsupported_except_at_the_cross_wall(tmp_path):
    # along the channel, split into collinear pieces (one run); rests only on the cross wall at x = 15
    pts = [(1, 1.5), (6, 1.5), (11, 1.5), (19, 1.5)]
    g = _gcode(tmp_path, [_walls(), _layer(0.4, [("Bridge", 0, pts)])])
    s = bridge_stats(g, threshold=6.0)["bridge"][0]
    assert s["runs"] == 1 and abs(s["max_mm"] - 18) < 1e-6
    assert 13.6 < s["max_span_mm"] < 13.9, s["max_span_mm"]   # x 1 .. 15 - 0.25
    assert s["over"] == 1
    summ = bridge_summary(g, 6.0)
    assert not summ["ok"] and summ["bridge"]["T0"]["over_limit"] == 1


def test_floating_shell_on_support_passes_and_tools_are_kept_apart(tmp_path):
    # a "Floating vertical shell" exactly above a wall of the layer below (another tool) is supported;
    # the same line over the gap on T1 is not
    g = _gcode(tmp_path, [_walls(), _layer(0.4, [("Floating vertical shell", 1, [(0, 0), (20, 0)]),
                                                ("Floating vertical shell", 1, [(0, 1.5), (14, 1.5)])])])
    st = bridge_stats(g, threshold=6.0)
    f = st["floating"][1]
    assert f["runs"] == 2 and f["over"] == 1 and 0 not in st["floating"]
    assert f["top"][0][0] > 13.5 and f["top"][-1][0] == 0.0
    # nothing below at all (first layer of a feature over air): span = full length
    g2 = _gcode(tmp_path, [_layer(0.2, [("Bridge", 0, [(0, 0), (8, 0)])])])
    assert abs(bridge_stats(g2, 6.0)["bridge"][0]["max_span_mm"] - 8) < 1e-6


def test_prime_tower_is_not_support(tmp_path):
    g = _gcode(tmp_path, [_layer(0.2, [("Prime tower", 0, [(0, 0), (20, 0)])]),
                          _layer(0.4, [("Bridge", 0, [(0, 0), (20, 0)])])])
    assert bridge_stats(g, 6.0)["bridge"][0]["max_span_mm"] > 19.9


def test_plate_profiles():
    from types import SimpleNamespace as NS
    from gridflock.job import plate_settings
    from gridflock.params import Params
    from gridflock.stacking import StackParams

    def plan(style, prof="lean"):
        return NS(params=Params(lightweight_style=style), stack_params=StackParams(plate_print_profile=prof))
    std = plate_settings(plan(0))
    assert std["sparse_infill_density"] == "12%" and std["sparse_infill_pattern"] == "crosshatch"
    assert std["top_shell_layers"] == 2 and std["ensure_vertical_shell_thickness"] == "disabled"
    lat = plate_settings(plan(1))
    assert lat["sparse_infill_density"] == "30%" and lat["sparse_infill_pattern"] == "grid"
    assert plate_settings(plan(1, "slicer")) == {}


def test_interface_gate_negative_control(tmp_path):
    # a separator layer printed over 12 % crosshatch (no top skin under it) fails; the same layer on
    # a closed surface passes
    from gridflock.job import interface_support

    def gcode(below):
        lines = ["; Z_HEIGHT: 0.2", "T0", "; FEATURE: Sparse infill", "; LINE_WIDTH: 0.45", "G1 X0 Y0"]
        for y in below:
            lines += [f"G0 X0 Y{y}", f"G1 X20 Y{y} E1"]
        lines += ["; Z_HEIGHT: 0.4", "T1", "; FEATURE: Sparse infill", "; LINE_WIDTH: 0.42"]
        for x in [i * 0.42 for i in range(40)]:
            lines += [f"G0 X{x:.2f} Y0", f"G1 X{x:.2f} Y10 E1"]
        p = tmp_path / "g.gcode"
        p.write_text("\n".join(lines) + "\n")
        return interface_support(p)
    sparse = gcode([i * 3.75 for i in range(3)])               # lines 3.75 mm apart
    solid = gcode([i * 0.45 for i in range(23)])               # closed surface
    assert not sparse["ok"] and sparse["max_mm"] > 3
    assert solid["ok"] and solid["max_mm"] <= 0.5
