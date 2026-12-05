# Material analysis: DoD stacked job (280×504 drawer, 6 sets, P2S, PLA + PETG)

All numbers are Bambu Studio CLI 02.09.02.62 slices of the real job, each run through `plan_stacks` → `check_plan(full)` → 3MF → slice → `verify_slice` (all PASS unless stated), using a frozen package copy (`analysis/material/snap/`, taken before the ongoing `stacking.py` edits). The functional checks reuse `tests/test_lightweight.py` (bin fit, flipped print, stack support) on the **as-printed** bodies of the job's own segments (5.5×4 plates and 1×4 strips, 9 cells including corners, outline edges and the strip), with the tip slice applied. They also add a *capture range*: the largest lateral offset from which a bin foot lowered straight down still slides into its seat.

Scripts are in `analysis/material/`: `variants.py`, `checks.py`, `gcode_breakdown.py`, `diff.py`, `table.py`. Results are in `analysis/material/results/` (`table.txt`, `checks.json`, one JSON per variant).

## 0. Correction (2026-12-04): the 0 % infill "lean" profile printed unanchored bridges

**What was wrong.** Lean option #1 below (`sparse_infill_density 0%`) made every plate hollow inside its walls. The plate is mostly a frame of solid ribs (4.3 mm wide at the top of the flipped plate) and edge strips, so this left channels about 2.6 mm wide. Bambu closed each channel's top skin with bridge lines running *along* the channel, anchored only at its ends. The first top layer of every plate had Bridge lines up to 254 mm (DoD) and 175 mm (adhoc 480×504). The layer under it had "Floating vertical shell" lines up to 166 mm and 244 mm. Nothing was under any of these lines.

The "≤ 5.9 mm skin bridge" figure in #1 measured the gap *across* the rib, not the direction Bambu actually prints. Slicing evidence and scripts are in `analysis/bridges/` (`variants.py`, `rescan.py`, `table.py`; `results/table.md` lists every run).

**Baseline.** The `slicer` profile (15 % grid) also prints 254 mm lines along the ribs. Those lines rest on the grid every ≤ 7 mm (max unsupported span 6.9–7.0 mm), so the 0 % profile turned a borderline baseline into a real defect.

**Other things that did not fix it:**
- `ensure_vertical_shell_thickness` on or off;
- `bridge_angle` (internal bridges ignore it);
- `internal_bridge_support_thickness`;
- lightning, gyroid, cubic and triangles infill;
- 3 or 4 wall loops with 0 % infill.

**Hollow style.** The closed hollow core is a real void, so infill can't help. It also bridged lengthwise, 166 mm, with any profile. The fix is geometric: closed cores now keep an 8 mm solid plug at every grid intersection (`lightweight.HOLLOW_NODE_PLUG`). That leaves only straight channels, with a worst span of 5.0 mm.

**Lattice style.** Its rim strips and posts leave slots of varying width inside the walls: 0.9 mm on 400×250 and 1.8 mm on 150×150. 12 % crosshatch crosses these slots only every 10–41 mm, and Bambu closes each slot with one bridge line along it. Lattice plates therefore use **30 % grid** under "lean", which crosses any slot within about 3 mm. On the small DoD lattice that costs 62.5 g against 59.5 g for 12 % crosshatch. The alternatives cost more: 3 wall loops 65.6 g, 3 loops + 20 % crosshatch 52.4 g vs 48.4 g on 400×250, solid 57.1 g. PLA props now also use the plate profile; with the process defaults their 15 % grid tops left 6.8 mm floating shells (520×480 lattice).

**New gate.** `verify_slice` parses every Bridge / Floating-vertical-shell line, merging collinear moves into one line, and measures its *unsupported span*. The span is the longest stretch with no extrusion of the layer below, from any tool, within that extrusion's half width plus 0.05 mm. The slice FAILs if any span exceeds `StackParams.max_bridge` (6 mm, the stacking spec's bridge limit, the same one `stack_checks` uses for internal spans). The slice JSON reports the longest line and the worst span per tool. Line length alone can't be the gate: Bambu also labels walls standing on solid infill as "Floating vertical shell" (163 mm on a 100 %-infill plate, 0 mm span). The T1 (PETG) "Bridge" lines are ≤ 2 mm, and its 35 mm "floating" lines are separator walls standing on the plate's top skin (span 0).

**Candidates, full jobs** (PLA / PETG g, model time; gate = no span > 6 mm):

| profile (plates) | DoD gate, worst span | DoD PLA / PETG g, time | adhoc gate, worst span | adhoc PLA / PETG g, time |
|---|---|---|---|---|
| old lean (0 %) | FAIL 253 mm | 502.0 / 72.6, 21.7 h | FAIL 245 mm | 749.2 / 129.8, 34.2 h |
| slicer (15 % grid, defaults) | FAIL 7.0 | 666.9 / 72.6, 26.3 h | FAIL 7.0 | 1005.3 / 129.8, 40.9 h |
| lean + 15 % grid | FAIL 6.9 | 611.5 / 72.6, 25.4 h | FAIL 6.5 | 924.3 / 129.8, 39.6 h |
| lean + 20 % grid | PASS 5.1 | 624.4 / 72.6, 26.1 h | PASS 5.1 | 943.5 / 129.8, 40.4 h |
| lean + 10 % crosshatch | PASS 5.7 | 609.4 / 72.6, 25.3 h | PASS 5.8 | 902.1 / 129.8, 39.1 h |
| **lean + 12 % crosshatch (new default)** | **PASS 4.7** | **615.1 / 72.6, 25.6 h** | **PASS 4.7** | **912.0 / 129.8, 39.6 h** |

10 % crosshatch passes standard plates with only 0.2–0.3 mm to spare and fails the lattice (6.9 mm), so the default is 12 %. The correct lean profile costs about +113 g PLA and +3.9 h on DoD against the defective one, and saves 52 g and 0.7 h against the slicer defaults. The −167 g of option #1 and the "default (std)" set of section 3 are therefore void. Use the numbers above, and the final job numbers in `out/*-slice.json`.

### Edge strips (2026-12-04)

**Symptom.** The A2L "full" drawer, 652 × 316 mm, failed the gate with a 10.2 mm span; so did the same drawer on H2S. 640 × 316 passed.

**Cause.** The cause is not wide padding. 652 = 15 cells + a half-cell filler + 0.5 mm padding per side. The failing lines (z 13.4, x = 255.6, 15.9 mm long along y) run inside the edge strip of a padded outline edge. That strip is the solid band between the outline and the first cell opening: padding + 2.15 mm (half the rib) on standard plates, or the padding alone on hollow plates, where the core starts at the grid line. It holds two wall loops per side, about 1.74 mm. When the strip is 2.6–2.9 mm wide, a ~1 mm slot is left between the inner walls. 12 % crosshatch crosses it only where a line happens to fall, and Bambu closes it under the top skin with one bridge line along the slot.

`tests/padding_matrix.py` sweeps 1 set on P2S without the fix:
- 0.1–0.2 mm steps over 0–10.5 mm, on whole and half-cell grids, standard and hollow;
- 0.5 mm steps to 20.5 mm (filler off, job JSON only);
- cut-edge drawers.

It fails exactly for:

| style | failing padding | strip width | worst span |
|---|---|---|---|
| standard | 0.48–0.72 mm | 2.63–2.87 mm | 10–41 mm (every bed position tried) |
| hollow | 2.65–2.85 mm | 2.65–2.85 mm | 10–41 mm |
| lattice | none (30 % grid, open-frame padding) | – | ≤ 3.2 mm |

Everything else stays at or below 5.3 mm, including 4.5–21 mm padding. Narrower strips are walls plus gap fill, and wider ones get infill lines.

**Fix.** `stacking.padding_band` adds a Bambu modifier part, `padding_band`, over every edge strip whose width is 2.3–3.2 mm (the failing window plus ≥ 0.3 mm each side). Inside it, `job.PADDING_BAND_SETTINGS` sets sparse infill to 100 %, so the slot is printed solid.
- Depth: the strip + 0.35 mm on standard plates. On hollow plates it is the strip − 0.3 mm: a modifier reaching 0.35 mm over the hollow core's closing skin made Bambu bridge that skin lengthwise, 34 mm.
- The Bambu CLI honours it (`subtype="modifier_part"` in `model_settings.config`), and 127 × 127 went from 39.3 mm to 4.7 mm.
- STL exports write it as `…_padding_band_modifier.stl`.

**Rejected:**
- 30 % / 20 % grid or 25 % crosshatch inside the modifier: new 7.1–7.3 mm spans at the modifier's boundary, and 25 % crosshatch still fails at 0.5 mm.
- A modifier on every padding up to 4 mm: +28 % on a 130 × 130 plate, for nothing.

**Cost.** The cost falls only on drawers whose padding is in the window. It is about +1.0 g per 500 mm of padded edge (127 × 127 standard: 11.06 → 12.09 g; hollow 131.6: 13.09 → 15.06 g). DoD (3.5 mm padding) and adhoc 480 × 504 (9 mm / 0 mm) get no modifier, so the bridge fix changes nothing there.

### Separator interfaces and bed adhesion (2026-12-04, adhoc 480 × 504 print)

**Loose PETG on the padding strip.** Bambu treats the faces a plate shares with its separators as internal, because the plate and separator are parts of one object. So a plate's last layers under a separator got no top skin. Under the first separator layer of the adhoc job (z 4.4), the 9 mm padding strip at z 4.2–4.0 shows Sparse infill (12 % crosshatch) next to the top surface over the ribs. The PETG was laid onto open infill and printed as loose loops.

**Fix and gate.**
- `job.DEFAULT_OBJECT_SETTINGS["interface_shells"] = "1"`: every plate gets its top/bottom shells at each separator. Object level and project level both work in the CLI.
- The lean plate profile now uses 2 top layers: the first bridges the infill and the second closes the surface. 3 layers cost +36 g PLA on DoD.
- New gate, `verify_slice` "interfaces" (`job.interface_support`). On every layer whose tool set differs from the layer below, every extrusion is checked against the layer below. FAIL if any has an unsupported stretch longer than 1.0 mm. On a closed surface the longest is 0.6 mm (a PETG wall rounding a lattice corner over its 0.4 mm margin); over the old open infill they are 3.4–23 mm. G2/G3 arcs (arc fitting on X1, P1 and A1) are followed as arcs, not chords; the bridge gate's support raster does the same now.
  - Negative control, the printed adhoc G-code: FAIL, 13.4 mm, 9571 extrusions over the limit on the 37 PETG-on-PLA layers. The PLA-on-PETG layers were ≤ 0.45 mm.
  - After the fix: 0.19–0.25 mm on all four jobs.
  - `tests/test_bridges.py::test_interface_gate_negative_control` holds a synthetic pair.

**Corner lift.** The bed plate was printed flipped, so only its crest lands touched the bed: 4320 of 10558 mm² on adhoc, 2647 of 8885 mm² on DoD.
- `StackParams.first_plate_upright` is now on by default, so the bed plate's whole underside is on the bed: 10558 / 8885 mm².
- Interface 1 is then crest on crest. The separator there is kept within 0.1 mm of the crest (`_interface_footprint(lower_upright=True)`); with the usual 0.4 mm margin its outer PETG wall hung off the crest (gate: 34 mm).
- The flip mirrors a piece, so a bed piece with padding on two adjacent sides cannot nest under the next one. Then another piece of the stack goes to the bed (`_placed_stack`), else that stack's bed plate stays flipped. Custom stacks keep their listed order.
- Hollow bed plates stay flipped. Upright, their top (crest side, over the core cap) bridged 1.8–2.0 mm edge strips lengthwise, 36–43 mm, in 10 of the `--full` sizes. Hollow therefore keeps crest-land bed contact (DoD hollow 1884 of 8885 mm²). That is a known residual risk for corner lift.
- Brim was not used: plates fill the bed to within 0.25 mm, so a brim would run off it or into the tower.

| job | before (g PLA, PETG; time) | after |
|---|---|---|
| DoD | 615.15, 72.64; 25 h 38 m | 614.80, 72.42; 25 h 16 m |
| DoD lattice | 373.20, 91.81; 16 h 05 m | 413.09, 92.43; 17 h 32 m |
| DoD hollow (bed plate flipped) | 546.25, 64.12; 27 h 42 m | 552.12, 64.79; 27 h 26 m |
| adhoc 480 × 504 | 912.00, 129.79; 39 h 36 m | 937.77, 130.28; 39 h 34 m |

The extra PLA is what the plates should always have had: a closed surface under every separator. On standard DoD, fewer top layers on the stack-top plates offset it. Lattice gains the most, because its rims and posts now get their skins.

## 1. Where the material goes (current `jobs/dod.json`)

The job is one build plate holding 2 stacks × 18 plates: 5.5×4-cell plates (234.5×168) and 1×4 strips (45.5×168). The stacks are 85.8 mm tall, with 34 swaps and 28.1 h of printing. My G-code parse matches Bambu's own totals to 0.1 g.

| bucket | PLA g | PETG g | time h |
|---|---|---|---|
| plates: outer + inner walls | 362.1 | – | 12.0 |
| plates: internal solid infill | 89.4 | – | 3.5 |
| plates: sparse infill (15 % grid) | 71.5 | – | 2.3 |
| plates: top skin / bridge / floating shell / gap fill | 128.7 | – | 3.4 |
| separators (3 layers, 1.7 mm strips) | – | 53.1 | – |
| prime tower (26 mm) | 26.8 | 8.2 | 2.0 |
| flush (17 × 700 mm³ PLA, 17 × 230 mm³ PETG) | 15.0 | 4.9 | 1.0 |
| travel, swaps, other (times above include separator walls) | – | – | 3.9 |
| **total** | **693.7** | **66.1** | **28.1** |

- **Per plate (estimated, not sliced singly):** a 5.5×4 plate is about 29 g (39 g if solid) and a strip about 7 g. The slicer prints about 73 % of the solid volume.
- **The plates are 86 % of the job, and walls are 55 % of the plate PLA.** The remaining ~290 g is infill and skins. That 290 g is the real slicer lever.
- **Purge is not the biggest waste lever.** Flush (19.9 g, 1.0 h) is smaller than the tower (35 g, 2.0 h). Only 5.4 g of the tower is on the 34 swap layers. Bambu prints about 9 dense layers around every swap pair at 0.16 g each, and a 0.04 g shell on every other layer.
- **Swaps are already at the minimum.** With both stacks in lockstep, the count is 2·(18−1) = 34. The alternative segmentation y = [6, 6] needs two build plates, which means 44 swaps. Separator thickness and margin never change the count.
- **Lattice (`dod-lattice.json`) already exists:** 311.3 g PLA, 69.8 g PETG, 12.9 h. Its plates print at **2.6 mm**, not 3.0: the stack tip slice of 0.4 is cut on top of `plate_top` 3.0.

**Functional finding (correctness, not savings).** Bambu treats the faces between the separator and the plates as *internal*. The separators are therefore sliced with 15 % sparse infill rather than as a solid film:
- standard job: 2.5 g of sparse PETG;
- lattice job: 5.8 g, under the 12 mm post tops.

On the lattice, the PLA land prints over a 15 % PETG grid. That risks a rough plate face and mechanical keying into the separator. The fix is a per-part `sparse_infill_density: 100%` on the `separators` part. It costs +7.1 g PETG / +0.3 h on standard and +24.4 g / +1.1 h on lattice, and both recommended sets include it. An untested alternative is the global `interface_shells`, which would also thicken the plates.

## 2. Options, measured (Δ against their own baseline)

| # | option | ΔPLA | ΔPETG | Δtime h | function / risk |
|---|---|---|---|---|---|
| 1 | plates: `sparse_infill_density 0%`, `top_shell_layers 3`, `top_shell_thickness 0`, `ensure_vertical_shell_thickness disabled` (per part) | −167.4 | 0 | −4.9 | low: ribs become hollow under a 0.6 mm skin; walls unchanged. The skin bridges up to **5.9 mm** at the 4-way nodes without the lip (6.4 mm with the lip): inside the ~6 mm limit, but borderline (`skin_span.py`). Without the shell flag: −150.3 g, −5.4 h |
| 2 | `remove_bottom_lip` | −21.7 | 0 | −1.9 | very low: band, play (0.24) and capture (2.75 mm) unchanged; 37 mm contact per side |
| 3 | separator margin 0.4 → 0.2 | −4.5 | −9.0 | −0.7 | low–medium: 0.2 mm PETG beyond the 0.9 land |
| 4 | separators 3 → 2 layers | +0.5 | −20.3 | −0.85 | medium: Bambu wiki says 3; a 0.4 mm film may have pinholes where PLA welds to PLA |
| 5 | flush 700/230 → 450/150 mm³ | −5.4 | −1.7 | ≈ −0.3 (est.) | medium: **below Bambu's own rule** for support-type filaments (230 into, ≥ 700 out of PETG); white↔black is the worst colour case; contamination may bond plate to separator; test one interface first |
| 6 | prime tower off | −26.8 | −8.1 | −2.15 | medium–high: no pressure stabilisation after a swap; the first separator line may under-extrude |
| 7 | tower 26 → 18 / 22 mm | – | – | – | **does not slice:** "G-code conflicts" with the cell keep-out; cause not diagnosed (the planner assumes a square tower; Bambu sizes the depth itself). Saving unknown; rib wall and brim were not tested |
| 8 | `plate_top 3.5` (prints 3.0 mm) | −229.8 | +27.7 | −8.5 | **function trade:** capture 2.75 → 1.55 mm; the wider land needs more PETG |
| 9 | `plate_top 3.0` / lowpro (print 2.6 mm) | −297 / −316 | +31.5 / +16.4 | −12.9 / −15.1 | capture 1.14 mm, same as lattice |
| 10 | `wall_loops 1` | −110.5 | −3.0 | −1.6 | **rejected:** breaks the 2-line wall rule |
| L1 | lattice: plates lean (#1 settings) | −51.1 | 0 | −1.8 | low |
| L2 | lattice: `lattice_rib 0.84` (2 lines) | −26.1 | −5.5 | −1.0 | low–medium: thinner ribs between posts, contact unchanged. Gap fill drops 49 → 22 g; where the remaining 22 g sits (ribs, posts or rim) was not located |
| L3 | lattice: separators 2 layers | 0 | −21.6 | −0.86 | medium (as #4) |
| L4 | lattice: `lattice_post 10` | −7.1 | −1.5 | −0.5 | poor ratio: band contact 7.1 → 5.1 mm per side |
| L5 | lattice: `lattice_rim 2` | −5.2 | −1.1 | **+0.6** | rejected |
| L6 | lattice: `plate_top 2.8` | – | – | – | infeasible: the tip slice would cut below 2.5 |

Not worth pursuing: sparse separators (standard strips are already all perimeter; on the lattice they are the bug above); open-frame padding (the DoD has 3.5 mm of padding); flush into infill (the first PLA layer after a swap is the land, with no infill); "no sparse tower layers" (the nozzle would dive into an 85 mm cell well).

**Ranking by grams per unit of risk:**
1. #1 lean plate settings (≈ −167 g, low)
2. lattice L1 / L2
3. #2 remove the lip
4. #3 separator margin
5. #4 / L3 two separator layers
6. #5 flush
7. #6 tower off

The lattice and low-profile families are the biggest saving per gram. They are a deliberate trade: capture range falls 2.75 → 1.14 mm, and lattice band contact falls 37 → 7 mm per side. Play, interference, the 0.7–2.5 contact band, flipped printability (no bridges, no voids) and stack support (0 mm² unsupported) pass for every geometry variant.

## 3. Recommended sets (sliced, full DoD job, checks and slice verify PASS)

**Recommended default: keeps every function of the current standard plate** (`default_std_solidsep`):
- params: `remove_bottom_lip: true`, otherwise as `jobs/dod.json`;
- per-part `plates`: `sparse_infill_density "0%"`, `top_shell_layers 3`, `top_shell_thickness 0`, `ensure_vertical_shell_thickness "disabled"`;
- per-part `separators`: `sparse_infill_density "100%"`;
- stack params, flush and tower unchanged.

**Recommended aggressive (standard geometry)** (`aggr_std_solidsep`): the default, plus
- `separator_layers 2`, `separator_layers_bridge 2`, `separator_margin 0.2`;
- `flush_volumes {"1,2": 150, "2,1": 450}`.

**Lattice sets: only if the lower capture range is acceptable.** Capture falls from 2.75 to 1.14 mm, and the guiding chamfer is on the list of things not to trade. This already applies to `dod-lattice.json` today.
- default (`default_lat_solidsep`): `lightweight_style 1`, `lattice_rib 0.84`, the same plate and separator per-part settings;
- aggressive (`aggr_lat_solidsep`): the lattice default plus the aggressive stack and flush values. Turning the tower off as well (`enable_prime_tower false`) saves about another 27 g and 1.75 h, but that combination was only sliced without the solid separators.

| set | PLA g | PETG g | total g | time h | vs current std (759.8 g, 28.1 h) |
|---|---|---|---|---|---|
| current std | 693.7 | 66.1 | 759.8 | 28.10 | – |
| **default (std)** | 501.4 | 73.2 | **574.6** | **21.8** | −185 g (−24 %), −6.3 h |
| aggressive (std) | 499.5 | 43.0 | 542.5 | 20.64 | −217 g (−29 %), −7.5 h |
| current lattice | 311.3 | 69.8 | 381.1 | 12.92 | – |
| default (lattice) | 234.0 | 88.7 | 322.7 | 11.04 | −59 g vs lattice (−437 g vs std) |
| aggressive (lattice) | 228.7 | 59.1 | 287.8 | 9.73 | −93 g vs lattice (−472 g vs std) |

**Not verified:**
- warping or flatness of hollow (0 % infill) ribs;
- adhesion and release with 2-layer separators and the reduced flush;
- separator release with solid PETG.

Print one 2-plate interface of each before committing a 20-hour job. Implementing any of this means:
- the exporter writing `Part.settings` for `plates` and `separators`;
- new defaults in `StackParams` and `MIXED_PLA_PETG_DEFAULTS`;
- planner support for a non-square tower.
