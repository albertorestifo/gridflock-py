"""Segment planning: a literal port of the planning functions and main() of gridflock.scad.

Float operations are kept in upstream order so results are bit-identical. OpenSCAD semantics that
differ from Python are emulated explicitly: `%` is fmod, out-of-range indexing yields undef
(comparisons with undef are false), fractional indices floor, `[a:b]` with b<a is empty.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import constants as C
from .params import Params

DIM = C.BASEPLATE_DIMENSIONS


# ---------------------------------------------------------------------------- scad helpers
def smod(a, b):
    """OpenSCAD `%` (C fmod, sign of the dividend). Returns int for int operands."""
    r = math.fmod(a, b)
    if isinstance(a, int) and isinstance(b, int):
        return int(r)
    return r


def _idx(lst, i):
    """OpenSCAD indexing: undef (None) when out of range; fractional indices floor."""
    if i is None:
        return None
    i = math.floor(i)
    if 0 <= i < len(lst):
        return lst[i]
    return None


def _floor(x):
    return int(math.floor(x))


def _ceil(x):
    return int(math.ceil(x))


def scad_range(a, b):
    """[a:1:b] for integer-ish bounds; empty when b < a."""
    return range(int(a), int(math.floor(b)) + 1) if b >= a else range(0)


def cumulate(trace):
    """cumulate([1, 1, 0.5]) -> [0, 1, 2, 2.5]"""
    out = [0]
    c = 0
    for t in trace:
        c = c + t
        out.append(c)
    return out


def sum_sub_vector(vector, until):
    s = 0
    for i in range(until):
        s = s + vector[i]
    return s


def scad_slice(vector, start, length):
    return [vector[i] for i in range(len(vector)) if start <= i < start + length]


def quicksort(arr, lte):
    if len(arr) <= 1:
        return list(arr)
    pivot = arr[_floor(len(arr) / 2)]
    lte_cache = [lte(x, pivot) for x in arr]
    lte_cache_inv = [lte(pivot, x) for x in arr]
    lt = [arr[i] for i in range(len(arr)) if lte_cache[i] and not lte_cache_inv[i]]
    eq = [arr[i] for i in range(len(arr)) if lte_cache[i] and lte_cache_inv[i]]
    gt = [arr[i] for i in range(len(arr)) if not lte_cache[i] and lte_cache_inv[i]]
    return quicksort(lt, lte) + eq + quicksort(gt, lte)


def least_index(vec):
    """Index of the lowest value; ties resolve to the *last* occurrence (upstream recursion)."""
    assert len(vec) > 0
    best = len(vec) - 1
    for start in range(len(vec) - 2, -1, -1):
        if vec[best] > vec[start]:
            best = start
    return best


# ---------------------------------------------------------------------------- global traces
def compute_global_trace_fraction(integer_fraction, length_norm):
    scaled = _floor(length_norm * integer_fraction)
    whole = _floor(scaled / integer_fraction)
    part = scaled - whole * integer_fraction
    return [1 for _ in scad_range(0, whole - 1)] + [1 / integer_fraction for _ in scad_range(0, part - 1)]


def compute_global_trace_dynamic(minimum_size_norm, length_norm):
    dyn = smod(length_norm, 1)
    expand_last = dyn < minimum_size_norm
    total = _floor(length_norm) + (0 if expand_last else 1)
    return [1 for _ in scad_range(0, total - 2)] + [smod(length_norm, 1) + (1 if expand_last else 0)]


def compute_global_trace(algorithm, integer_fraction, minimum_size_norm, length_norm):
    if algorithm == C.FILLER_NONE:
        return [1 for _ in scad_range(0, _floor(length_norm) - 1)]
    if algorithm == C.FILLER_INTEGER:
        return compute_global_trace_fraction(integer_fraction, length_norm)
    return compute_global_trace_dynamic(minimum_size_norm, length_norm)


# ---------------------------------------------------------------------------- axis plans
class AxisPlanner:
    """The axis planning functions; holds the few globals they read (separate_edge_padding, y_row_count_first)."""

    def __init__(self, separate_edge_padding: bool, y_row_count_first=(0, 0)):
        self.sep = bool(separate_edge_padding)
        self.y_row_count_first = tuple(y_row_count_first)

    def padding_unless_separate(self, p):
        return min(0, p) if self.sep else p

    def segments_per_axis(self, trace, bed_norm, start_padding_norm=0, end_padding_norm=0):
        index_assignments = []
        i, segment_i, segment_size = 0, 0, start_padding_norm
        while i < len(trace):
            index_assignments.append((segment_i, segment_size))
            begin_new = segment_size + trace[i] > bed_norm
            segment_i = segment_i + (1 if begin_new else 0)
            segment_size = (0 if begin_new else segment_size) + trace[i]
            i = i + 1
        last = index_assignments[len(trace) - 1]
        split_last = last[1] + trace[len(trace) - 1] + end_padding_norm > bed_norm
        return last[0] + (2 if split_last else 1)

    def plan_axis_ideal(self, trace, bed_norm, start_padding_norm=0, end_padding_norm=0):
        pus = self.padding_unless_separate
        cumulated = cumulate(trace)
        total_size = cumulated[len(trace)] + pus(start_padding_norm) + pus(end_padding_norm)
        segment_count = self.segments_per_axis(trace, bed_norm, pus(start_padding_norm), pus(end_padding_norm))
        avg_segment_size = total_size / segment_count
        segment_count_with_padding = (segment_count + (1 if self.sep and start_padding_norm > 0 else 0)
                                      + (1 if self.sep and end_padding_norm > 0 else 0))
        assignments = []
        for i in scad_range(0, len(trace) - 1):
            center = cumulated[i] + trace[i] / 2 + pus(start_padding_norm)
            norm_ix = center / avg_segment_size
            a = (norm_ix - 1) if smod(norm_ix, 1) == 0 else math.floor(norm_ix)
            assignments.append(a + (1 if self.sep and start_padding_norm > 0 else 0))
        return [sum(1 for a in assignments if a == i) for i in scad_range(0, segment_count_with_padding - 1)]

    def plan_axis_incremental_vars(self, trace, bed_norm, start_padding_norm=0, end_padding_norm=0,
                                   force_first=None):
        if not bed_norm > 1:
            raise ValueError("assertion failed: bed_norm > 1 (bed too small for a single cell)")
        n = len(trace)
        cumulated = cumulate(trace)
        if cumulated[n] + start_padding_norm + end_padding_norm <= bed_norm:
            return [n, -1, -1]
        mid = _floor(bed_norm)

        def compute_end(first):
            e = smod(n - first, mid)
            return mid if e == 0 else e

        first_p = _floor(bed_norm - start_padding_norm) if force_first is None else force_first
        end_p = compute_end(first_p)
        last_trace = _idx(trace, n - 1)
        c_end = _idx(cumulated, n - end_p)
        cond_a = end_p == 1 and last_trace is not None and last_trace < 1
        cond_b = c_end is not None and (cumulated[n] - c_end + end_padding_norm) > bed_norm
        shift = cond_a or cond_b
        first = first_p - 1 if shift else first_p
        end = compute_end(first)
        return [first, mid, end]

    def vars_to_incremental(self, trace, vars_, start_padding_norm=0, end_padding_norm=0):
        axis_norm = len(trace)
        first, mid, end = vars_
        before = [0] if self.sep and start_padding_norm > 0 else []
        after = [0] if self.sep and end_padding_norm > 0 else []
        if mid == -1:
            body = [first]
        else:
            body = []
            i, pos = 0, 0
            while pos < axis_norm:
                body.append(first if i == 0 else (end if pos + mid >= axis_norm else mid))
                i = i + 1
                pos = first + mid * (i - 1)
        return before + body + after

    @staticmethod
    def score_plan_b(plan_a, plan_b):
        too_small_start = plan_b[0] == 1
        too_small_end = plan_b[2] == 1
        distance_start = abs(plan_a[0] - plan_b[0])
        distance_end = abs(plan_a[2] - plan_b[2])
        return (20 if too_small_start else 0) + (20 if too_small_end else 0) - distance_start - distance_end

    def plan_axis_staggered(self, trace, bed_norm, start_padding_norm=0, end_padding_norm=0):
        if not bed_norm > 1:
            raise ValueError("assertion failed: bed_norm > 1 (bed too small for a single cell)")
        pus = self.padding_unless_separate
        yrc = self.y_row_count_first

        def plan_vars(force_first):
            return self.plan_axis_incremental_vars(trace, bed_norm, pus(start_padding_norm),
                                                   pus(end_padding_norm), force_first)

        def plan_size(v):
            return 1 if v[1] == -1 else (len(trace) - v[0] - v[2]) / v[1] + 2

        def v2i(v):
            return self.vars_to_incremental(trace, v, start_padding_norm, end_padding_norm)

        plan_a1 = plan_vars(None if yrc[0] <= 0 else yrc[0])
        plan_a2 = plan_a1 if (plan_a1[1] == -1 or plan_a1[2] >= 2 or plan_a1[0] <= 2) else plan_vars(plan_a1[0] - 1)
        if yrc[1] > 0:
            return [v2i(plan_a1), v2i(plan_vars(yrc[1]))]
        if plan_a1[1] <= 1:
            return [v2i(plan_a1), v2i(plan_a1)]
        plan_b_shift1 = plan_vars(plan_a2[0] - 1)
        scores = []
        shift, plan, best_size = 1, plan_b_shift1, plan_size(plan_b_shift1)
        while shift < plan_a2[0] and plan_size(plan) <= best_size:
            scores.append(self.score_plan_b(plan_a2, plan))
            shift = shift + 1
            plan = plan_vars(plan_a2[0] - shift)
        shift = least_index(scores) + 1
        return [v2i(plan_a2), v2i(plan_vars(plan_a2[0] - shift))]


_MAX_EPS = 1e-9


def plan_axis_max(trace, bed_norm, start_padding_norm=0, end_padding_norm=0, separate_edge_padding=False):
    """segment_strategy="max" (port addition, not upstream): greedy from the start of the axis.

    Every segment takes as many cells as fit on the bed (the first one carries the start padding,
    the last one the end padding), so all segments are full size except one remainder strip at the
    end. With separate_edge_padding the paddings become their own 0-cell segments, as upstream.
    Returns cell counts per segment (upstream plan format).
    """
    n = len(trace)
    if n == 0:
        return [0]
    sp = 0 if separate_edge_padding else start_padding_norm
    ep = 0 if separate_edge_padding else end_padding_norm
    out = [0] if separate_edge_padding and start_padding_norm > 0 else []
    i = 0
    while i < n:
        size = sp if i == 0 else 0
        j = i
        while j < n and size + trace[j] <= bed_norm + _MAX_EPS:
            size += trace[j]
            j += 1
        if j == i:
            raise ValueError("segment_strategy=max: bed too small for a single cell (plus padding)")
        if j == n and size + ep > bed_norm + _MAX_EPS:
            # the end padding does not fit: leave the last cell for a final strip
            if j - i <= 1:
                raise ValueError("segment_strategy=max: end padding does not fit on the bed")
            j -= 1
        out.append(j - i)
        i = j
    if separate_edge_padding and end_padding_norm > 0:
        out.append(0)
    return out


def axis_split_options(trace, bed_norm, start_padding_norm=0, end_padding_norm=0, extra_segments=2):
    """segment_strategy="max" search space for one axis (port addition).

    For k = k_min .. k_min + extra_segments segments: greedy from the start (remainder last),
    greedy from the end (remainder first), and balanced splits (bigger pieces first / last).
    Only splits whose every segment (with its padding) fits bed_norm are returned, deduplicated.
    """
    n = len(trace)
    cum = cumulate(trace)

    def fits(pl):
        if sum(pl) != n or any(c <= 0 for c in pl):
            return False
        i = 0
        for si, c in enumerate(pl):
            size = cum[i + c] - cum[i] + (start_padding_norm if si == 0 else 0) \
                + (end_padding_norm if si == len(pl) - 1 else 0)
            if size > bed_norm + _MAX_EPS:
                return False
            i += c
        return True

    out = []

    def add(pl):
        pl = list(pl)
        if fits(pl) and pl not in out:
            out.append(pl)

    greedy = plan_axis_max(trace, bed_norm, start_padding_norm, end_padding_norm)
    add(greedy)
    rev = plan_axis_max(list(reversed(trace)), bed_norm, end_padding_norm, start_padding_norm)
    add(list(reversed(rev)))
    k_min = min(len(greedy), len(rev))
    for k in range(k_min, min(n, k_min + extra_segments) + 1):
        q, r = divmod(n, k)
        add([q + 1] * r + [q] * (k - r))
        add([q] * (k - r) + [q + 1] * r)
        # k-1 equal pieces as big as possible + one remainder (first or last)
        for m in range(-(-n // k), n + 1):
            rem = n - m * (k - 1)
            if rem <= 0:
                break
            add([m] * (k - 1) + [rem])
            add([rem] + [m] * (k - 1))
    return out


# ---------------------------------------------------------------------------- descriptors
@dataclass(frozen=True)
class StackedPlacement:
    order_index: int            # i in main()'s output loop (z layer index)
    position: tuple             # (x, y, z) translation applied after the flip
    flip: tuple                 # (flip_x, flip_y) booleans


@dataclass(frozen=True)
class SegmentDescriptor:
    segi: tuple                 # (segix, segiy) segment index in the plan grid
    trace: tuple                # (trace_x, trace_y): cell sizes in grid units (slices of the global trace)
    padding: tuple              # (N, E, S, W) mm
    connector: tuple            # (N, E, S, W) booleans: neighbouring segment on that side
    size: tuple                 # segment size in mm, as segment() computes it (geometry)
    layout_size: tuple          # segment size in mm, as main() computes it (placement)
    global_segment_index: int
    global_cell_index: tuple
    global_cell_count: tuple
    position: tuple             # (x, y) normal-layout translation
    stacked: tuple = ()         # StackedPlacement per copy (stacked_print only), in output order
    # port addition (stacking): extra outline corners to round like a drawer corner, by name
    # ("SW", "NW", "SE", "NE"); () = upstream (only corners between two non-connector sides)
    round_corners: tuple = ()

    @property
    def key(self):
        """Geometry cache key: everything build_segment() depends on."""
        k = (self.trace, self.padding, self.connector, self.global_cell_index, self.global_cell_count)
        return k + (self.round_corners,) if self.round_corners else k

    @property
    def piece_key(self):
        """The planned piece this descriptor is a copy of (key without stacking's extra rounding)."""
        return (self.trace, self.padding, self.connector, self.global_cell_index, self.global_cell_count)


@dataclass(frozen=True)
class PlateLayout:
    """Global planning results of main()."""
    global_trace: tuple
    plate_padding: tuple
    bed_norm: tuple
    plan_x: tuple
    plans_y: tuple


def compute_segment_size(trace, padding):
    """segment()'s size (function compute_segment_size(trace, padding))."""
    return (
        DIM[0] * cumulate(trace[0])[len(trace[0])] + padding[C.EAST] + padding[C.WEST],
        DIM[1] * cumulate(trace[1])[len(trace[1])] + padding[C.NORTH] + padding[C.SOUTH],
    )


def plan_layout(p: Params) -> PlateLayout:
    return _plan(p)[0]


def plan(params) -> list[SegmentDescriptor]:
    """main(): list of unique segment descriptors, in upstream output order
    (all_segments order, or area-sorted when stacked_print)."""
    p = params if isinstance(params, Params) else Params.from_dict(params)
    return _plan(p)[1]


def _plan(p: Params):
    global_trace = (
        compute_global_trace(p.filler_x, p.filler_fraction[0], p.filler_minimum_size[0] / DIM[0], p.plate_size[0] / DIM[0]),
        compute_global_trace(p.filler_y, p.filler_fraction[1], p.filler_minimum_size[1] / DIM[1], p.plate_size[1] / DIM[1]),
    )
    gtc = (cumulate(global_trace[0]), cumulate(global_trace[1]))
    nx, ny = len(global_trace[0]), len(global_trace[1])
    plate_padding_sum = (
        p.plate_size[0] - gtc[0][nx] * DIM[0],
        p.plate_size[1] - gtc[1][ny] * DIM[1],
    )
    base = [
        plate_padding_sum[1] * (1 - p.alignment[1]),  # NORTH
        plate_padding_sum[0] * (1 - p.alignment[0]),  # EAST
        plate_padding_sum[1] * p.alignment[1],  # SOUTH
        plate_padding_sum[0] * p.alignment[0],  # WEST
    ]
    plate_padding = [(base[i] + p.edge_adjust[i]) + p.plate_wall_thickness[i] for i in range(4)]
    connector_margin = max(C.INTERSECTION_PUZZLE_MARGIN if p.connector_intersection_puzzle else 0,
                           p.edge_puzzle_dim_c[1] + p.edge_puzzle_dim[1] if p.connector_edge_puzzle else 0)
    bed_norm = ((p.bed_size[0] - connector_margin) / DIM[0], (p.bed_size[1] - connector_margin) / DIM[1])
    start_padding_norm = (plate_padding[C.WEST] / DIM[0], plate_padding[C.SOUTH] / DIM[1])
    end_padding_norm = (plate_padding[C.EAST] / DIM[0], plate_padding[C.NORTH] / DIM[1])

    ap = AxisPlanner(p.separate_edge_padding, p.y_row_count_first)
    strategy = getattr(p, "segment_strategy", "upstream")
    if strategy == "max":
        # stacking addition: biggest segments the bed allows, both axes, no y stagger
        usable = ((p.bed_size[0] - connector_margin - p.segment_bed_margin) / DIM[0],
                  (p.bed_size[1] - connector_margin - p.segment_bed_margin) / DIM[1])
        plan_x = (list(p.segment_plan_x) if p.segment_plan_x else
                  plan_axis_max(global_trace[0], usable[0], start_padding_norm[0], end_padding_norm[0],
                                p.separate_edge_padding))
        plan_y_max = (list(p.segment_plan_y) if p.segment_plan_y else
                      plan_axis_max(global_trace[1], usable[1], start_padding_norm[1], end_padding_norm[1],
                                    p.separate_edge_padding))
        for ax, pl in ((0, plan_x), (1, plan_y_max)):
            if sum(pl) != len(global_trace[ax]) or any(c < 0 for c in pl):
                raise ValueError(f"segment_plan_{'xy'[ax]} {tuple(pl)} must split the {len(global_trace[ax])} "
                                 f"cells of that axis")
        plans_y = [plan_y_max, list(plan_y_max)]
    elif strategy != "upstream":
        raise ValueError(f"segment_strategy must be 'upstream' or 'max', not {strategy!r}")
    elif p.x_segment_algorithm == C.SEGMENT_ALGORITHM_IDEAL:
        plan_x = ap.plan_axis_ideal(global_trace[0], bed_norm[0], start_padding_norm[0], end_padding_norm[0])
    else:
        plan_x = ap.vars_to_incremental(
            global_trace[0],
            ap.plan_axis_incremental_vars(global_trace[0], bed_norm[0], start_padding_norm[0], end_padding_norm[0],
                                          None if p.x_column_count_first == 0 else p.x_column_count_first),
            start_padding_norm[0], end_padding_norm[0])
    if strategy == "upstream":
        plans_y = ap.plan_axis_staggered(global_trace[1], bed_norm[1], start_padding_norm[1], end_padding_norm[1])
    plans_y_cumulate = [cumulate(pl) for pl in plans_y]
    plan_x_cumulate = cumulate(plan_x)

    plans_y_collapsed = [[seg for seg in pl if seg != 0] for pl in plans_y]
    plans_y_collapsed_cumulate = [cumulate(pl) for pl in plans_y_collapsed]

    def get_plan_y(segix):
        return (plans_y_collapsed if plan_x[segix] == 0 else plans_y)[segix % 2]

    def get_plan_y_cumulate(segix):
        return (plans_y_collapsed_cumulate if plan_x[segix] == 0 else plans_y_cumulate)[segix % 2]

    def compute_segment_padding(segi):
        return (
            plate_padding[C.NORTH] if segi[1] == len(get_plan_y(segi[0])) - 1 else 0,
            plate_padding[C.EAST] if segi[0] == len(plan_x) - 1 else 0,
            plate_padding[C.SOUTH] if segi[1] == 0 else 0,
            plate_padding[C.WEST] if segi[0] == 0 else 0,
        )

    def get_cells_cumulated_before(plan_y_cumulate, segi):
        return (gtc[0][plan_x_cumulate[segi[0]]], gtc[1][plan_y_cumulate[segi[1]]])

    def main_segment_size(segi):
        pyc = get_plan_y_cumulate(segi[0])
        before = get_cells_cumulated_before(pyc, segi)
        after = get_cells_cumulated_before(pyc, (segi[0] + 1, segi[1] + 1))
        sp = compute_segment_padding(segi)
        return (
            sp[C.WEST] + sp[C.EAST] + (after[0] - before[0]) * DIM[0],
            sp[C.NORTH] + sp[C.SOUTH] + (after[1] - before[1]) * DIM[1],
        )

    def compute_segment_area(segi):
        s = main_segment_size(segi)
        return s[0] * s[1]

    def position_standard(segi):
        all_size = (
            plate_padding[C.WEST] + plate_padding[C.EAST] + gtc[0][nx] * DIM[0] + (len(plan_x) - 1) * C.SEGMENT_GAP,
            plate_padding[C.SOUTH] + plate_padding[C.NORTH] + gtc[1][ny] * DIM[1]
            + (len(get_plan_y(segi[0])) - 1) * C.SEGMENT_GAP,
        )
        before = get_cells_cumulated_before(get_plan_y_cumulate(segi[0]), segi)
        size = main_segment_size(segi)
        return (
            -all_size[0] / 2 + before[0] * DIM[0] + (plate_padding[C.WEST] if segi[0] != 0 else 0) + size[0] / 2
            + segi[0] * C.SEGMENT_GAP,
            -all_size[1] / 2 + before[1] * DIM[1] + (plate_padding[C.SOUTH] if segi[1] != 0 else 0) + size[1] / 2
            + segi[1] * C.SEGMENT_GAP,
        )

    # lightweight options change the real plate height (effective_params(p) is p when none is active)
    from .lightweight import effective_params
    _th = effective_params(p).total_height
    total_height_ceil = (_ceil(_th / p.stacked_print_layer_height + p.stacked_print_min_gap)
                         * p.stacked_print_layer_height) if p.stacked_print else 0

    def position_stacked(zi, segi, flip):
        sp = compute_segment_padding(segi)
        size = main_segment_size(segi)
        return (
            size[0] / 2 - sp[C.EAST if flip[0] else C.WEST],
            size[1] / 2 - sp[C.NORTH if flip[1] else C.SOUTH],
            total_height_ceil * zi,
        )

    all_segments = [(sx, sy) for sx in range(len(plan_x)) for sy in range(len(get_plan_y(sx)))]
    if p.stacked_print:
        segments_in_order = quicksort(all_segments,
                                      lte=lambda a, b: compute_segment_area(a) >= compute_segment_area(b))
    else:
        segments_in_order = all_segments

    duplicates = p.stacked_print_duplicates if p.stacked_print else 1
    stacked = {s: [] for s in segments_in_order}
    for i in range(len(segments_in_order) * duplicates):
        segi = segments_in_order[i // duplicates]
        if p.stacked_print:
            mode = p.stacked_print_flip_first if i == 0 else p.stacked_print_flip
            flip = (mode == C.FLIP_X, mode == C.FLIP_Y)
            stacked[segi].append(StackedPlacement(i, position_stacked(i, segi, flip), flip))

    descs = []
    for segi in segments_in_order:
        plan_y = get_plan_y(segi[0])
        plan_y_cumulate = get_plan_y_cumulate(segi[0])
        trace = (
            tuple(scad_slice(global_trace[0], plan_x_cumulate[segi[0]], plan_x[segi[0]])),
            tuple(scad_slice(global_trace[1], plan_y_cumulate[segi[1]], plan_y[segi[1]])),
        )
        padding = compute_segment_padding(segi)
        connector = (
            segi[1] != len(plan_y) - 1,
            segi[0] != len(plan_x) - 1,
            segi[1] != 0,
            segi[0] != 0,
        )
        descs.append(SegmentDescriptor(
            segi=segi,
            trace=trace,
            padding=padding,
            connector=connector,
            size=compute_segment_size(trace, padding),
            layout_size=main_segment_size(segi),
            global_segment_index=segi[1] + _ceil(segi[0] / 2) * len(plans_y[0]) + _floor(segi[0] / 2) * len(plans_y[1]),
            global_cell_index=(sum_sub_vector(plan_x, segi[0]), sum_sub_vector(plan_y, segi[1])),
            global_cell_count=(nx, ny),
            position=position_standard(segi),
            stacked=tuple(stacked[segi]),
        ))
    layout = PlateLayout(
        global_trace=(tuple(global_trace[0]), tuple(global_trace[1])),
        plate_padding=tuple(plate_padding),
        bed_norm=bed_norm,
        plan_x=tuple(plan_x),
        plans_y=(tuple(plans_y[0]), tuple(plans_y[1])),
    )
    return layout, descs
