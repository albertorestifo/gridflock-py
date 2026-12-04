"""Named constants, copied from upstream as the same expressions (so floats are bit-identical).

Sources:
- gridfinity-rebuilt-openscad/src/core/gridfinity-baseplate.scad (pinned submodule)
- gridflock.scad (top level `_` constants)
"""

# ---- gridfinity-rebuilt-openscad: core/gridfinity-baseplate.scad ----
BASEPLATE_DIMENSIONS = (42, 42)
BASEPLATE_HEIGHT = 5
BASEPLATE_OUTER_DIAMETER = 8
BASEPLATE_PROFILE = (
    (0, 0),  # Innermost bottom point
    (0.7, 0.7),  # Up and out at a 45 degree angle
    (0.7, (0.7 + 1.8)),  # Straight up
    ((0.7 + 2.15), (0.7 + 1.8 + 2.15)),  # Up and out at a 45 degree angle
)
BASEPLATE_OUTER_RADIUS = BASEPLATE_OUTER_DIAMETER / 2
BASEPLATE_INNER_RADIUS = BASEPLATE_OUTER_RADIUS - BASEPLATE_PROFILE[3][0]
BASEPLATE_INNER_DIAMETER = BASEPLATE_INNER_RADIUS * 2

# ---- gridflock.scad ----
# actual height of a gridfinity profile with no extra clearance (z>0 part)
PROFILE_HEIGHT_RAW = 4.65
# horizontal distance from the sweep path to the vertical (waist) section of the profile
PROFILE_WAIST_OFFSET = BASEPLATE_INNER_RADIUS + BASEPLATE_PROFILE[1][0]
# height of the bottom lip of the profile
PROFILE_LIP_HEIGHT = BASEPLATE_PROFILE[1][1]
# the maximum width of the baseplate profile
BASEPLATE_MAX_STRENGTH = BASEPLATE_PROFILE[3][0]

# gap between segments in the normal (non-stacked) output layout
SEGMENT_GAP = 10

# epsilons used by upstream's cutter()/cell_core()/padding_void()
CUTTER_EPS = 0.001
CORE_EPS = 0.001
VOID_EPS = 0.01
# chamfer prisms extend this far beyond the segment edges
CHAMFER_EXTEND = 10
# chamfer_triangle(): extend far into -x/-y
CHAMFER_TRIANGLE_EXTEND = 20
# padding_void(): openings narrower than this stay solid
HOLLOW_MIN_OPENING = 3

# upstream $fn
DEFAULT_FN = 40

NORTH, EAST, SOUTH, WEST = 0, 1, 2, 3

CELL_STYLE_NORMAL = "c"
CELL_STYLE_SOLID = "s"
CELL_STYLE_EMPTY = "e"

SEGMENT_ALGORITHM_IDEAL = 0
SEGMENT_ALGORITHM_INCREMENTAL = 1

FILLER_NONE = 0
FILLER_INTEGER = 1
FILLER_DYNAMIC = 2

FLIP_OFF = 0
FLIP_X = 1
FLIP_Y = 2

HOLLOW_PADDING_SOLID = 0
HOLLOW_PADDING_OPEN_FRAME = 1

# connector margin values (main(): keep bed edge clear for connectors)
INTERSECTION_PUZZLE_MARGIN = 3.5
