"""Parity cases: each maps OpenSCAD -D overrides (applied to upstream gridflock.scad).

Every case disables puzzle connectors and numbering (the user's feature set);
everything else is upstream default unless overridden.
"""

BASE = {"connector_intersection_puzzle": False, "numbering": False}

CASES = {
    # Definition of done: 280x504 drawer, Bambu P2S 256x256 bed
    "dod": {"plate_size": [280, 504], "bed_size": [256, 256]},
    # Upstream default plate/bed
    "default": {},
    # Odd size, dynamic fillers, asymmetric alignment
    "dynamic": {"plate_size": [200, 150], "bed_size": [120, 120], "filler_x": 2, "filler_y": 2,
                "alignment": [0.2, 0.8]},
    # Third-width fillers, edge adjust, incremental x algorithm
    "fraction3": {"plate_size": [300, 230], "bed_size": [180, 180], "filler_fraction": [3, 3],
                  "edge_adjust": [2, 0, 1, 3], "x_segment_algorithm": 1},
    # No filler
    "nofiller": {"plate_size": [190, 100], "bed_size": [256, 256], "filler_x": 0, "filler_y": 0},
    # Upstream stacked print of the DoD config (layout of stacking)
    "dod_stacked": {"plate_size": [280, 504], "bed_size": [256, 256], "stacked_print": True,
                    "stacked_print_duplicates": 2},
    # Lightweight upstream modes
    "hollow": {"plate_size": [180, 130], "bed_size": [256, 256], "hollow": True},
    "nolip": {"plate_size": [180, 130], "bed_size": [256, 256], "remove_bottom_lip": True},
}


def params(name):
    p = dict(BASE)
    p.update(CASES[name])
    return p


def scad_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(scad_value(x) for x in v) + "]"
    if isinstance(v, str):
        return '"' + v + '"'
    return repr(v)
