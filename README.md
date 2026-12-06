# GridFlock (Python)

A Python port of [GridFlock](https://github.com/yawkat/GridFlock), the Gridfinity baseplate generator, with three additions:

- **Two-material stacked printing.** Each stack is exported as one Bambu Studio object with two parts: the PLA plates and the PETG separator layers between them. You assign the filaments per part and turn slicer supports off.
- **Lightweight plate styles**, like lattice or hollow with a bottom skin. There are also lean print settings that roughly cut the filament used for a full drawer by a quarter.
- **A local web configurator** with a live 3D preview. It has views per build plate, an explode slider and section cuts.

The geometry is built with [manifold3d](https://github.com/elalish/manifold). For upstream's own options, the port matches the OpenSCAD original 1:1; see [Parity](#parity).

## Quick start

```bash
git clone --recursive https://github.com/albertorestifo/gridflock-py.git
cd gridflock-py
uv sync
uv run gridflock-web            # configurator at http://127.0.0.1:8765
uv run gridflock-stack jobs/dod.json --slice   # build + check + slice a job
```

`--slice` needs Bambu Studio installed at `/Applications/BambuStudio.app`. It slices the generated 3MF with the Bambu Studio CLI and checks the G-code. It checks that separator layers print with filament 2 plus the PLA anchors and nothing else (both filaments exactly in the anchored separator layers), that every planned anchor is printed with filament 1 at its planned XY in every separator layer, that every outer corner of every interface has filament-1 extrusion within 6 mm of the corner in every separator layer (read from the G-code, not from the anchor plan), that each anchor's first layer sits on PLA of the plate below and its last layer under PLA of the plate above, that the number of tool changes is as expected, that the prime tower lands where it was placed, that every extrusion is on the bed and outside the printer's keep-out zones, that every printed extrusion keeps `bed_margin − brim_width − 0.5` mm (0.5 mm by default) from the bed edge, that the brim prints on the first layer only, with filament 1, and never in the prime tower's spot, that Bambu Studio reports no G-code path conflict, that no bridge spans more than 6 mm unsupported, and that every separator layer printed on a plate (and every plate layer printed on a separator) lies on a closed surface: no stretch of extrusion longer than 1 mm without the layer below under it.

## Stacked printing

Upstream prints a stack as a single body with air gaps between the plates, so it relies on slicer-generated supports. Here every stack is made of:

| part | filament | content |
|---|---|---|
| `plates` | 1 (PLA) | every plate, flipped upside down, on the layer grid, plus the breakaway anchors |
| `separators` | 2 (PETG) | 2-layer (0.4 mm) film under each plate, printed solid; 3 layers where it bridges an open span |

How the stack is built:

- **Separators** are computed from the meshes themselves: every down-facing plate surface above the bed gets PETG directly beneath it, at zero Z gap. PLA and PETG do not bond, so the plates come apart cleanly.
- **Breakaway anchors** (`anchors`, on by default). PLA and PETG do not bond, so without anchors every plate above the bed plate floats on its separator. On the third adhoc 480 × 504 print on a P2S, plate 2 curled and plate 3 detached and turned to spaghetti. Every separator now has PLA columns through it, 1.6 mm across (`anchor_diameter`) and as tall as the separator. Each is fused to the plate below and the plate above and is cut out of the PETG. They snap off by hand.
  - **Where they go.** Sites come from the meshes: both plates must be solid there, at least 2 layers deep, and the separator must be there too.
  - **What that leaves.** On standard plates that is the flat at each crest-land crossing (a 4.6 mm square), the T-junctions where a land meets the plate edge, and the padding strips. A 1.6 mm anchor never fits on a bare 0.9 mm land, nor 1 mm inside an unpadded outline corner (0.45 mm edge lands).
  - **Corner anchors** (`corner_anchors`). Printed plates still lifted at the corners, so every outer corner of every interface outline (the area both plates cover) gets its own anchor, placed first so the spacing rule never drops it, at most `corner_anchor_max` (6 mm) from the corner. An unpadded corner has a solid wedge between its outer walls and the rounded cell pocket that takes a full 1.6 mm anchor 1.17 mm from the corner, on the crest as well as the underside. A padded corner, rounded, takes one 2.48 mm from the corner. On hollow plates, and where a rounded drawer corner lies on a flipped plate, the anchor stands on the lower plate (at most 0.3 mm overhang, never past the plates' outline) and overlaps the printable part of the upper plate by at least 0.5 mm². Where both plates have a rounded drawer corner crest on crest (interface 1), only the 0.45 mm crest land is there, and the anchor is a reduced 0.9 mm column straddling it, which is weak. Hollow plates' rounded drawer corners (0.25 mm crest land, which the slicer does not print) get no corner anchor. The checks WARN for exactly those corners and list them; every other missing corner anchor fails. **Corner pads** (`corner_pad_area`, 4.5 mm²): a strict corner anchor grows into a pad of about 4.5 mm² of PLA (the 1.6 mm disc is 2.0 mm²), the solid under and over the separator around it, within 3 mm. On an unpadded corner it fills the corner wedge. A real print with plain 1.6 mm corner anchors printed well but one corner separated slightly.
  - **Edges and count.** Each outline corner also gets the site nearest to it along each of its two edges, and edges get further anchors every `anchor_spacing` (120 mm). Those keep `anchor_edge_clearance` (1 mm) from the outline; corner anchors may touch it. DoD has 12 anchors per interface on the 234.5 mm stack and 8 on the 45.5 mm strip. The adhoc stack has 12 (177 on 177) or 14 (126 pieces).
  - **Cost.** Bambu Studio starts every layer with the filament it already has loaded, so 3 anchored separator layers cost 4 tool changes per interface instead of 2.
  - **Removal.** Twist or pry the plates apart; a stub of at most 0.6 mm stays on one face, and you pick it off.
- **Away from the bed edge, with a brim.** Two prints on a P2S lifted at the bed plate's corners when the pieces ran to within 2 mm of the bed edge. Every stack keeps `bed_margin` from each bed edge: the brim plus 1 mm (6 mm with the default 5 mm brim), so the brim stays 1 mm inside the edge. On a 256 mm bed a 6-cell piece still does not fit (252 + 2 × 6 > 256), so whole-cell pieces stay at 5 cells; padded and fractional pieces may use up to 244 mm. Each stack's first layer gets an outer-only brim of `brim_width` (5 mm, `brim_object_gap` 0).
- **Build plate use** is driven by the `max` segment strategy:
  - the fewest build plates come first;
  - after that, the biggest pieces that fit the bed;
  - several stacks are packed onto one build plate, rotated if that helps. They keep 11 mm (2 × `brim_width` + 1) between each other, so their brims stay apart. Where that would cost a build plate, they keep `stack_spacing` (5 mm) instead and the brims merge into one band; check B1 warns about it (the Kallax drawer, for example);
  - tall, thin stacks are split, controlled by `max_stack_aspect`.
- **One prime tower per build plate.** It stands beside the stacks when the bed has room (`prefer_tower_outside`): at least 8 mm from every stack, past its brim, and at least `bed_margin` from the bed edge. Otherwise it sits inside an empty Gridfinity cell column. An explicit `tower_cell` always uses the cell.
- **Bambu wiki PLA/PETG settings** are written into the 3MF: PLA at 230 °C, PETG at 250 °C, bed at 60 °C, flush volumes of 230/700 mm³, and no flushing into objects.
- **Automated checks** run in `stack_checks.py`:
  - plates and separators do not overlap;
  - every plate is covered and every separator is supported;
  - all heights sit on the layer grid;
  - no layer needs both filaments, except the separator layers of an anchored interface;
  - every interface has anchors, and each anchor spans exactly the separator layers and stands on, and under, PLA plate solid;
  - the tower column is free, and an outside tower keeps clear of the stack brims and `bed_margin` from the bed edge;
  - everything fits within the bed (minus `bed_margin`) and height limits, brims included.

Design notes: [docs/stacking-design.md](docs/stacking-design.md). Material study: [docs/material-analysis.md](docs/material-analysis.md).

### Jobs

A job is a JSON file; see `jobs/`. A top-level `"printer"` picks the printer (see [Printers](#printers); default `p2s`). `jobs/dod.json` is a 280×504 mm drawer on a Bambu P2S, 6 sets. It produces one build plate with two stacks of 18 plates (234.5 × 168 and 45.5 × 168 mm, the prime tower beside them): 613.4 g PLA, 47.6 g PETG, 34 tool changes and 24 h 14 m according to the slicer (2-layer separators, corner anchors, 6 mm bed margin). A `custom_stack` block stacks an explicit list of pieces, which is useful for finishing a partially printed set. `jobs/adhoc-480x504-rest.json` is an example: 27 padded 177 × 168 pieces under 18 of 126 × 168, 45 plates, 206.6 mm. It needs 900.7 g PLA, 83.1 g PETG, 88 tool changes and 36 h 59 m according to the slicer.

## Printers

The printer list is built from the installed Bambu Studio profile library (`src/gridflock/printers.py`): every `Bambu Lab … 0.4 nozzle` machine preset with `instantiation: true`, flattened along its `inherits` chain. For each printer it records the machine preset, the `0.20mm Standard @BBL …` process, the `Bambu PLA Basic` and `Bambu PETG Basic` presets that list that machine in `compatible_printers` (P1S, X1 and X1E use the `@BBL X1C` process and PETG presets), the printable area and height, the exclude zones, the extruder count and the default bed type. The library is found at `GRIDFLOCK_BAMBU_PROFILES`, then the Bambu Studio user profile folder, then the app bundle. The container fetches it from Bambu Studio `v02.09.02.62` at build time.

`StackParams.for_printer(id)` (or `"printer"` in a job) sets the bed size, the height limit (the lowest nozzle's), the keep-out zones and the prime-tower rule. The 3MF gets that printer's presets. The PLA/PETG material defaults and the plate profile (12 % crosshatch etc.) are the same on every printer.

**Bed zones**

| zone | printers | handling |
|---|---|---|
| `bed_exclude_area` | X1, X1 Carbon, X1E, P1S, P1P (18 × 28 mm, front left) | hard keep-out: no stack and no prime tower within 1 mm of it (check B7, G-code check) |
| `wrapping_exclude_area` | P2S, H2S, H2D, H2C | recorded, not reserved. Bambu Studio only reserves it with `enable_wrapping_detection` on, which is off in every system process and in the exported projects. The P2S DoD job overlaps it and slices without conflict. |
| `head_wrap_detect_zone` | A1, A1 mini, A2L | recorded, not reserved. When an object covers it, the time-lapse G-code skips its nozzle-clump probe (`{if !in_head_wrap_detect_zone}`). |

X1 and P1 G-code is shifted by their `extruder_offset` (0, 2 mm). The G-code checks add it back.

**Prime tower depth.** The tower deepens with print height. Re-measured by slicing 126 × 126 mm stacks of 21, 36 and 45 plates (100, 172 and 215 mm). On A1, A1 mini, A2L, X1 Carbon and H2S the tower body is 25.8, 29.4 and 35.2 mm deep, the same as on P2S, so every printer uses the P2S rule. The H2S tower is shallower below 100 mm (21.3 mm); the rule over-reserves there, which is safe. A1 mini was measured to 172 mm (its height limit is 180 mm).

**Verification** (`uv run python tests/printer_matrix.py`, results in `out/printers/printers.json`). Every printer in the dropdown, standard style, sliced with the Bambu Studio 02.09.02.62 CLI. *small*: a 150 × 150 mm drawer, 1 set; one plate per stack, so no filament swap and no tower. *full*: a (2 × bed width − 8) × (bed depth − 4) mm drawer, 3 sets; the largest pieces the bed takes, stacks, and a prime tower. Every row: engine checks PASS and slice PASS. Tool changes include the breakaway anchors: 4 per interface. Slice PASS means T0/T1 on the expected layers (both, exactly in the anchored separator layers), every anchor printed in T0 at its planned XY, tool changes as planned, the tower inside its reserved spot, every extrusion on the bed and none in a keep-out zone, the brim on the first layer only (filament 1), no G-code path conflict, and the longest unsupported bridge at most 6 mm. *edge gap* is the smallest distance in mm from any printed extrusion (brim included, purge line excluded) to the bed edge, over both jobs. With the bed margin (now brim + 1 = 6 mm, earlier 10 mm) the full drawers are split into pieces of at most 5 cells plus padding, and every prime tower now stands beside the stacks. On A1 mini the split padding would need a prop under a mirrored corner piece, whose 0.6 mm channel Bambu bridged lengthwise in PETG, so the planner puts all padding on one side: one 27-plate stack (129 mm, aspect 3.07, a warning).

| printer | bed (mm) | small | full: drawer, plates | height | tool changes | T1 / T0 layers | tower | max bridge | edge gap |
|---|---|---|---|---|---|---|---|---|---|
| P2S | 256 × 256 × 256 | PASS | PASS 504 × 252, 1 | 42.6 | 32 | 24 / 189 | beside | 4.8 | 10.1 |
| P1S | 256 × 256 × 250 | PASS | PASS 504 × 252, 1 | 42.6 | 32 | 24 / 189 | beside | 4.8 | 6.7 |
| X1 Carbon | 256 × 256 × 250 | PASS | PASS 504 × 252, 1 | 42.6 | 32 | 24 / 189 | beside | 4.8 | 6.7 |
| X1 | 256 × 256 × 250 | PASS | PASS 504 × 252, 1 | 42.6 | 32 | 24 / 189 | beside | 4.8 | 6.7 |
| X1E | 256 × 256 × 250 | PASS | PASS 504 × 252, 1 | 42.6 | 32 | 24 / 189 | beside | 4.8 | 6.7 |
| A1 | 256 × 256 × 256 | PASS | PASS 504 × 252, 1 | 42.6 | 32 | 24 / 189 | beside | 4.8 | 10.1 |
| A1 mini | 180 × 180 × 180 | PASS | PASS 352 × 176, 1 | 129 | 104 | 78 / 567 | beside | 4.89 | 9.7 |
| A2L | 330 × 320 × 325 | PASS | PASS 652 × 316, 2 | 28.2 | 20 + 20 | 15 / 126, 15 / 126 | beside | 4.75 | 5.7 |
| H2S | 340 × 320 × 340 | PASS | PASS 672 × 316, 1 | 42.6 | 32 | 24 / 189 | beside | 4.75 | 7.7 |

**Anchors on small pieces.** The half-cell corner pieces of the A2L and H2S full drawers (21.5 × 21.5 and 42 × 21.5 mm) have only their 0.45 mm edge lands, so they have no anchor site 1 mm inside the outline. Their anchors then sit at the plate edge (`stacking.ANCHOR_FALLBACKS`: edge clearance 0, then 1.2 and 0.9 mm diameter), with a plan warning. A lone centred half cell (0.25 mm padding, 0.7 mm lands) fits none at all. A piece under one full cell both ways gets a check-14 warning for that; any larger piece without a site fails.

**Edge strips.** The A2L full drawer, 652 × 316, used to fail the bridge gate (10.2 mm). It has 0.5 mm edge padding, and a solid edge strip 2.6–2.9 mm wide leaves a ~1 mm slot that Bambu bridged lengthwise. Plates with such strips now get a solid-infill modifier over them (docs/material-analysis.md section 0, "Edge strips"). `uv run python tests/padding_matrix.py` slices the regression set; `--full` and `--sizes` run wider sweeps.

**Not offered**

- **P1P**: the profiles have no `Bambu PLA Basic` preset compatible with it.
- **H2D, H2C, X2D** (two nozzles) and **H3C, P3C** (hotend changers): their stock process turns on `enable_tower_interface_features`, which widens the prime tower in a way that can't be predicted. With `prime_tower_width` 26 / 35 / 50 the H2D printed 43 / 44.5 / 59.5 mm. The bed-filling job failed the tower check on all five. Turning the option off makes H2D slice PASS, including the bed-filling job, but that changes a Bambu default, so it is not shipped.
- **H2D Pro** (two nozzles, interface features off by default): the small and bed-filling (28 mm) jobs slice PASS. Its prime tower deepens faster with height than on the single-nozzle printers: the body is 42.8 mm deep at 215 mm (35.2 on the others), and a 172 mm stack gave a wipe-tower / object G-code conflict. It stays out until that rule is measured.
- The multi-nozzle support itself is implemented, and the PLA/PETG assignment slices as intended. `printer_export` writes `filament_map = [1, 2]`. `write_bambu_3mf` writes the per-plate `filament_map_mode = Manual` and `filament_maps`; Bambu Studio's "Auto For Flush" mapping overrides the project-level keys alone. The G-code header confirms `filament_map = 1,2`, `Manual`. The strips one nozzle cannot reach (`extruder_printable_area`) are keep-outs, and the height limit is the lower nozzle's.

`printers.VERIFIED` is the dropdown list. The web page offers it, intersected with what the installed profiles provide.

## Bins

The web page has a second section, **Bins** (`src/gridflock/bins.py`, API in `bin_api.py`). It makes lightweight Gridfinity bins:

- **Flat floor, hollow feet.** The 1 mm floor sits at z 5.75. Each foot under it is a 1 mm shell that follows the Gridfinity profile. The shell is open on the bed side and has a rib cross, so the slicer bridges each quadrant (longest bridge line 26 mm) instead of the whole foot. Sliced on a P2S with label and scoop, the result is 8.4 g against 9.7 g for solid feet (1×1×3) and 26.0 g against 31.7 g (2×2×4).
- **Options.**
  - Height is set in 7 mm units, or with **Fit my drawer**: U = floor((clear height − 1.5) / 7). Bins stand on the drawer floor, because the plates have no floor under the pockets.
  - Label shelf for 12 mm label-maker tape: horizontal, along the back, readable from above, with a 45° underside.
  - Scoop: a 12 mm front fillet, smaller on short bins.
  - Stacking lip: optional, off by default.
- **Split bins.** A bin too big for the bed is cut on grid lines into the fewest, most even pieces (7 cells on a 256 mm bed → 4 + 3). Every piece is a complete bin; the label shelf goes on the back row and the scoop on the front row. Printed snap clips go over the two touching walls at each seam, so the pieces lift out as one bin. There is no glue and no post-processing.
- **Export.** One-filament (PLA) Bambu 3MF for the selected printer, with every piece and clip packed onto as few build plates as possible, or STLs.

## Lightweight styles

| option | effect |
|---|---|
| `lightweight_style=1` (lattice) | corner posts and ribs, 3 mm tall, about 50% of standard volume |
| `hollow` + `hollow_bottom_skin` | upstream's skeletonized plate, made stackable |
| `plate_top` | low-profile plate (2.6–4.65 mm) |
| `remove_bottom_lip` | on by default for stacked jobs |
| `plate_print_profile="lean"` | per-part settings: 0% infill, 3 top layers |

See [docs/lightweight/](docs/lightweight/) for renders and the bin-fit analysis.

## Parity

`upstream/` is a git submodule pinned to the upstream commit used for verification.

```bash
(cd upstream && mkdir -p paths && uv run extract_paths.py puzzle.svg paths/puzzle.scad)
uv run python parity/compare.py   # needs openscad (manifold backend)
uv run pytest
uv run python tests/drawer_matrix.py   # IKEA drawer robustness matrix, needs Bambu Studio
uv run python tests/padding_matrix.py  # edge-padding bridge regression set (P2S), needs Bambu Studio
```

`compare.py` renders upstream with OpenSCAD and checks each segment's bounding box (0.01 mm) and XOR volume, plus the whole-plate XOR, against an exact OFF reference.

Covered by the port: plate and bed size, fillers, alignment, edge adjust, corner radius, cell overrides, chamfers, solid base, top slice, every segmentation option, upstream's stacked print, and the hollow and no-lip modes.

Not covered: magnets, click latch, puzzle connectors, numbering, screws, openGrid and plate walls. Enabling any of them raises `NotImplementedError`.

## Status

Every check is automated and slices cleanly in the Bambu Studio CLI. Two prints of the adhoc 480 × 504 job on a P2S lifted at the bed plate corners with pieces 2 mm from the bed edge; the bed margin and the brim were the response. Later prints still lifted at the plate corners, which had no anchor within 42 mm; the corner anchors (every outer corner of every interface, ≤ 6 mm) are the response to that. A print with them succeeded, with one corner slightly separated; the corner anchors are now 4.5 mm² pads (2.25× the 1.6 mm disc), not yet printed. On the third print the bed plate was fine, but plate 2 curled while floating on its PETG separator and plate 3 detached. The breakaway anchors are the response; they slice and pass every gate but have not been printed yet, so their hold and the force needed to snap them off are estimates (docs/stacking-design.md section 2a). The 2-layer separators and reduced flush volumes in the "aggressive" preset are untested.

## License

MIT; see [LICENSE](LICENSE). This is derived from GridFlock (MIT / CC-BY 4.0) and gridfinity-rebuilt-openscad (MIT).
