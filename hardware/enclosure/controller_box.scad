// Door controller enclosure for the ESP32_Relay_30A_X2_V1.1 board
// (ESP32-32E, two Songle SLA-05VDC relays, 7-28 V input).
//
// Open in OpenSCAD, pick `part` in the Customizer (Window -> Customizer),
// F6 to render, F7 to export STL. The board outline, hole spacing and the
// LED/button/header/terminal positions come from the board's dimensioned
// drawing (68 x 83 mm, holes 62 x 77.2 mm). Heights and how far the terminals
// overhang the board edge are still estimates from photos. Print `fit_test`
// first.
//
// Coordinates in the "Board" section are on the board itself, component
// side up, oriented like the first reference photo:
//   origin = PCB corner at the relay-terminal end, power-terminal side
//   +X     = across the 68 mm width, toward the BOOT button / status LED
//   +Y     = along the 83 mm length, toward the ESP32 antenna / power terminal

/* [What to render] */
part = "assembly"; // [assembly, base, lid, plate, fit_test]
plate_gap = 8;      // "plate": space between the base's ears and the lid

/* [Board] */
pcb_w = 68.0;        // board width (X), from the drawing
pcb_l = 83.0;        // board length (Y), from the drawing
pcb_t = 1.6;
hole_dx = 62.0;      // mounting-hole centre spacing across X (centred)
hole_dy = 77.2;      // mounting-hole centre spacing along Y (centred)
pwr_oh = 6.5;        // ESTIMATE: power terminal sticks out past the +Y edge
relay_oh = 6.5;      // ESTIMATE: relay terminals stick out past the -Y edge
tallest = 28.5;      // ESTIMATE: relay top above the PCB top surface

// Power terminal (7-28V / GND / 5V): X span on the board
pwr_x0 = 6.4;
pwr_x1 = 21.6;
// Relay terminals (NO/COM/NC x2): X spans
relay1_x0 = 7.7;
relay1_x1 = 30.9;
relay2_x0 = 37.1;
relay2_x1 = 60.5;

// Lid holes: [x, y, hole d, tube od, tube bottom above PCB, label,
//             label dx, label dy, is_led]
// The tubes keep wires from blocking the light and guide a paperclip
// straight onto a button.
pipes = [
    [62.1, 81.4, 3.5, 6.0,  4, "STATUS", 0,  6.0, true],
    [24.5, 81.0, 3.5, 5.0, 12, "PWR",    0,  6.0, true],
    [63.4, 75.9, 2.2, 4.0,  4, "BOOT",   0, -5.5, false],
    [34.0, 80.7, 2.2, 4.0,  4, "RST",    0, -5.5, false],
];

/* [Box] */
wall = 1.6;         // 4 lines at 0.4 mm; 2.0 if the snap groove feels weak
floor_t = 1.2;      // the mounting surface backs it; 2.4 for a stiffer box
lid_t = 1.6;
side_clear = 3;      // board edge to inside wall (X)
end_gap = 12;        // terminal face to inside wall (Y): room to bend wire
bay_w = 26;          // wiring bay for Wago connectors and service loops
bay_side = "right";  // [right, left]
headroom = 5;        // above the relays
corner_r = 3;        // inside corner radius

/* [Standoffs] */
standoff_h = 6;      // under-side pins need ~3 mm
standoff_od = 7;
screw_mode = "self_tap"; // [self_tap, heat_insert]
self_tap_d = 2.6;    // M3 self-tapping into plastic
insert_d = 4.2;      // common M3 heat-set insert
insert_depth = 5.5;
hole_chamfer = 0.6;  // 45-degree lead-in at the top of each screw hole; 0 = none

/* [Wire entries] */
// Four independent openings (2026-11-11), named for what they sit over
// rather than where they happen to be cut, since that's what matters when
// picking a size. Each has a length (`_l`, 0 = none), a width (`_w`, the
// slot's narrow dimension - for the three wall slots this is literally
// the diameter of the two end-cap circles x_slot()/y_slot() hull together,
// so an `_l` too close to `_w` gives an overlapping, lumpy near-circle
// instead of a clean capsule - keep `_l` at least a few mm more than `_w`),
// and an `_offset` that shifts its centre away from the default position
// (computed from the board's own dimensions above) without having to
// touch any of the math below - positive moves it in +X for the three
// wall slots (toward the BOOT button/status LED side of the board), and
// in +X/+Y for the floor slot.

// +Y end wall, over the green POWER terminal.
pwr_slot_l = 22;
pwr_slot_w = 10;
pwr_slot_offset = 0;

// -Y end wall, over the green RELAY terminals. Sized generously (real
// wires pass through here) since the two relay terminals together are
// much wider than the power terminal alone.
relay_slot_l = 50;
relay_slot_w = 14;
relay_slot_offset = 0;

// Outside SIDE wall (the long wall on whichever side bay_side picks).
// Disabled by default (0 = not cut) - kept so a nonzero length re-enables
// it without re-adding the parameter.
side_slot_l = 0;
side_slot_w = 14;
side_slot_offset = 0;

slot_z = 18;  // all three wall slots' height above the inside floor (shared): centre ~2 mm below mid-wall

// Oblong opening straight through the FLOOR, in the wiring bay (to the
// right of the board) - e.g. for a cable gland or conduit coming up
// through the mounting wall instead of around the sides. Oriented the
// long way along Y since the bay (bay_w) is much narrower than the box is
// long.
floor_slot_l = 40;
floor_slot_w = 14;
floor_slot_offset_x = 0;
floor_slot_offset_y = 0;

/* [Lid] */
fit_clear = 0.2;     // per side; raise if the lid is too tight
lip_t = 1.8;
lip_h = 6;
snap = true;
snap_bump = 0.8;     // engagement past the wall is snap_bump - fit_clear (0.6 mm)
snap_len = 20;
// Two screws through the side walls into bosses on the lid's lip, on
// opposite corners, so a lid can't be knocked or pried off (2026-12-02:
// a lid on a wall-mounted box worked loose and fell). M3 x 8 self-tapping
// pan head, or #4 x 3/8" sheet-metal screw.
lid_screws = true;
lid_screw_y = 35;    // each screw's distance from the middle of its side
lid_screw_clear_d = 3.4;
lid_boss_d = 5;      // how far each boss reaches in from the lip
lid_boss_w = 9;
tube_cone_h = 5;     // flared base where each tube meets the lid (0 = none)
tube_cone_w = 2.5;   // how far the flare reaches past the tube at the lid
led_skin = 0;        // >0 leaves a thin window over each LED (print the lid in white/natural)
labels = true;
label_size = 3.5;
label_depth = 0.6;

/* [Mounting ears] */
ears = true;
ear_len = 18;        // leaves room for a 1/4" nut driver beside the wall
ear_w = 18;
ear_t = 4;
ear_screw_d = 5.5;   // 3/16" Tapcon masonry screw (blue)
ear_inset = 16;      // from each end of the box

/* [Fit test] */
ft_floor = 1.2;      // thin skeleton floor
ft_wall_h = 5;       // outer wall height, to check the outline
ft_bar_w = 8;        // width of the frame and cross bars

/* [Hidden] */
$fn = 48;
eps = 0.01;
library_only = false; // controller_box_din.scad sets this so only its own output renders

// ---------- derived ----------
pcb_bot_z = floor_t + standoff_h;
pcb_top_z = pcb_bot_z + pcb_t;
wall_h = pcb_top_z + tallest + headroom;   // base height, outside
in_x = 2 * side_clear + pcb_w + bay_w;
in_y = 2 * end_gap + relay_oh + pcb_l + pwr_oh;
out_x = in_x + 2 * wall;
out_y = in_y + 2 * wall;
bx = wall + side_clear + (bay_side == "left" ? bay_w : 0);  // board origin
by = wall + end_gap + relay_oh;
bay_x0 = bay_side == "left" ? wall : wall + 2 * side_clear + pcb_w;
bay_cx = bay_x0 + bay_w / 2;
// X centre of the green power terminal (board-local pwr_x0..pwr_x1), in box
// coordinates - the default centre of pwr_slot_* (before its own _offset).
pwr_term_cx = bx + (pwr_x0 + pwr_x1) / 2;
// Y centre of the green relay terminals' overhanging body (board-local
// -relay_oh..-relay_oh+16.5, matching board_ghost()'s relay cubes), in box
// coordinates - the default centre of side_slot_* (before its own _offset).
relay_term_cy = by - relay_oh + 8.25;
// X centre of BOTH green relay terminals combined (board-local
// relay1_x0..relay2_x1), in box coordinates - the default centre of
// relay_slot_* (before its own _offset).
relay_term_cx = bx + (relay1_x0 + relay2_x1) / 2;
lip_z0 = wall_h - lip_h;
snap_z = wall_h - lip_h / 2;

for (p = pipes) echo(str(p[5], " cone reaches x ", bx + p[0] - p[3]/2 - tube_cone_w, "..", bx + p[0] + p[3]/2 + tube_cone_w,
                     " y ", by + p[1] - p[3]/2 - tube_cone_w, "..", by + p[1] + p[3]/2 + tube_cone_w,
                     " down to z ", wall_h - tube_cone_h, " (pcb top ", pcb_top_z, ")"));
echo(str("Lip inner face: x ", wall + fit_clear + lip_t, "..", wall + in_x - fit_clear - lip_t,
         " y ", wall + fit_clear + lip_t, "..", wall + in_y - fit_clear - lip_t, ", lip from z ", lip_z0));
echo(str("Outside: ", out_x, " x ", out_y, " x ", wall_h + lid_t, " mm"));

// ---------- 2D helpers ----------
module rrect(x, y, r) { offset(r) offset(-r) square([x, y]); }
module interior2d() { translate([wall, wall]) rrect(in_x, in_y, corner_r); }
module outer2d() { rrect(out_x, out_y, corner_r + wall); }

// ---------- base ----------
module base() {
    difference() {
        union() {
            linear_extrude(wall_h) outer2d();
            if (ears) ears();
        }
        translate([0, 0, floor_t]) linear_extrude(wall_h) interior2d();
        // lead-in chamfer on the inside top edge
        hull() {
            translate([0, 0, wall_h - 0.8]) linear_extrude(eps) interior2d();
            translate([0, 0, wall_h]) linear_extrude(eps) offset(0.8) interior2d();
        }
        if (snap)
            translate([0, 0, snap_z - 0.8]) linear_extrude(1.6)
                offset(snap_bump - fit_clear + 0.1) interior2d();
        if (lid_screws)
            for (sp = lid_screw_points())
                translate([sp[0] - 1, sp[1], snap_z]) rotate([0, 90, 0])
                    cylinder(d = lid_screw_clear_d, h = wall + 2);
        bay_openings();
        floor_opening();
        // pry notches, mid-way along each long side
        for (x = [-1, out_x - wall - 1])
            translate([x, out_y / 2 - 6, wall_h - 1.5]) cube([wall + 2, 12, 2]);
    }
    standoffs();
}

module standoffs(z0 = floor_t) {
    for (p = hole_xy())
        translate([p[0], p[1], z0 - eps]) difference() {
            union() {
                cylinder(d = standoff_od, h = standoff_h + eps);
                cylinder(d1 = standoff_od + 3, d2 = standoff_od, h = 2);
            }
            if (screw_mode == "heat_insert")
                translate([0, 0, standoff_h - insert_depth])
                    cylinder(d = insert_d, h = insert_depth + 1);
            else
                translate([0, 0, 0.8]) cylinder(d = self_tap_d, h = standoff_h + 1);
            standoff_lead_in();
        }
}

// Cone at the top of a standoff's hole, so a screw (or heat-set insert)
// starts easily and centres itself. Cut from a standoff whose origin is
// its base.
module standoff_lead_in() {
    d = screw_mode == "heat_insert" ? insert_d : self_tap_d;
    if (hole_chamfer > 0)
        translate([0, 0, standoff_h - hole_chamfer + eps])
            cylinder(d1 = d, d2 = d + 2 * hole_chamfer + 2 * eps, h = hole_chamfer + eps);
}

function hole_offsets() = [
    for (sx = [-1, 1], sy = [-1, 1]) [pcb_w / 2 + sx * hole_dx / 2, pcb_l / 2 + sy * hole_dy / 2]
];

function hole_xy() = [
    for (h = hole_offsets()) [bx + h[0], by + h[1]]
];

// slot through a wall that faces +/-Y; y0 = outer face of that wall
module y_slot(xa, xb, zc, h, y0) {
    translate([0, y0 - 1, zc]) rotate([-90, 0, 0]) hull() {
        translate([xa + h / 2, 0, 0]) cylinder(d = h, h = wall + 2);
        translate([xb - h / 2, 0, 0]) cylinder(d = h, h = wall + 2);
    }
}

// slot through a wall that faces +/-X; x0 = outer face of that wall
module x_slot(ya, yb, zc, h, x0) {
    translate([x0 - 1, 0, zc]) rotate([0, 90, 0]) hull() {
        translate([0, ya + h / 2, 0]) cylinder(d = h, h = wall + 2);
        translate([0, yb - h / 2, 0]) cylinder(d = h, h = wall + 2);
    }
}

module bay_openings() {
    zc = floor_t + slot_z;
    if (side_slot_l > 0) {
        cy = relay_term_cy + side_slot_offset;
        x_slot(cy - side_slot_l / 2, cy + side_slot_l / 2, zc,
               side_slot_w, bay_side == "left" ? 0 : out_x - wall);
    }
    if (pwr_slot_l > 0) {
        cx = pwr_term_cx + pwr_slot_offset;
        y_slot(cx - pwr_slot_l / 2, cx + pwr_slot_l / 2, zc, pwr_slot_w, out_y - wall);
    }
    if (relay_slot_l > 0) {
        cx = relay_term_cx + relay_slot_offset;
        y_slot(cx - relay_slot_l / 2, cx + relay_slot_l / 2, zc, relay_slot_w, 0);
    }
}

// Oblong opening straight through the floor, in the bay (2026-11-11,
// the owner's review) - e.g. for a cable gland or conduit coming up through
// the mounting wall rather than around the sides. A stadium/slot shape
// (hull of two circles), long way along Y since the bay is much narrower
// (X, bay_w) than the box is long (Y).
module floor_opening() {
    if (floor_slot_l > 0)
        translate([bay_cx + floor_slot_offset_x, wall + in_y / 2 + floor_slot_offset_y, -eps])
            linear_extrude(floor_t + 2 * eps)
                hull() for (s = [-1, 1])
                    translate([0, s * (floor_slot_l - floor_slot_w) / 2])
                        circle(d = floor_slot_w);
}

module ear2d() {
    difference() {
        hull() {
            translate([-2, 0]) square([2, ear_w]);
            translate([ear_len - ear_w / 2, ear_w / 2]) circle(d = ear_w);
        }
        hull() for (dx = [-1.5, 1.5])
            translate([ear_len - ear_w / 2 + dx, ear_w / 2]) circle(d = ear_screw_d);
    }
}

module ears() {
    for (yy = [ear_inset, out_y - ear_inset]) {
        translate([out_x, yy - ear_w / 2, 0]) linear_extrude(ear_t) ear2d();
        translate([0, yy - ear_w / 2, 0]) mirror([1, 0, 0]) linear_extrude(ear_t) ear2d();
    }
}

// ---------- fit test: a thin skeleton of the base ----------
// Checks the outline, the standoff positions and the room around the
// terminals for a fraction of the plastic. The board screws on to it.
module fit_test() {
    linear_extrude(ft_floor) union() {
        difference() { outer2d(); offset(-ft_bar_w) interior2d(); }
        difference() {
            translate([bx - ft_bar_w / 2, by - ft_bar_w / 2])
                square([pcb_w + ft_bar_w, pcb_l + ft_bar_w]);
            translate([bx + ft_bar_w / 2, by + ft_bar_w / 2])
                square([pcb_w - ft_bar_w, pcb_l - ft_bar_w]);
        }
        translate([0, by + pcb_l / 2 - ft_bar_w / 2]) square([out_x, ft_bar_w]);
        translate([bx + pcb_w / 2 - ft_bar_w / 2, 0]) square([ft_bar_w, out_y]);
    }
    linear_extrude(ft_wall_h) difference() { outer2d(); interior2d(); }
    if (ears) ears();
    standoffs(ft_floor);
}

// ---------- lid (modelled in its assembled position) ----------
module lid() {
    difference() {
        union() {
            translate([0, 0, wall_h]) linear_extrude(lid_t) outer2d();
            translate([0, 0, lip_z0]) linear_extrude(lip_h + eps) difference() {
                offset(-fit_clear) interior2d();
                offset(-fit_clear - lip_t) interior2d();
            }
            if (snap) snap_bumps();
            if (lid_screws) lid_bosses();
            for (p = pipes) {
                z0 = pcb_top_z + p[4];
                translate([bx + p[0], by + p[1], z0]) cylinder(d = p[3], h = wall_h - z0 + eps);
                // A cone where the tube joins the lid, so a drop doesn't
                // snap the tube off at a sharp inside corner.
                if (tube_cone_h > 0)
                    translate([bx + p[0], by + p[1], wall_h - min(tube_cone_h, wall_h - z0)])
                        cylinder(d1 = p[3], d2 = p[3] + 2 * tube_cone_w,
                                 h = min(tube_cone_h, wall_h - z0) + eps);
            }
        }
        if (lid_screws)
            for (sp = lid_screw_points())   // pilot hole, stops 1 mm short of the boss's inner face
                translate([sp[0] - sp[2], sp[1], snap_z]) rotate([0, sp[2] * 90, 0])
                    cylinder(d = self_tap_d, h = wall + fit_clear + lip_t + lid_boss_d);
        for (p = pipes) {
            top = (p[8] && led_skin > 0) ? wall_h + lid_t - led_skin : wall_h + lid_t + 1;
            z0 = pcb_top_z + p[4] - 1;
            translate([bx + p[0], by + p[1], z0]) cylinder(d = p[2], h = top - z0);
        }
        if (labels)
            for (p = pipes)
                translate([bx + p[0] + p[6], by + p[1] + p[7], wall_h + lid_t - label_depth])
                    linear_extrude(label_depth + 1)
                        text(p[5], size = label_size, halign = "center", valign = "center",
                             font = "Liberation Sans:style=Bold");
    }
}

// [x of the outside wall face, y, +1 = left wall / -1 = right wall]
function lid_screw_points() = [
    [0, out_y / 2 - lid_screw_y, 1],
    [out_x, out_y / 2 + lid_screw_y, -1],
];

module lid_bosses() {
    for (sp = lid_screw_points()) {
        x_in = wall + fit_clear + lip_t - 0.5;      // overlaps the lip
        x0 = sp[2] > 0 ? x_in : out_x - x_in - lid_boss_d - 0.5;
        translate([x0, sp[1] - lid_boss_w / 2, lip_z0]) cube([lid_boss_d + 0.5, lid_boss_w, lip_h + eps]);
    }
}

// The bump ramps out over its lower 0.6 mm, so the lid pushes on easily,
// and has a flat top that catches the groove's top edge when pulled.
module snap_bumps() {
    for (i = [0 : 3])
        translate([0, 0, snap_z - 0.6 + i * 0.15]) linear_extrude(i < 3 ? 0.15 : 0.75) snap_ring((i + 1) / 4);
}

module snap_ring(frac) {
    intersection() {
        difference() {
            offset(-fit_clear + frac * snap_bump) interior2d();
            offset(-fit_clear - 0.5) interior2d();
        }
        union() {
            translate([wall + in_x / 2 - snap_len / 2, -1]) square([snap_len, out_y + 2]);
            translate([-1, wall + in_y / 2 - snap_len / 2]) square([out_x + 2, snap_len]);
        }
    }
}

// ---------- board stand-in, for checking fit in the assembly view ----------
module board_ghost() {
    translate([bx, by, pcb_bot_z]) {
        color("royalblue") difference() {
            cube([pcb_w, pcb_l, pcb_t]);
            for (h = hole_offsets()) translate([h[0], h[1], -1]) cylinder(d = 3.2, h = 5);
        }
        translate([0, 0, pcb_t]) {
            color("deepskyblue") for (x = [5.0, 35.3]) translate([x, 12.8, 0]) cube([28, 32.3, tallest]);
            color("green") {
                translate([relay1_x0, -relay_oh, 0]) cube([relay1_x1 - relay1_x0, 16.5, 17]);
                translate([relay2_x0, -relay_oh, 0]) cube([relay2_x1 - relay2_x0, 16.5, 17]);
                translate([pwr_x0, 77.7, 0]) cube([pwr_x1 - pwr_x0, pcb_l + pwr_oh - 77.7, 11]);
            }
            color("silver") translate([37.4, 58.3, 0]) cube([19.4, 24.7, 3.2]);    // ESP32
            color("black") {
                translate([30.0, 57.0, 0]) cube([5.5, 16, 8.5]);                    // JP1
                translate([59.8, 57.0, 0]) cube([5.6, 16, 8.5]);                    // JP2
                translate([40.0, 50.3, 0]) cube([15.4, 2.6, 8.5]);                  // UART header
                translate([2.4, 60.3, 0]) cube([11.3, 10.8, 4.5]);                  // LM2596
            }
            color("dimgray") translate([15.4, 59.8, 0]) cube([10.9, 11.1, 7]);    // inductor
            color("darkgreen") for (c = [[6.4, 51.4], [23.6, 52.8]])
                translate([c[0], c[1], 0]) cylinder(d = 8, h = 11);
            color("red") translate([24.5, 81.0, 0]) cylinder(d = 1.5, h = 0.6);    // PWR LED
            color("blue") translate([62.1, 81.4, 0]) cylinder(d = 1.5, h = 0.6);   // status LED
            color("white") for (b = [[63.4, 75.9], [34.0, 80.7]])
                translate([b[0] - 1.5, b[1] - 2, 0]) cube([3, 4, 2.5]);            // buttons
        }
    }
}

// ---------- output ----------
if (library_only) {
    // included by another model (controller_box_din.scad); it renders its own parts
} else if (part == "base") {
    base();
} else if (part == "lid") {
    // flipped so the top face prints on the bed; no supports needed
    translate([0, out_y, wall_h + lid_t]) rotate([180, 0, 0]) lid();
} else if (part == "plate") {
    // base and lid on one bed, side by side, lid flipped as above
    base();
    translate([out_x + (ears ? ear_len : 0) + plate_gap, out_y, wall_h + lid_t])
        rotate([180, 0, 0]) lid();
} else if (part == "fit_test") {
    fit_test();
} else {
    color("lightgray") base();
    board_ghost();
    %translate([0, 0, 30]) lid();
}
