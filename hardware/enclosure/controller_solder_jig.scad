// Soldering jig for the ESP32_Relay_30A_X2_V1.1 board, for a VESA monitor
// arm (2026-12-09). The board screws into an open frame that pivots on two
// M5 bolts between two uprights on a VESA plate, so you can fit header pins
// from the top, flip the board over and solder from underneath. Tightening
// the bolts clamps the frame at any angle.
//
// Parts (pick `part` in the Customizer, F6, F7):
//   base  - VESA plate with the two uprights; prints flat, uprights up
//   frame - the pivoting board frame; prints flat
//   assembly - both, with the board stand-in; `tilt` turns the frame
//
// Hardware:
//   4 x M4 screws (length = arm plate + 8 mm) and 4 M4 nuts, VESA 75 or 100;
//     the nuts drop into hex pockets on the front of the plate
//   2 x M5 x 20-25 bolts (a thumb screw or wing bolt is nicer) and 2 M5 nuts;
//     each nut drops into the slot in a frame trunnion
//   4 x M3 x 8 self-tapping screws for the board (the same as the box)
//
// The board's size and holes come from controller_box.scad.

include <controller_box.scad>

/* [What to render] */
part = "assembly"; // [assembly, base, frame, plate]
tilt = 0;           // assembly view: frame rotation, degrees

/* [Frame] */
frame_t = 4;        // frame thickness
ring_w = 6;         // width of the ring around the board
win_gap = 2;        // board edge to the inside of the ring, for soldering edge pins
spacer_h = 4;       // standoff height: clears the pins on the board's underside
spacer_od = 7;
// standoff pilot holes use self_tap_d from controller_box.scad

/* [Pivot] */
boss_l = 12;        // trunnion length along the pivot
boss_r = 9;         // trunnion radius
m5_clear = 5.4;
m5_nut_af = 8.2;    // M5 nut across flats, plus print clearance
m5_nut_t = 4.4;
side_play = 0.3;    // gap between a trunnion and its upright
swing_clear = 4;    // extra room between the swinging board and the plate

/* [Base] */
base_t = 5;
up_t = 7;           // upright thickness (along the pivot)
up_w = 22;          // upright width
vesa = [75, 100];   // VESA hole squares to drill; [75] or [100] for just one
m4_clear = 4.5;
m4_nut_af = 7.2;
m4_nut_t = 3.4;

/* [Hidden] */
library_only = true;

// ---------- derived ----------
m = win_gap + ring_w;
fx0 = -m; fx1 = pcb_w + m;          // frame outline, board coordinates
fy0 = -m; fy1 = pcb_l + m;
pcb_z = frame_t + spacer_h;         // board underside above the frame bottom
ax_x = pcb_w / 2;                   // pivot line, along Y
ax_z = pcb_z + pcb_t / 2;           // through the middle of the board
// farthest point from the pivot when the frame turns
swing_r = max(
    norm([fx1 - ax_x, ax_z]),                               // frame corners
    norm([pcb_w / 2, pcb_t / 2 + tallest]),                 // relay tops at the board edge
    norm([pcb_w / 2 + 1, pcb_t / 2 + 17]));                 // relay terminals
ax_h = base_t + swing_r + swing_clear;                      // pivot above the base bottom
in_span = (fy1 + boss_l) - (fy0 - boss_l) + 2 * side_play;  // between the uprights
base_y = in_span + 2 * up_t;
base_x = max(max(vesa) + 16, 2 * swing_r + 4);

echo(str("Solder jig: base ", base_x, " x ", base_y, " mm, pivot ", ax_h - base_t,
         " mm above the plate, swing radius ", swing_r, " mm"));

// ---------- frame ----------
module frame() {
    difference() {
        union() {
            linear_extrude(frame_t) difference() {
                translate([fx0, fy0]) offset(3) offset(-3) square([fx1 - fx0, fy1 - fy0]);
                translate([-win_gap, -win_gap]) square([pcb_w + 2 * win_gap, pcb_l + 2 * win_gap]);
            }
            // a tab from each corner of the ring in to the board hole
            for (h = hole_offsets())
                linear_extrude(frame_t) hull() {
                    translate(h) circle(d = spacer_od + 3);
                    translate([h[0] < pcb_w / 2 ? fx0 + 1 : fx1 - 1, h[1] < pcb_l / 2 ? fy0 + 1 : fy1 - 1])
                        circle(d = 2);
                }
            for (h = hole_offsets())
                translate([h[0], h[1], frame_t - eps]) cylinder(d = spacer_od, h = spacer_h + eps);
            trunnions();
        }
        for (h = hole_offsets())
            translate([h[0], h[1], 0.8]) cylinder(d = self_tap_d, h = pcb_z);
        // pivot holes and nut slots
        for (s = [0, 1]) {
            y0 = s == 0 ? fy0 - boss_l : fy1;
            translate([ax_x, y0 - 1, ax_z]) rotate([-90, 0, 0]) cylinder(d = m5_clear, h = boss_l + 2);
            // nut slot from the top, in the middle of the trunnion
            translate([ax_x, y0 + boss_l / 2, ax_z]) rotate([90, 0, 0])
                linear_extrude(m5_nut_t, center = true) hull() {
                    rotate(30) circle(d = m5_nut_af / cos(30), $fn = 6);
                    translate([0, boss_r + 2]) rotate(30) circle(d = m5_nut_af / cos(30), $fn = 6);
                }
        }
    }
}

module trunnions() {
    for (s = [0, 1]) {
        y0 = s == 0 ? fy0 - boss_l : fy1 - eps;
        translate([0, y0, 0]) hull() {
            translate([ax_x, 0, ax_z]) rotate([-90, 0, 0]) cylinder(r = boss_r, h = boss_l + eps);
            translate([ax_x - boss_r, 0, 0]) cube([2 * boss_r, boss_l + eps, eps]);
        }
    }
}

// ---------- base ----------
module base() {
    difference() {
        union() {
            translate([-base_x / 2, -base_y / 2, 0]) linear_extrude(base_t)
                offset(4) offset(-4) square([base_x, base_y]);
            for (s = [-1, 1]) upright(s);
        }
        // VESA holes: screws come in from the arm side, nuts sit in pockets on the front
        for (v = vesa, sx = [-1, 1], sy = [-1, 1])
            translate([sx * v / 2, sy * v / 2, -1]) {
                cylinder(d = m4_clear, h = base_t + 2);
                translate([0, 0, base_t + 1 - m4_nut_t]) cylinder(d = m4_nut_af / cos(30), h = m4_nut_t + 1, $fn = 6);
            }
    }
}

module upright(s) {
    y_in = s * in_span / 2;               // inner face
    y0 = s > 0 ? y_in : y_in - up_t;
    difference() {
        hull() {
            translate([-up_w / 2, y0, 0]) cube([up_w, up_t, base_t]);
            translate([0, y0, ax_h]) rotate([-90, 0, 0]) cylinder(d = up_w, h = up_t);
        }
        translate([0, y0 - 1, ax_h]) rotate([-90, 0, 0]) cylinder(d = m5_clear, h = up_t + 2);
    }
    // gusset on the outside so the upright doesn't flex when the bolt is tightened
    translate([0, s > 0 ? y0 + up_t - eps : y0 + eps, 0]) rotate([0, 0, s > 0 ? 0 : 180])
        rotate([90, 0, 90]) linear_extrude(4, center = true)
            polygon([[0, 0], [0, ax_h * 0.6], [up_t + 4, 0]]);
}

// frame in its place on the base: pivot centred over the plate, turned by `tilt`
module frame_placed(a) {
    translate([0, 0, ax_h]) rotate([0, a, 0]) translate([-ax_x, -pcb_l / 2, -ax_z]) children();
}

// ---------- output ----------
if (part == "base") {
    base();
} else if (part == "frame") {
    frame();
} else if (part == "plate") {           // both on one bed
    base();
    translate([base_x / 2 + 10 - fx0, -pcb_l / 2, 0]) frame();
} else if (part == "clash_board") {     // should render empty
    intersection() { frame(); translate([-bx, -by, pcb_z - pcb_bot_z]) board_ghost(); }
} else if (part == "clash_swing") {     // should render empty at every tilt
    intersection() {
        base();
        frame_placed(tilt) { frame(); translate([-bx, -by, pcb_z - pcb_bot_z]) board_ghost(); }
    }
} else {
    color("lightgray") base();
    frame_placed(tilt) {
        color("silver") frame();
        translate([-bx, -by, pcb_z - pcb_bot_z]) board_ghost();
    }
}
