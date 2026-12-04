"""Parameters: every top-level customizer variable of upstream gridflock.scad, same names and defaults.

`fn` is the only addition (upstream hard-codes `$fn=40`).
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, fields

from . import constants as C


@dataclass(frozen=True)
class Params:
    plate_size: tuple = (371, 254)
    bed_size: tuple = (250, 220)

    # [Magnets]
    magnets: bool = False
    magnet_style: int = 1
    magnet_frame_style: int = 1
    magnet_diameter: float = 5.9
    magnet_height: float = 2.25
    magnet_top: float = 0.5
    magnet_bottom: float = 0.75
    magnet_border: float = 2
    magnet_release_width: float = 3

    # [Click Latch (Experimental)]
    click: bool = False
    click_style: int = 1
    click1_distance: float = 1
    click1_steepness: float = 1
    click1_outer_length: float = 30
    click1_inner_length: float = 0
    click1_height: float = 3
    click1_strength: float = 1.6
    click1_wall_strength: float = 1
    clickgroove_gap_length: float = 25
    clickgroove_tab_length: float = 10
    clickgroove_strength: float = 1.4
    clickgroove_wall_strength: float = 1
    clickgroove_depth: float = 0.9

    # [Intersection Puzzle Connector]
    connector_intersection_puzzle: bool = True
    intersection_puzzle_fit: float = 1

    # [Edge Puzzle Connector]
    connector_edge_puzzle: bool = False
    edge_puzzle_count: int = 1
    edge_puzzle_dim: tuple = (10, 2.5)
    edge_puzzle_dim_c: tuple = (3, 1.2)
    edge_puzzle_gap: float = 0.15
    edge_puzzle_magnet_border: bool = True
    edge_puzzle_magnet_border_width: float = 2.5
    edge_puzzle_height_female: float = 2.25
    edge_puzzle_height_male_delta: float = 0.25

    # [Filler]
    filler_x: int = 1
    filler_y: int = 1
    filler_fraction: tuple = (2, 2)
    filler_minimum_size: tuple = (15, 15)
    alignment: tuple = (0.5, 0.5)

    # [Lightweight]
    hollow: bool = False
    hollow_wall: float = 0.8
    hollow_connector_fill: float = 2
    hollow_padding: int = 0
    remove_bottom_lip: bool = False

    # [Numbering]
    numbering: bool = True
    number_depth: float = 0.5
    number_size: float = 3
    number_font: str = "sans-serif"
    number_squeeze_size: float = 2

    # [Chamfer]
    bottom_chamfer: tuple = (0, 0, 0, 0)
    top_chamfer: tuple = (0, 0, 0, 0)

    # [Plate wall]
    plate_wall_thickness: tuple = (0, 0, 0, 0)
    plate_wall_height: tuple = (0, 0)
    plate_wall_above: tuple = (0, 0, 0, 0)
    plate_wall_below: tuple = (0, 0, 0, 0)

    # [openGrid]
    adapter_north: bool = False
    adapter_east: bool = False
    adapter_south: bool = False
    adapter_west: bool = False
    adapter_mode: int = 11

    # [Intersection Holes]
    vertical_screw_style: int = 0
    vertical_screw_diameter: float = 3.2
    vertical_screw_countersink_top: tuple = (0, 0)
    vertical_screw_counterbore_top: tuple = (0, 0)
    vertical_screw_magnet_diameter: float = 6.1
    vertical_screw_magnet_shape: int = 0
    vertical_screw_magnet_chamfer: tuple = (0.2, 0.35)
    vertical_screw_magnet_height: float = 2.1
    vertical_screw_magnet_floor: float = 0
    vertical_screw_magnet_release_diameter: float = 1.5
    vertical_screw_plate_corners: bool = False
    vertical_screw_plate_corner_inset: tuple = (1, 1)
    vertical_screw_plate_edges: bool = False
    vertical_screw_segment_corners: bool = False
    vertical_screw_segment_corner_inset: tuple = (1, 1)
    vertical_screw_segment_edges: bool = False
    vertical_screw_other: bool = False

    # [Horizontal Screws]
    horizontal_screw_wall_north: bool = False
    horizontal_screw_wall_east: bool = False
    horizontal_screw_wall_south: bool = False
    horizontal_screw_wall_west: bool = False
    horizontal_screw_diameter: float = 3.2
    horizontal_screw_countersink_top: tuple = (0, 0)
    horizontal_screw_counterbore_top: tuple = (0, 0)
    horizontal_screw_offset: tuple = (0, 0)

    # [Thumb Screw]
    thumbscrews: bool = False
    thumbscrew_diameter: float = 15.8

    # [Segmentation]
    x_segment_algorithm: int = 0
    y_row_count_first: tuple = (0, 0)
    x_column_count_first: int = 0
    separate_edge_padding: bool = False

    # [Stacked Print]
    stacked_print: bool = False
    stacked_print_layer_height: float = 0.2
    stacked_print_min_gap: float = 0.5
    stacked_print_duplicates: int = 1
    stacked_print_flip_first: int = 0
    stacked_print_flip: int = 1
    stacked_print_slice: float = 0.3

    # [Advanced]
    solid_base: float = 0
    plate_corner_radius: float = 4
    edge_adjust: tuple = (0, 0, 0, 0)
    cell_override: str = ""
    top_slice: float = 0
    test_pattern: int = 0

    # [Hidden]
    click1_steps: int = 15

    # Port addition: OpenSCAD $fn used for every curve (circle, offset(r), rotate_extrude).
    fn: int = C.DEFAULT_FN

    # --- lightweight ---
    # Port additions (see gridflock/lightweight.py). All defaults reproduce upstream output exactly.
    # lightweight_style: 0 = standard (upstream), 1 = lattice (posts at grid intersections + thin ribs).
    lightweight_style: int = 0
    # lattice: square post side at every grid intersection (> 8; straight contact per side = post/2 - 4)
    lattice_post: float = 12
    # lattice: width of the ribs along every grid line
    lattice_rib: float = 1.2
    # lattice: width of the solid band kept along the segment's grid outline
    lattice_rim: float = 3
    # absolute plate top in mm above the profile bottom (0 = off: upstream height; lattice: 3.0).
    # Generalises top_slice; never cuts below 2.5 (end of the bin locating band).
    plate_top: float = 0
    # hollow only: start the hollow core this far above z=0 (closed bottom skin; 0 = upstream open core)
    hollow_bottom_skin: float = 0
    # open-frame padding void (upstream hollow_padding=1 style) for every style; lattice forces it on
    open_frame_padding: bool = False
    # --- end lightweight ---

    # --- stacking ---
    # Port additions (see gridflock/stacking.py). Defaults reproduce upstream planning exactly.
    # segment_strategy: "upstream" = upstream x/y algorithms (with y stagger);
    #                   "max" = segments as large as the bed allows on both axes (greedy, no stagger,
    #                           remainder in one strip per axis).
    segment_strategy: str = "upstream"
    # "max" only: mm kept free on the bed on each axis (bed_size - segment_bed_margin is usable).
    segment_bed_margin: float = 0
    # "max" only: explicit cell counts per segment along x / y (trace entries, upstream plan format);
    # () = greedy. The stacking optimizer (stacking.plan_stacks) fills these with its pick.
    segment_plan_x: tuple = ()
    segment_plan_y: tuple = ()
    # --- end stacking ---

    # ------------------------------------------------------------------ construction
    def __post_init__(self):
        # vectors are stored as tuples so Params stays hashable (geometry caches key on it)
        for f in fields(self):
            v = getattr(self, f.name)
            if isinstance(v, list):
                object.__setattr__(self, f.name, tuple(v))

    @classmethod
    def from_dict(cls, d: dict | None = None) -> "Params":
        d = dict(d or {})
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(d) - names)
        if unknown:
            raise KeyError(f"unknown gridflock parameter(s): {', '.join(unknown)}")
        conv = {}
        for k, v in d.items():
            conv[k] = tuple(v) if isinstance(v, list) else v
        return cls(**conv)

    def replace(self, **kw) -> "Params":
        return dataclasses.replace(self, **kw)

    # ------------------------------------------------------------------ derived values
    @property
    def profile_height(self) -> float:
        """_profile_height: height of the profile part (z>0), minus top/stacked slices."""
        return C.PROFILE_HEIGHT_RAW - self.top_slice - (self.stacked_print_slice if self.stacked_print else 0)

    @property
    def remove_lip(self) -> bool:
        """_remove_bottom_lip"""
        return bool(self.remove_bottom_lip or self.hollow)

    @property
    def magnet_level_height(self) -> float:
        return ((self.magnet_top if self.magnet_style != 0 else 0)
                + (self.magnet_bottom if self.magnet_style != 2 else 0) + self.magnet_height)

    @property
    def extra_height(self) -> float:
        """_extra_height: non-bin levels below z=0 (magnets, solid base)."""
        return (self.magnet_level_height if self.magnets else 0) + self.solid_base

    @property
    def total_height(self) -> float:
        """_total_height"""
        return self.profile_height + self.extra_height


# Features that are outside the scope of this port. Each entry: (description, predicate).
_UNSUPPORTED = (
    ("magnets", lambda p: bool(p.magnets)),
    ("click", lambda p: bool(p.click)),
    ("connector_intersection_puzzle", lambda p: bool(p.connector_intersection_puzzle)),
    ("connector_edge_puzzle", lambda p: bool(p.connector_edge_puzzle)),
    ("numbering", lambda p: bool(p.numbering)),
    ("plate_wall_thickness", lambda p: any(v != 0 for v in p.plate_wall_thickness)),
    ("plate_wall_height", lambda p: any(v != 0 for v in p.plate_wall_height)),
    ("plate_wall_above", lambda p: any(v != 0 for v in p.plate_wall_above)),
    ("plate_wall_below", lambda p: any(v != 0 for v in p.plate_wall_below)),
    ("adapter_north", lambda p: bool(p.adapter_north)),
    ("adapter_east", lambda p: bool(p.adapter_east)),
    ("adapter_south", lambda p: bool(p.adapter_south)),
    ("adapter_west", lambda p: bool(p.adapter_west)),
    ("vertical_screw_plate_corners", lambda p: bool(p.vertical_screw_plate_corners)),
    ("vertical_screw_plate_edges", lambda p: bool(p.vertical_screw_plate_edges)),
    ("vertical_screw_segment_corners", lambda p: bool(p.vertical_screw_segment_corners)),
    ("vertical_screw_segment_edges", lambda p: bool(p.vertical_screw_segment_edges)),
    ("vertical_screw_other", lambda p: bool(p.vertical_screw_other)),
    ("horizontal_screw_wall_north", lambda p: bool(p.horizontal_screw_wall_north)),
    ("horizontal_screw_wall_east", lambda p: bool(p.horizontal_screw_wall_east)),
    ("horizontal_screw_wall_south", lambda p: bool(p.horizontal_screw_wall_south)),
    ("horizontal_screw_wall_west", lambda p: bool(p.horizontal_screw_wall_west)),
    ("thumbscrews", lambda p: bool(p.thumbscrews)),
    ("test_pattern", lambda p: p.test_pattern != 0),
)


def check_supported(p: Params) -> None:
    """Raise NotImplementedError naming every enabled out-of-scope option, and mirror upstream asserts."""
    bad = [name for name, pred in _UNSUPPORTED if pred(p)]
    if bad:
        raise NotImplementedError(
            "gridflock port does not implement: " + ", ".join(bad)
            + " (disable these options; e.g. connector_intersection_puzzle=False, numbering=False)")
    check_upstream_asserts(p)


def check_upstream_asserts(p: Params) -> None:
    """The top-level asserts of gridflock.scad that apply to the ported feature set."""
    if p.hollow and (p.magnets or p.solid_base != 0):
        raise ValueError("Hollow mode only leaves a thin wall around the gridfinity profile, "
                         "so there is nothing left to hold magnets or a solid base.")
    if not p.hollow_wall > 0:
        raise ValueError("hollow_wall must be positive.")
    if not p.hollow_connector_fill >= 0:
        raise ValueError("hollow_connector_fill must not be negative.")
    if not (isinstance(p.fn, int) and p.fn >= 0):
        raise ValueError("fn must be a non-negative int")
