# Controller enclosure

A 3D-printable box for the `ESP32_Relay_30A_X2_V1.1` door controller board.
The model is `controller_box.scad` (OpenSCAD, parametric). Ready-made STLs
for the default settings are in `stl/`.

![preview](preview.png)

The outside is about 103 × 123 × 44 mm, plus an 18 mm mounting ear at each corner
(139 mm wide across the ears).

## What's in it

- **Floor**: 1.2 mm (`floor_t`). The wall the box is screwed to backs it,
  so it only has to keep out dust and insects and cover the board's
  underside. Set `floor_t = 2.4` for a stiffer box (about 10 g more).
- **Walls and lid top**: 1.6 mm (`wall`, `lid_t`), four lines with a
  0.4 mm nozzle. The snap groove leaves 0.9 mm of wall; if that feels
  weak, `wall = 2.0` adds about 10 g.
- **Standoffs** under the four corner holes, 6 mm tall to clear the
  through-hole pins on the underside. Each standoff has a pilot hole for an
  M3 self-tapping screw. Set `screw_mode = "heat_insert"` to use M3 heat-set
  inserts (4.2 mm hole) instead. A 0.6 mm, 45° chamfer (`hole_chamfer`)
  at the top of each hole lets the screw start easily and centre itself.
- **Room at the screw terminals**: 12 mm between each green terminal and
  the end wall, so wire can bend into it.
- **Wiring bay**, 26 mm wide, beside the board, for Wago lever connectors,
  the reader cable and spare wire. Set `bay_side` to move it to the other
  side.
- **Wire entries** (2026-11-11, named for what each sits over; set a
  length to 0 to close one; each has its own `_offset` to nudge its centre
  without touching any of the math): a 22 × 10 mm slot in the +Y end wall,
  centred directly over the green power terminal (`pwr_slot_l`/`_w`/
  `_offset`); a 50 × 14 mm slot in the opposite (-Y) end wall, centred over
  the green relay terminals (`relay_slot_l`/`_w`/`_offset`), sized
  generously since real wires pass through it; a disabled slot in the
  outside side wall from an earlier pass at this, kept in case it's needed
  after all (`side_slot_l`/`_w`/`_offset`, `side_slot_l = 0` by default);
  and a 40 × 14 mm oblong opening straight through the floor, in the
  wiring bay to the right of the board (`floor_slot_l`/`_w`/
  `_offset_x`/`_offset_y`) - for a cable gland or conduit coming up through
  the mounting wall instead of around the sides. The three wall slots
  share one height above the floor, `slot_z`.
- **Lid**: a 6 mm lip fits inside the walls (`fit_clear` = 0.2 mm per
  side). A 20 mm bump in the middle of each side of the lip clicks into a
  groove inside the wall. The bumps reach 0.6 mm into the groove
  (`snap_bump`), ramp on the way in, and have a flat top that catches when
  the lid is pulled. Notches halfway along each long side let you pry the
  lid off with a flat screwdriver.
- **Lid screws** (2026-12-02, after a lid on a wall-mounted box worked
  loose and fell): two screws, on opposite corners, go through the side
  walls into bosses on the lid's lip. Use M3 × 8 self-tapping pan-head
  screws, or #4 × 3/8" sheet-metal screws. Drive them gently; it's a
  self-tapping hole in plastic. `lid_screws = false` leaves them out. The
  bosses clear the relays by about 1 mm.
- **Light pipes** over the STATUS and PWR LEDs. These are tubes that run
  from the lid down to just above each LED, so wiring can't block the light.
- **Flared tube bases** (2026-12-02): each tube widens into a cone where
  it meets the lid (`tube_cone_h` = 5 mm tall, `tube_cone_w` = 2.5 mm wider
  at the lid), so a dropped lid doesn't snap the tubes off at a sharp
  inside corner. The lid prints top-down, so the cones need no support.
- **Pin holes** over BOOT and RST. A guide tube steers a paperclip onto the
  button with the lid on. Holding BOOT for 3 seconds clears the claim
  (`checkBootHoldReset()` in the firmware).
- Labels are debossed into the lid next to each hole.
- Four 4 mm-thick screw ears with 5.5 mm slotted holes for 3/16" blue
  Tapcon masonry screws. There's room beside the wall for a 1/4" nut
  driver or a Phillips bit. Use 3/16" × 1-1/4" Tapcons, and drill 5/32"
  into the masonry.

## DIN-rail mount

![DIN mount with the board on it](preview_din_mount.png)

`controller_din_mount.scad` is an open plate for a 35 mm (TS35 × 7.5) DIN
rail, for use inside a panel or cabinet that already keeps out dust. It has
no walls or lid: the board screws onto four standoffs, and the plate clips
onto the rail. The board dimensions come from `controller_box.scad` (it is
included), so a correction there carries over. STL: `stl/controller_din_mount.stl`.

- **Size**: 88 mm along the rail × 89 mm. The rail runs across the board's
  width, so the board hangs long side vertical, power terminal at the top.
  The tops of the relays sit about 43 mm off the rail's face.
- **Standoffs**: the same as the box (6 mm, M3 self-tapping, or
  `screw_mode = "heat_insert"`).
- **Wire loops**: a 14 mm strip beside the board (`strip_side`) carries
  three arches, each 8 × 6 mm inside. Two are where the box's side-wall wire
  slot was and one is at the power end, where the bay's end slot was. Wires
  or a zip tie run through them lengthwise. `loop_y` lists their positions
  from the relay end; add or move entries freely.
- **Rail clip**: a 4.5 mm foot (`foot_t`) under a 2.5 mm plate. A groove
  across the back takes the rail. There is a fixed hook along the power end
  and a spring latch at the relay end: a slider on two flexing beams, with a
  tab 6 mm past the plate edge.
- **Mounting**: hook the top over the rail's upper flange and press the
  bottom on. The latch's ramp pushes it aside and it snaps over the lower
  flange. To remove, put a flat screwdriver in the tab's slot, lever it down
  about 2 mm, and tilt the plate off.
- **Printing**: foot-down, no supports, same settings as the box. The
  groove ceiling is a 36 mm bridge. The latch prints on the bed with a
  0.6 mm (`latch_gap`) gap under the plate, so check that it slides freely.
  If the bridge drooped onto it, free it with a knife or raise `latch_gap`.
- **Tuning**: if the latch is too stiff, lower `spring_t` to 1.0 or raise
  `spring_len`. If the plate rocks on the rail, lower `rail_slot_h`. For a
  TS35 × 15 rail (1.5 mm flange), set `rail_slot_h = 1.9`. `rail_y` moves
  the rail along the plate's length.
- No light pipes or pin holes are needed: the LEDs, BOOT and RST are in the
  open.

```
openscad -D 'part="mount"' -o stl/controller_din_mount.stl controller_din_mount.scad
```

## Side-mount box (antenna away from the wall)

`controller_box_side.scad` (2026-12-09) is a second box in which the board
stands on edge, at right angles to the mounting wall, instead of lying flat
against it. In the flat box the ESP32's antenna sits about 7 mm from the
wall, and one door showed what that can cost: the board heard its APs
well but they barely heard it. Here the antenna end of the board points
up and the ESP32 module is 62 to 81 mm out from the wall. The flat box is
unchanged; the board dimensions come from `controller_box.scad` (it is
included). STLs: `stl/controller_box_side_base.stl`, `_lid.stl`, `_fit_test.stl`.

- **Size**: 97 mm out from the wall × 123 mm tall × 45 mm wide; 163 mm tall
  with the ears.
- **On the wall**: the back wall (2.4 mm, `back_t`) goes against the wall,
  with an ear at the top and bottom for a 3/16" Tapcon. Power and antenna
  end up, relay terminals down. The lid is on the board's component side,
  so it comes off sideways and leaves every terminal in front of you.
- **Wiring**: a 22 mm channel between the back wall and the
  board for wires running past it; the wiring bay is at the top, above the
  power terminal. Slots: top wall over the power terminal, bottom wall
  under the relay terminals, and the back wall at the top end (running
  down the wiring channel, just inside the top wall) for wires that come
  out of the wall. Each has a length (0 = not cut), width and
  offset.
- **Splice connectors, on the back wall** (moved off the lid 2026-12-16):
  inline lever splice connectors (30 × 8 × 13 mm, one wire in each end)
  clip together side by side. They lie on the inside of the back wall in
  the wiring channel, levers toward the board, running up and down the box
  just below the back-wall wire slot (`end_room` = 8 mm between them), and
  stack from the floor toward the lid (`stack_n` = 4 fills it). Two end
  posts on the back wall grip the ends of the block (`cradle_clear`); each
  is a frame with a window the wires pass through, so the wire holes must
  be within about 7 mm of the connector's back (`post_h` − `post_bar`). A
  zip tie through two slots in the back wall, under and over the block,
  straps it to the wall; outside, the tie lies in a 1.4 mm groove so the
  box still sits flat. The block stays in the base when the lid comes off,
  and the top of the box over the antenna is empty. `conn_y_offset` moves
  the block up or down; the channel is the connector height plus
  `chan_wire_room` (9 mm) for wires running past. The 30 × 8 mm is from the
  seller's drawing; measure one before printing. `cradle = false` leaves it
  out.
- **Lid**: the same lip and snap as the flat box, and light pipes for the
  STATUS and PWR LEDs. No pin holes for BOOT and RST: pull the lid to press
  them (`button_pipes = true` puts the holes back). Two screws:
  one through the front wall low down, one through the bottom wall, so
  both can be reached on the wall and neither is near the antenna.
- **Printing**: as the flat box. The base prints on the face the board
  screws to; the ears are part of the back wall. The floor is 2.0 mm
  (`side_floor_t`) since no wall backs it here.
- Keep metal and wire away from the top of the box above the ESP32.
- The `clash_base`, `clash_lid` and `clash_cradle` parts intersect each part
  with the board and connector stand-ins; all should render empty after any
  change.

```
openscad -D 'part="base"' -o stl/controller_box_side_base.stl controller_box_side.scad
openscad -D 'part="lid"' -o stl/controller_box_side_lid.stl controller_box_side.scad
openscad -D 'part="fit_test"' -o stl/controller_box_side_fit_test.stl controller_box_side.scad
```

## Where the dimensions come from

Photos of the board and its drawing are in [`../board`](../board/README.md).

The board outline (68 × 83 mm), the mounting-hole spacing (62 × 77.2 mm,
centred), and the positions of the LEDs, buttons, headers and terminals come
from the board's dimensioned drawing. A few values in the `.scad` file are
still estimates from photos, so check them with calipers if anything fits
badly:

| Parameter | Current value | How to measure |
|---|---|---|
| `tallest` | 28.5 | PCB top to relay top |
| `pwr_oh`, `relay_oh` | 6.5 | how far the terminals stick out past the board edge |

Print `part = "fit_test"` first. It's a 1.2 mm skeleton of the base: the
outline with a 5 mm wall, the four standoffs on a frame under the board, and
the mounting ears. Screw the board onto it to check the holes and the room
around the terminals, and try a Tapcon in an ear slot.

## Printing

- **Estimate (Snapmaker U1, PETG)**: base ~1.5 h and ~60 g, lid ~45 min
  and ~33 g, fit test ~35–45 min and ~22 g. These come from the part
  volumes; your slicer's estimate is the real one.
- **Material**: PETG or ASA. PLA softens in a hot ceiling space.
- **Settings**: 0.2 mm layers, 4 walls (fills the 1.6 mm walls solid), 20% infill, no supports.
- **Both at once**: `stl/controller_box_plate.stl` has the base and lid
  side by side (about 250 × 123 mm), ready to print together in one job.
  It fits the U1's 270 mm bed. `plate_gap` sets the space between them.
  `controller_box_plate.3mf` is the same plate as a Snapmaker Orca project
  with its print settings. After re-exporting the plate STL, re-import it
  into that project so the two match.
- **Orientation**: print the base floor-down. The lid STL is already flipped
  so its top face goes on the bed. The bay's wire slots bridge up to about
  36 mm, which PETG handles fine.
- **Lid fit**: if the lid is too tight, raise `fit_clear` to 0.25–0.3. If
  it's loose, lower it to 0.15.
- **LED windows**: to close the LED holes, set `led_skin = 0.4` and print
  the lid in white or natural filament. The LEDs then glow through a thin
  printed window.

## Exporting

Open `controller_box.scad` in OpenSCAD, choose `part` in the Customizer,
press F6, then F7. From the command line:

```
openscad -D 'part="base"' -o stl/controller_box_base.stl controller_box.scad
```

Change `part` to `lid`, `plate` or `fit_test` to export the other parts.

## Notes

- Printed plastic isn't plenum-rated. If a box goes above a return-air
  ceiling, check whether local code needs a rated enclosure.
- The relays are rated for mains voltage, but this box is designed for
  low-voltage door strikes. Don't switch mains voltage in it.
- Keep the box away from metal near the ESP32 antenna, which sits behind the
  power-terminal end wall.

## Soldering jig (VESA arm)

`controller_solder_jig.scad` (2026-12-09) holds a board on a VESA monitor
arm while you solder header pins. The board screws into an open frame (the
same four M3 holes as the box) that pivots between two uprights on a VESA
plate, so you fit pins from the top, turn the frame over and solder from
underneath. Tightening the pivot bolts clamps the frame at any angle.
Print `controller_solder_jig_plate.3mf` (both parts on one bed), or the
`base`/`frame` STLs in `stl/`.

- **Base**: 116 × 138 mm, holes for VESA 75 and 100 (`vesa`). M4 screws
  come through the arm's plate from behind into M4 nuts in hex pockets on
  the front.
- **Frame**: the board sits on 4 mm standoffs (`spacer_h`), clear of the
  pins on its underside, with an open window under the whole board and
  2 mm of room past each edge. The pivot runs along the board's length,
  through the middle of the board, 49 mm above the plate: the board and
  its relays clear the plate all the way round (`clash_swing` checks it at
  any `tilt`).
- **Pivot**: an M5 × 20-25 bolt through each upright into its trunnion,
  with an M5 nut dropped into the slot in the trunnion. A thumb screw or
  wing bolt makes it easier to adjust.
- **Tip**: header pins fall out when the board is turned over. Press the
  header against the board with a piece of card or tape before you flip
  it, solder one pin, check it's square, then do the rest.
