# Two-material stacked print: design spec

Replaces GridFlock's air-gap stacking (`compute_segment_position_stacked`, one fused body, slicer supports).
Target: PLA plates (filament 1) + PETG separators (filament 2), Bambu P2S 256³, slicer supports **off**.
Not yet printed or sliced; items marked **[verify]** need a test slice/print.

## 0. Facts taken from the source

Profile (`_BASEPLATE_PROFILE`): `(0,0) (0.7,0.7) (0.7,2.5) (2.85,4.65)`, pitch 42, outer radius 4.

| | rib at original bottom | rib at original top | cell through-hole (narrowest) |
|---|---|---|---|
| solid | 5.7 mm flat | knife edge (0 mm) | 36.3 mm sq, r 1.15 |
| `remove_bottom_lip` | 4.3 mm flat | knife edge | 37.7 mm sq, r 1.85 |
| `hollow` (wall 0.8) | two 0.8 mm rims, 2.7 mm open channel between | knife edge, 0.8 mm solid roof | 37.7 mm sq |

Upright, a plate has no overhang. Flipped, its only down-facing faces are the top land and the two chamfers, which are **exactly 45°**.

## 1. Orientation and alignment

Candidates, per interface (upper on lower), 6x6 solid plate:

| scheme | upper needs | lower offers | supported | PETG / interface |
|---|---|---|---|---|
| all upright | 5.7 mm rib | knife edge | no | - |
| alternate U/F | land on land, then rib on rib | same | land-on-land marginal | ~2 g / ~8 g alternating |
| **all flipped** | land (0.9 mm) | 5.7 / 4.3 mm rib centred under it | **yes, 100 %** | **~2.6 g** |
| all flipped, hollow | land | rims either side of a 2.7 mm channel | by bridging | ~10 g |

**Decision (revised 2026-12-04): every plate flipped except the bed plate, which is upright by default** (a flipped bed plate stood on its crest lands only, about 30–40 % of its footprint, and a corner lifted in the adhoc 480 × 504 print; see material-analysis.md section 0). Originally: **every plate flipped, including the first**, lattice-aligned. One interface type, smallest separator, land always centred on the rib below. The bed sees only the lands (about 5 % of the footprint) **[verify adhesion on textured PEI]**; `first_plate_upright` is an escape hatch (flat ribs on the bed, but interface 1 becomes land-on-land with a 0.4 mm separator cantilever each side).

Hollow keeps the same scheme; the separator becomes a rib-wide strip bridging rim to rim, 3 layers instead of 2. Span is 2.7 mm along a rib, but the 4-way intersections are hollow too when there are no screw sites: by arithmetic the pocket is about 5.3 mm across the diagonal **[verify from the mesh]**, hence `max_bridge = 6`. Hollow is the weakest case of this spec; test-print one interface before a full stack.

XY alignment inside a stack:
- Anchor on the **cell lattice**, not the bounding box (as upstream does via the padding offset). All cell centres coincide on every level. Required for land-over-rib and for the tower column.
- Only rigid moves. Per plate choose a z-rotation from {0°, 180°} (plus 90°/270° if the cell block is square) that maximises `area(Proj(plate) ∩ Proj(below))`. A W-padded segment rotated 180° has the footprint of its E-padded sibling. **Never mirror**: a mirrored segment is a different part.
- Order: largest projected area lowest; ties keep identical footprints adjacent.
- Residual mismatch after rotation is the r = 4 corner rounding (3.4 mm², reach 1.66 mm). Tolerated, see §3.

## 2. Separator

**Needs support** `D`: faces of the placed upper plate with `n.z < -sin(overhang_angle)`, angle measured from vertical, `overhang_angle = 47°` (threshold −0.731; the chamfers sit at −0.707; 2° tolerance; without it `$fn` facets and float noise mark every chamfer and the cells fill with PETG). Faces touching the bed are excluded.
`D` splits into `D_if` (within 0.01 mm of the plate's min-z plane) and `D_int` (higher: magnet pockets, connectors, click latches). The separator serves `D_if` only. `D_int` would put PETG inside plate layers (a swap per layer), so it is a check failure, not something to support.

**Offers support** `T`: faces of the lower plate with `n.z > 0.99` within 0.01 mm of its max-z plane.

Footprint:
1. `F0 = offset(D_if, +margin)`, `margin = 0.4` (one line; stops the PLA edge drooping onto PLA).
2. Unsupported part `U = F0 − T`, ignoring slivers within 0.5 mm of `T`. If `U` is empty (solid plates), `F = F0`. Otherwise anchors `A = T ∩ offset(U, max_bridge)` and `F = F0 ∪ (closing(U ∪ A, max_bridge/2) ∩ offset(U, max_bridge))`: the strip widens onto both rims only where it has to bridge.
3. Clip: `F ∩= Proj(upper) ∪ Proj(lower)`; `F -= keepout` (§4). The separator never leaves the plate outline, so it never exceeds the bed or enters a cell.
4. Minimum feature: every component must survive `opening(0.4)`; thinner parts are widened to 0.84 mm (2 lines) inside the clip region. Components under 4 mm² are merged into a neighbour within 2 mm, otherwise grown to 4 mm².

Thickness: a **full slab of PETG, `separator_layers = 2` (0.4 mm)**, 3 when step 2 found a real bridged span (`U` non-empty); margin and corner cantilevers do not count. Not "thin interface over an air gap": an air gap is what fails today, and one layer leaves pinholes through which PLA welds to PLA. Z-distance is 0: separator bottom face = lower plate top plane, top face = upper plate bottom plane, exactly.

Layer grid: all interface z = `k·layer_height`. Plate height must be a layer multiple, so the slice **stays, repurposed**: `tip_slice = auto` = smallest `s ≥ min_edge_land (0.4)` with `(4.65 + extra − top_slice − s)` on the grid. At 0.2 mm: **s = 0.45, H = 4.20 mm = 21 layers**, interior land 0.9 mm (2 lines), edge half-rib land 0.45 mm (1 line). Upstream's 0.3 gives 4.35 (off grid) and a 0.3 mm edge land. If the user forces `s`, the separator absorbs the remainder downward and a warning is issued. Hollow adds the constraint `hollow_wall − s ≥ 2·lh` (the roof at the ridge is only `hollow_wall` thick), which selects **s = 0.25, H = 4.40**, land 0.5 mm interior / 0.25 mm at open edges, pitch 5.0 mm with 3 layers. The bed plate sits at z = 0; the grid assumes `first_layer_height` is a multiple of `layer_height`, otherwise the first separator absorbs the difference.

Pitch `P = H + n·lh` = 4.60 mm.

```
 z                 one rib, all flipped, solid            (PETG = ####)
8.80 ─┐      ┌───────────────┐
      │       \   plate 2   /        PLA, 21 layers
      │        │           │
      │         \_________/   land 0.9
4.60 ─┤       ####PETG#####   strip 1.7 wide, 2 layers, PETG-only layers
4.20 ─┤  ┌───────────────────┐  ← 5.7 flat (original bottom of plate 1)
      │   \     plate 1     /
      │    │               │         chamfers exactly 45°: unsupported by design
      │     \_____________/
0.00 ─┴──────── bed ──────────  land 0.9 on bed
        cell (36.3 free)  │rib│  cell
```

## 2a. Breakaway PLA anchors (2026-12-05)

PLA and PETG do not bond, so a plate above the bed plate only rests on its separator. On the third adhoc 480 × 504 print (P2S), plate 2 curled while floating, and plate 3 detached and turned to spaghetti once the nozzle hit its curled corner. Fix: PLA columns through every separator (`anchors`, default on), part of the `plates` part, fused to plate N's top and to plate N+1's underside, and cut out of the PETG (`anchor_clearance`, 0).

**Sites** (`stacking.anchor_solid` / `anchor_sites`, all from the placed meshes):
- `solid = T(lo) ∩ D_if(up) ∩ slice(lo, top − 2 lh) ∩ slice(up, bottom + 2 lh)`: both faces are there and both plates are solid at least 2 layers deep. For hollow plates that rules out a thin skin over the core.
- Feasible centres `C = erode(solid, r) ∩ erode(F, r) ∩ erode(outline, r + anchor_edge_clearance)`, with r = `anchor_diameter` / 2.
- Targets: for each outline corner, the nearest point of `C` within a band along each of its two edges; then points every `anchor_spacing` along longer edges; picks closer than 10 mm merge. An interface with no site is a check failure.
- What standard plates offer, measured on DoD and adhoc:
  - interior crest-land crossings: a 4.6 mm flat, 7.9 mm² of centres for r = 0.8;
  - edge T-junctions: centres 0.8–2.3 mm in from the outline;
  - padding strips: the whole strip.
- A bare 0.9 mm land never fits a 1.6 mm disc, and neither does an unpadded outline corner 1 mm inside the outline (0.45 mm edge lands). So an unpadded corner is held by the two T-junctions 42 mm along its edges, and a padded corner by a site about 2.4 mm in from both edges.
- **Deviation from the brief:** the anchor clears the outline by `anchor_edge_clearance` = 1 mm, not 2 mm, because a T-junction offers at most 1.5 mm. DoD: 10 per interface (234.5 stack), 6 (45.5 strip); lattice the same; hollow 6 / 3; adhoc 10.

**Corner anchors (2026-12-06).** Printed plates still lifted at the corners, and the sites above left the unpadded corners 42 mm from their nearest anchor (adhoc interface 1: none within 41.8 mm of (198.5, 44) and (198.5, 212)). Every outer corner of every interface now gets its own anchor (`corner_anchors`, `stacking.corner_anchor_sites`), at most `corner_anchor_max` (6 mm) from the corner point:
- **Corners.** The corners of the bounding rectangle of the outline both plates share (`outline_corners`). On 126 on 177 those are the 126's corners; the 177's west corners have nothing above them. A rounded corner's point is the virtual sharp corner.
- **Why the old rule missed them.** It was not the two-sided solid rule. An unpadded corner has a solid wedge between the two outer walls and the rounded cell pocket, on the crest as well as the underside. A full 1.6 mm disc touching both walls (centre 0.8 mm in from each, 1.13 mm from the corner) lies on solid PLA 2 layers deep on both sides at interface 1 (crest on crest), at interface ≥ 2 and at 177 → 126. The 1 mm `anchor_edge_clearance` pushed the centre to 1.8 mm in from each wall, where the disc reaches the pocket. Corner anchors use edge clearance 0 (`ANCHOR_TOL` 0.02 mm still applies).
- **Strict rule first:** the feasible centre nearest the corner, with the disc inside `solid` and F. Adhoc and DoD (standard and lattice): every corner. Unpadded corners are 1.17 mm away; padded corners, rounded on the drawer side, are 2.48 mm away.
- **Fallback rules** (`CORNER_RULES`), in order, where strict finds nothing within 6 mm. A grid search (0.1 mm) around the corner picks the nearest site with `good_overlap` within 3 mm, else the nearest site that qualifies.
  - **relaxed:** full 1.6 mm. At least 90 % of the foot is on the lower plate's solid (2 layers deep) and at most 0.3 mm past it. The top overlaps the upper plate's solid by ≥ 0.5 mm² (≥ 1.0 mm² preferred). It is used:
    - on hollow plates, where the upper crest's corner wedge is about 0.05 mm too tight;
    - where a flipped plate with a rounded drawer corner lies on a flipped plate with wide underside lands.
  - **reduced:** 0.9 mm, one wall loop. At least 45 % of the foot is on the lower solid and at most 0.5 mm past it (over the cell pocket's 45° wall). The top overlaps the upper solid by ≥ 0.3 mm².
    - It is used at interface 1, crest on crest, where both plates have a rounded drawer corner (X1 504 × 252, 210 × 420 drawers, A2L half cells). The only solid there is the 0.45 mm crest land on both sides.
    - It is weak: about 0.3–0.4 mm² of bond, roughly 6–12 N to snap.
    - An external corner tab would be the alternative there; it is not built. **[verify by printing]**
  - Both fallback rules keep the disc inside the outline of the two plates (their union), so the stack footprint never grows. An earlier version let anchors stick 0.2 mm past a rounded corner, and kallax lattice/hollow then failed B1 at 4.8 < 5.0 mm.
  - Both rules measure the solids as the slicer prints them: `printable_region`, an opening by 0.2 mm, so parts narrower than 0.4 mm do not count. An earlier 'thin' rule counted a hollow plate's 0.25 mm crest land. The G-code bond gate then found 0.0 mm of PLA over those anchors, so the rule was removed.
  - **Hollow plates' rounded drawer corners have no corner anchor.** Their crest land is 0.25 mm wide (hollow `tip_slice`), and Bambu does not print it. The upper plate's nearest printable first-layer solid is about 38 mm from the corner (alex 5-drawer hollow, stack 84 × 210, corner (95, 20.5)). No anchor can bond there.
    - Check 14 and the G-code corner gate WARN instead of FAIL only for such corners. The test is `corner_upper_printable`: nothing printable in the upper plate's first layer within 6 mm. Each is listed by stack, interface and corner (`corners_upper_unprintable`, `warn_upper_unprintable`), and a plan warning names them.
    - Every other missing corner is a FAIL. Standard, lattice, adhoc and test plates never take this path (`test_corner_gate_never_warns_on_printable_plates`).
    - **Follow-up if those corners lift:** an external corner tab or post, a PLA lug outside the outline fused to both outer walls. It needs the footprint / packing / brim plumbing of the dropped corner posts.
  - The rest of a fallback anchor's top ends as a nub under the upper plate's cell opening or beside its rounded corner. The separator is cut around the whole disc. PETG slivers under 0.5 mm² left between a disc and the separator's edge become part of the anchor (`ANCHOR_SLIVER`), so the separator has no unsupported crumbs.
  - Check 14 accepts the matching partial overlap above and overhang below only for anchors within 6 mm of a corner, using the limits of the rule their diameter belongs to (`corner_rule_limits`).
- **Corner pads (2026-12-07).** The adhoc print with 1.6 mm corner anchors succeeded, but one corner separated slightly. A strict corner anchor now grows into a pad (`stacking.corner_pad`): the solid under and over the separator, inside F and the outline, within a radius of the anchor centre (at most `corner_pad_max_radius`, 3 mm) bisected so the pad is about `corner_pad_area` (4.5 mm², vs 2.0 for the disc), opened by 0.4 mm and joined to the disc. On an unpadded corner the whole solid wedge within ~2.5 mm of the corner point is only 4.4 mm², so a larger round disc never fits there; the pad uses it all. Hairline remnants (< 0.05 mm² of anchor, < 0.01 mm² of separator) against a rounded outline are dropped. The G-code probes still use the 1.6 mm disc at the anchor site, which the pad contains.
- **Order.** Corner anchors go first, so the 10 mm merge drops the edge and land sites near them, never the corner anchor. The smaller-diameter fallbacks still apply to the whole interface on tiny pieces.
- **External corner tabs** (a PLA lug outside the outline) were not needed and are not built. Every corner of every job has an internal site.
- **Counts per interface:**
  - adhoc: 12 (177 → 177) and 14 (177 → 126, 126 → 126)
  - test-2layer-anchors: 12
  - DoD: 12 and 8; lattice the same
  - hollow: 8 and 5
  - Corner rules: adhoc, test-2layer-anchors, DoD and lattice are all strict; DoD hollow mixes strict and relaxed.
- **Gates:**
  - Check 14 "every outer corner of every interface has an anchor within corner_anchor_max" works from the meshes. On bba01d7's anchors it FAILs: 128 of 184 adhoc corners have none, nearest 41.81 mm.
  - G-code (`job.anchor_gcode_check["corners"]`) does not use the anchor list. At every corner, in every separator layer, it needs ≥ 2 mm of T0 extrusion within 6 mm of the corner point, inside the outline rectangle. Its centroid gives the printed distance. On the bba01d7 G-code: 256 of 368 probes missing. After the fix: 352 / 352, max 2.49 mm.
  - Bond (`["bond"]`): under each anchor's first layer, ≥ 1.0 mm of T0 within its radius in the plate's top layer. Over its last layer, ≥ 0.5 mm in the upper plate's first layer. Both thresholds scale with the diameter below 1.6 mm. Adhoc: min 5.39 / 4.64 mm.
  - The corner probe needs 1.27 mm of T0 (`CORNER_MIN_T0_MM`): one loop of a 0.9 mm anchor measured 1.57–1.66 mm.

**Sliced** (DoD, Bambu Studio 02.09 CLI):
- The anchor prints as an outer and an inner wall loop in each separator layer.
- The plate below keeps its top surface under the anchor and the plate above its bottom surface over it, so the anchor bonds to skin on both sides.
- The interface and bridge gates are unchanged (worst interface stretch 0.15 mm).

**Break-off estimate.**
- Per anchor: A = π·0.8² = 2.0 mm². At a PLA layer bond of 20–30 MPa that is 40–60 N to snap in tension and about 25–45 N in shear.
- Curl demand: σ ≈ E·α·ΔT ≈ 3.5 GPa × 70e-6 × 25 K ≈ 6 MPa in a fresh 0.2 mm skin, 2.1 mm off the plate's mid-plane. That is about 2.5 N·mm per mm of width, ~100 N·mm over a 42 mm corner zone, so ~5 N on an anchor 20 mm away: a margin of about 10. A nozzle strike is a few N in shear.
- By hand: a straight pull needs all anchors at once (10 × 50 N), but prying a corner loads them one at a time. A blade twisted between two plates at a corner gives about 10:1 leverage, so roughly 5 N at the fingers per anchor.
- Other diameters: 1.2 mm gives 23–34 N and 2.0 mm gives 63–94 N, and 2.0 mm no longer fits the edge T-junctions.
- **[verify by printing]** which face keeps the stub (≤ 0.6 mm). On the crest it would touch a bin's wall, and under a plate it would make the plate rock. Either way pick it off.

## 3. Regions not above the lower plate

Nothing may stand past the outline of what is directly below (2026-12-04; it used to tolerate up to `max_cantilever` = 2 mm at "outline corner mismatches", which printed as a PETG ledge in air, up to 1.66 mm, at every rounded-under-square corner).
- **Order:** within a stack the larger outline goes lower (fewer rounded drawer corners), then the previous order (more material lower).
- **Corner harmonization:** when a plate's outline still sticks out past the plate below only at a corner the lower plate has rounded (mirror-image pieces: SW- vs NW-rounded), the upper plate's corner is rounded too (`desc.round_corners`, r = `plate_corner_radius`). Only drawer-perimeter corners (at least one side without a connector): the notch is at the drawer wall, and no bin's locating band is touched (`tests/test_lightweight.py::test_bin_fit_harmonized_corner`, including a zero-padding seam corner). Upper plates above inherit it. DoD: 6 of 18 plates of the big stack (seg 0-2, its seam SW corner); the level order is unchanged. Section image: `docs/stack-corner-harmonization.svg` (`analysis/stack_corner_svg.py`).
- **Padding side:** with the leftover padding split over both sides of an axis (alignment 0.5), same-size pieces from opposite ends carry it on mirrored sides, and rotations 0 / 180 cannot line up both their outlines and their cells (Alex 296 wide: 1 mm each side, so the upper piece's 1 mm strip stood past the plate below). When the plan has such an outline violation, `plan_stacks` also plans alignment 0 and 1 on each padded axis (all padding on one side; where the grid sits within a few mm of the drawer wall does not matter) and keeps the best by (build plates, stack-aspect violations, outline violations); ties keep the given alignment. DoD and adhoc already nest and are unchanged. Alex 296 × 522 / 296 × 430 (all styles) now plan with no outline violation and no more build plates than before (some with fewer).
- `_place` scores the land outside the lower outline right after the area needing a prop.
- `R = (D_if − offset(T, max_cantilever)) ∪ (D_if − offset(fill_holes(T), 0.05))`: anything still past the lower outline gets a **prop**: column under `R`, footprint `offset(R, +margin)` minus `offset(Proj(every plate it passes), prop_clearance = 0.6)`, minimum width 3 mm, standing on the bed or on the first plate top below it.
- Material follows z, not part: **PLA in plate layers, PETG in separator bands**. Props therefore add zero swaps, never weld to a plate vertically (PETG band) or laterally (0.6 mm clearance), and no PETG touches the bed.
- Solid geometry in a third part `props` (filament 1); the user may give it sparse infill. No modelled lattice.

The DoD stacks (same size, rotation-aligned) must produce `props = ∅`; assert it.

## 4. Swaps, purge, prime tower

Plates never share a layer with a separator, so separator layers are PETG, plus the PLA anchors (§2a):

- Measured on DoD: Bambu starts every layer with the filament already loaded. A plate / 3 anchored layers / plate sequence is {0} {0,1} {1,0} {0,1} {0}, so 4 changes per interface (`stacking.count_swaps`). With n anchored layers an interface costs n + (n mod 2) changes: 2 layers cost 2, the same as no anchors. Without anchors it is 2.
- Measured cost of anchors, 3 layers:
  - DoD: 34 → 68 changes, +12.2 g PLA, +1.7 g PETG, +48 min. Per interface that is 0.82 g and 2.8 min.
  - adhoc, 47 plates: 92 → 184 changes, +26.6 g PLA, +0.6 g PETG, +1 h 06 min. Per interface that is 0.59 g and 1.4 min.
  - Both are within the ~930 mm³ flush per extra pair.
- Default since the 4th print attempt: `separator_layers` 2 with anchors (reviewed: the film lies on a solid skin with interface_shells, the anchors do the holding, and the PETG→PLA change falls before the top anchor layer). Unprinted; print `jobs/test-2layer-anchors.json` first. Earlier note: DoD then has 34 changes, 613.4 g PLA, 47.7 g PETG and 24 h 08 min, cheaper than today's 3 layers without anchors. It goes back to the 2-layer PETG film that the Bambu PLA/PETG wiki's 3 layers replaced, and has not been printed.
- swaps without anchors = `2·(N−1)`, independent of separator thickness
- height = `N·H + (N−1)·n·lh`; N_max at 256 mm = 55

| N plates | height | swaps | PETG (solid 6x6) |
|---|---|---|---|
| 6 | 27.2 mm | 10 | ~13 g |
| 12 | 54.8 mm | 22 | ~29 g |

**Assumption to confirm:** a 6x6 stack holds 2 segments per set x 6 = 12 plates (504 = 2 x 6 cells). The 28 mm x-padding cannot ride on a 6-cell segment (252 + 28 > 256), so it is a separate strip stack. Purge per swap is the slicer's PLA↔PETG flush volume; do not reduce it and do not flush into infill, PETG contamination kills PLA layer bonding. Roughly 0.3–0.5 g and 1–1.5 min per swap **[verify]**.

**Tower inside a cell.** Plates fill the bed, so the tower stands in a through-hole:
- Guaranteed free column = intersection over all levels of the cell hole = **36.3 x 36.3 mm** (r 1.15) with lip, **37.7 x 37.7** without lip / hollow. Step 3 guarantees the separator adds nothing.
- Keep-out = that square, bed to top. Tower incl. its brim must fit with `tower_clearance = 1.5` per side: **≤ 33.3 x 33.3 mm** (34.7 without lip). The user must set tower width/brim accordingly; values are printed by the exporter along with the tower centre in bed coordinates.
- Cell choice: must be a full 1x1 normal cell present at the same lattice position on **every** level; among those, the one nearest `tower_near` (default: bed corner nearest the purge chute **[verify for P2S]**). Override with `tower_cell = [ix, iy]`.
- Height: plan for a tower as tall as the stack (54.8 mm for N = 12; the slicer may stop it at the last swap, 50.6 mm). The keep-out runs bed to top either way. It is a PLA/PETG laminate, weak, but the cell walls contain it.
- **[verify]** Bambu Studio accepts a tower inside an object's bounding box. Stacks without a full cell (padding strips) need the tower outside; check bed space.

## 5. Removal

Twist or pry at a corner; PETG does not weld to PLA, the separator comes out as a grid of strips. Dry the PETG (wet PETG strings into the cells). PETG and Support-for-PLA use the same geometry; PETG gets `n ≥ 2` always (1 layer of 1.7 mm strip is not a closed film), Support-for-PLA may use 1 on solid plates. Hollow bridging strips: 3 for both.

## 6. Algorithm

```
plates = [place(seg) for seg in stack]         # flip about Y, lattice-anchored
order  = sort(plates, by=-area(proj))
for i, p in enumerate(order):
    p.rot = argmax(rot in allowed(p), area(proj(p@rot) ∩ proj(order[i-1])))
    p.z0  = i * P                              # H on grid via tip_slice
keepout = cell_hole_square(choose_tower_cell(order)) 
sep, props = [], []
for lo, up in pairs(order):
    D_if, D_int = down_faces(up, 47°)          # n.z < -sin(47°); 2D, split by z
    T   = top_faces(lo)
    F0  = offset(D_if, margin)
    U   = drop_slivers(F0 − T, 0.5)
    F   = F0 if not U else F0 ∪ (closing(U ∪ (T ∩ offset(U, b)), b/2) ∩ offset(U, b))
    F   = (F ∩ (proj(up) ∪ proj(lo))) − keepout
    F   = enforce_min_width(F, 0.84); F = merge_islands(F, 4 mm², 2 mm)
    n   = separator_layers_bridge if U else separator_layers
    sep += extrude(F, lo.zmax, up.z0)          # exact planes, z-distance 0
    R   = (D_if − offset(T, max_cantilever)) ∪ (D_if − offset(fill_holes(T), 0.05))
    if R: props += build_props(R, order[:i], bands)
separator = union(sep) − union(plates)
export 3MF object: parts {plates: fil 1, separator: fil 2, props: fil 1 if any}
```
(`n` feeds `P`; compute it in a first pass.)

## 7. Checks (all must pass; W = warning)

1. `vol(plates ∩ separator) = 0`, `vol(plates ∩ props) = 0`.
2. Plates pairwise: no contact, min z-gap = `n·lh`, xy gap to props ≥ 0.6.
3. Coverage: `D_if − F` empty for every non-bed plate, except inside `max_cantilever` reach (W).
4. `D_int` area = 0 (else fail: extra swaps).
5. Separator support: `erode(F − T, max_bridge/2)` empty; every component of `F` overlaps `T` by ≥ 2 mm²; cantilever ≤ `max_cantilever`; **outline**: `F − offset(fill_holes(closing(T', 0.5)), 0.05)` and `D_if − …` empty (FAIL), where `T'` is the lower plate top plus the PLA prop tops, holes are the lower plate's cell openings (bridged, covered by the erosion), the 0.5 mm closing bridges the 0.6 mm prop clearance channel, and 0.05 mm (1/8 of a line width) absorbs facet differences of the r 4 corner arcs and float noise.
6. Every plate, separator and prop z-face lies on `k·lh` (±1e-6); `flh` multiple of `lh` (W). Hollow: roof left after slice ≥ 2·lh.
7. Separator z-ranges are disjoint from all plate z-ranges (PETG-only layers); no PETG at z = 0.
7a. Anchors (check 14): every interface has some. Each one spans exactly the separator band, and its footprint lies on plate solid both below and above. vol(anchor ∩ separator, plates) = 0. Mixed layers (B5) are exactly the anchored separator layers, and the swaps (B6) follow `count_swaps`. Every outer corner of every interface outline has an anchor within `corner_anchor_max` (6 mm). G-code: every planned anchor has ≥ 2 mm of T0 extrusion within its radius in each separator layer (`job.anchor_gcode_check`, extruder offset added back); at every corner and separator layer ≥ 2 mm of T0 within 6 mm of the corner, inside the outline; and each anchor bonds: T0 under its first layer (≥ 1 mm) and over its last (≥ 0.5 mm).
8. Bed plate: contact area ≥ `min_bed_contact` (W).
9. Height ≤ 256; footprint incl. props within bed minus `bed_margin`.
10. Free column: `proj(everything) ∩ keepout = ∅`; inscribed square ≥ tower + 2·clearance; chosen cell exists on every level.
11. Each part is a valid manifold; plate volumes equal their unstacked volumes (nothing was cut).
12. Report: N, height, swaps, separator volume/mass, tower centre and max size.

## 8. Parameters

| name | default | range |
|---|---|---|
| `stack_mode` | `two_material` | `air_gap`, `two_material` |
| `stack_layer_height` | 0.2 | 0.08–0.32 |
| `stack_first_layer_height` | 0.2 | 0.1–0.4 |
| `stack_group` | `by_size` | `by_size`, `all` |
| `stack_copies` | 1 (DoD: 6) | 1–50 |
| `first_plate_upright` | false | bool |
| `tip_slice` | `auto` (0.45; hollow 0.25) | auto, 0–1.0 |
| `min_edge_land` | 0.4 | 0.2–1.0 |
| `separator_material` | `petg` | `petg`, `support_pla` |
| `separator_layers` | 2 | 1–5 |
| `separator_layers_bridge` | 3 | 2–6 |
| `separator_margin` | 0.4 | 0–1.5 |
| `anchors` | true | bool |
| `anchor_diameter` | 1.6 | 1.2–2.0 |
| `anchor_spacing` | 120 | mm along an edge |
| `anchor_edge_clearance` | 1.0 | 0–1.5 |
| `anchor_clearance` | 0 | 0–0.3 |
| `corner_anchors` | true | bool |
| `corner_anchor_max` | 6.0 | mm, anchor centre to corner |
| `overhang_angle` | 47 | 45–60 |
| `max_bridge` | 6.0 | 0–8 |
| `max_cantilever` | 2.0 | 0–4 |
| `prop_clearance` | 0.6 | 0.3–1.5 |
| `prop_min_width` | 3.0 | 1.5–10 |
| `reserve_tower_cell` | true | bool |
| `tower_cell` | `auto` | auto, [ix, iy] |
| `tower_near` | `rear_left` | 4 corners, `center` |
| `tower_clearance` | 1.5 | 0.5–4 |
| `bed_size` / `bed_margin` / `max_height` | 256x256 / `brim_width` + 1 (6) / 256 | - |
