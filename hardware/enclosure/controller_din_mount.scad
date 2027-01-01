// DIN-rail mounting plate for the ESP32_Relay_30A_X2_V1.1 door controller
// board (TS35 top-hat rail). No box: the board screws onto standoffs on a
// flat plate, and the plate clips onto the rail.
//
// The board outline, hole spacing and the board stand-in for the assembly
// view come from controller_box.scad (included below), so a correction to
// the board dimensions there carries over here.
//
// The rail runs along X, across the board's 68 mm width, so the board hangs
// with its long side vertical: power terminal at the top, relay terminals at
// the bottom.
//
// Beside the board is a wiring strip with wire loops, where the box had its
// wiring bay: two loops where the box's side-wall slot was and one at the
// power end, where the bay's end slot was. Wires (or a zip tie) run through
// them lengthwise.
//
// Mounting: hook the fixed lip (power end, top) over the rail's upper
// flange, then press the bottom onto the rail. The latch's ramp pushes it
// down and it snaps over the lower flange. To remove: flat screwdriver in the
// slot in the latch tab, lever it down about 2 mm, tilt the plate off.
//
// Open in OpenSCAD, pick `part` in the Customizer, F6, F7.

include <controller_box.scad>

/* [What to render] */
part = "assembly"; // [assembly, mount]

/* [Plate] */
plate_t = 2.5;       // bridges the 35.6 mm rail groove
margin = 3;          // plate past the board edge
plate_r = 3;         // corner radius
// standoff_h, standoff_od, screw_mode, self_tap_d, insert_d, insert_depth and hole_chamfer
// come from controller_box.scad and can be overridden here.

/* [Wiring strip] */
strip = true;
strip_w = 14;        // strip beside the board for the loops
strip_side = "right"; // [right, left]
loop_in_w = 8;       // opening width
loop_in_h = 6;       // opening height above the plate
loop_len = 5;        // length along the wire
loop_wall = 1.6;
// loop positions along the plate's length, from the relay end (mm).
// Defaults: the two ends of the box's 50 mm side slot, and the power end.
loop_y = [26.5, 62.5, 82];

/* [Rail foot] */
rail_w = 35;         // TS35
rail_flange_t = 1.0; // 1.0 for TS35x7.5 (TS35x15 is 1.5: raise rail_slot_h to 1.9)
rail_depth = 7.5;    // TS35x7.5: rail height off the panel
rail_clear = 0.3;    // per side, between the rail edge and the groove wall
rail_slot_h = 1.4;   // gap the flange sits in: flange + 0.4 play
foot_t = 4.5;        // foot thickness behind the rail's front face (< rail_depth)
hook_depth = 1.8;    // how far each lip reaches behind a flange
rail_y = 0;          // move the rail along the plate's length; 0 = centred

/* [Latch] */
latch_w = 16;        // slider width (X)
latch_tab = 6;       // how far the tab sticks out past the plate end
latch_clear = 0.5;   // gap around the slider
latch_gap = 0.6;     // slider top to underside of plate (3 layers at 0.2)
spring_len = 18;     // each spring beam, from the slider to its anchor
spring_t = 1.2;      // spring beam thickness (3 lines at 0.4 mm)
spring_travel = 2.6; // room behind the springs; also the travel stop
spring_from_groove = 5; // groove wall to spring centre

/* [Hidden] */
library_only = true;

// ---------- derived ----------
sw = strip ? strip_w : 0;
pw = pcb_w + 2 * margin + sw;       // along the rail
pl = pcb_l + 2 * margin;
top = foot_t + plate_t;             // plate top surface
mx = margin + (strip_side == "left" ? sw : 0);  // board origin
my = margin;
strip_cx = strip_side == "left" ? sw / 2 : pcb_w + 2 * margin + sw / 2;
rc = pl / 2 + rail_y;               // rail centre line, along Y
groove_w = rail_w + 2 * rail_clear;
g0 = rc - groove_w / 2;             // groove wall, latch side (-Y)
g1 = rc + groove_w / 2;             // groove wall, fixed-hook side (+Y)
hook_h = foot_t - rail_slot_h;
cx = pw / 2;
yb = g0 - spring_from_groove;       // spring beam centre
latch_top = foot_t - latch_gap;
loop_ow = loop_in_w + 2 * loop_wall;

assert(foot_t < rail_depth - 1, "foot_t must clear the panel behind the rail");
assert(hook_depth + 0.2 < spring_travel, "spring_travel too small to release the latch");
assert(cx - latch_w / 2 - spring_len > 3, "springs run past the plate sides");
assert(yb - spring_t / 2 - spring_travel > 4, "rail is too close to the relay end");
assert(g1 < pl - 4, "rail is too close to the power end");
assert(!strip || loop_ow <= strip_w, "loops are wider than the wiring strip");

echo(str("DIN mount: ", pw, " mm along the rail x ", pl, " mm, board top ",
         top + standoff_h + pcb_t + tallest, " mm off the rail face"));

module plate2d() { offset(plate_r) offset(-plate_r) square([pw, pl]); }

// lip profile in the YZ plane, extruded along X. `dir` = +1 for the fixed
// hook (wall at g1, lip reaching toward -Y), -1 for the latch. The ramp is on
// the side the rail comes from (z = 0), so the rail pushes the latch aside.
module rail_lip(wall_y, dir, x0, len) {
    tip = wall_y - dir * (rail_clear + hook_depth);
    ramp = min(hook_depth, hook_h - 0.6);
    translate([x0, 0, 0]) rotate([90, 0, 90]) linear_extrude(len)
        polygon([
            [wall_y + dir * eps, 0],
            [tip + dir * ramp, 0],
            [tip, ramp],
            [tip, hook_h],
            [wall_y + dir * eps, hook_h],
        ]);
}

module plate() {
    difference() {
        linear_extrude(top) plate2d();
        // rail groove, open at both ends; its ceiling is the plate
        translate([-1, g0, -1]) cube([pw + 2, groove_w, foot_t + 1]);
        // slider channel, from the groove out through the relay end
        translate([cx - latch_w / 2 - latch_clear, -1, -1])
            cube([latch_w + 2 * latch_clear, g0 + 2, foot_t + 1]);
        // room for the springs to bend
        translate([cx - latch_w / 2 - spring_len, yb - spring_t / 2 - spring_travel, -1])
            cube([latch_w + 2 * spring_len, spring_t + spring_travel + latch_clear, foot_t + 1]);
    }
    rail_lip(g1, 1, 0, pw);   // fixed hook, full width
}

module latch() {
    difference() {
        union() {
            translate([cx - latch_w / 2, -latch_tab, 0])
                cube([latch_w, g0 + latch_tab, latch_top]);
            // spring beams; their outer ends fuse into the plate
            translate([cx - latch_w / 2 - spring_len - eps, yb - spring_t / 2, 0])
                cube([latch_w + 2 * spring_len + 2 * eps, spring_t, latch_top]);
        }
        // screwdriver slot in the tab
        translate([cx - 3, -latch_tab + 1.5, -1]) cube([6, 2.5, latch_top + 2]);
    }
    rail_lip(g0, -1, cx - latch_w / 2, latch_w);
}

module mount_standoffs() {
    for (h = hole_offsets())
        translate([mx + h[0], my + h[1], top - eps]) difference() {
            union() {
                cylinder(d = standoff_od, h = standoff_h + eps);
                cylinder(d1 = standoff_od + 3, d2 = standoff_od, h = 2);
            }
            if (screw_mode == "heat_insert")
                translate([0, 0, standoff_h - insert_depth])
                    cylinder(d = insert_d, h = insert_depth + 1);
            else
                translate([0, 0, -1.5]) cylinder(d = self_tap_d, h = standoff_h + 2);
            standoff_lead_in();
        }
}

// an arch standing on the plate; the wire runs through it along Y
module wire_loop(y) {
    translate([strip_cx - loop_ow / 2, y - loop_len / 2, top - eps]) difference() {
        cube([loop_ow, loop_len, loop_in_h + loop_wall + eps]);
        translate([loop_wall, -1, -1]) cube([loop_in_w, loop_len + 2, loop_in_h + 1]);
    }
}

module din_mount() {
    plate();
    latch();
    mount_standoffs();
    if (strip) for (y = loop_y) wire_loop(y);
}

module rail_ghost() {
    // TS35x7.5, front face of the flanges at z = foot_t
    z0 = foot_t - rail_depth;
    color("silver") translate([-15, 0, 0]) rotate([90, 0, 90]) linear_extrude(pw + 30)
        polygon([
            [rc - 17.5, foot_t], [rc - 12.5, foot_t], [rc - 12.5, z0 + 1],
            [rc + 12.5, z0 + 1], [rc + 12.5, foot_t], [rc + 17.5, foot_t],
            [rc + 17.5, foot_t - rail_flange_t], [rc + 13.5, foot_t - rail_flange_t],
            [rc + 13.5, z0], [rc - 13.5, z0], [rc - 13.5, foot_t - rail_flange_t],
            [rc - 17.5, foot_t - rail_flange_t],
        ]);
}

// ---------- output ----------
if (part == "mount") {
    din_mount();
} else {
    color("lightgray") din_mount();
    // board_ghost() draws at the box's board position; move it onto the plate
    translate([mx - bx, my - by, top + standoff_h - pcb_bot_z]) board_ghost();
    rail_ghost();
}
