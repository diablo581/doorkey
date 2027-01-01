// Side-mount enclosure for the ESP32_Relay_30A_X2_V1.1 door controller board
// (2026-12-09). The board stands on edge, at right angles to the mounting
// wall, instead of lying flat against it.
//
// Why: in the flat box (controller_box.scad) the board sits about 7 mm from
// the wall, and the ESP32's printed antenna works badly that close to block,
// drywall or metal behind it. one door heard its APs at -55 to -62 dBm
// while the APs barely heard it, with repeated failed associations. Here the
// antenna end of the board points up and the antenna side of the board is
// the edge farthest from the wall, about 50-70 mm out.
//
// How it hangs on the wall (see part = "assembly"):
//   - the back wall (-X) is screwed to the wall through an ear at each end;
//   - the board screws to the box's "floor", which is now a side face;
//   - the power terminal and antenna end (+Y) is at the top, the relay
//     terminals at the bottom;
//   - the lid is on the board's component side, so it comes off sideways
//     and leaves every terminal in front of you;
//   - power wires run up the channel between the back wall and the board;
//     the wiring bay is at the top; lever splice connectors mount on the back wall.
//
// Model coordinates are the print orientation, like controller_box.scad:
// the floor the board screws to is on the bed (z = 0), board component side
// up, +Y toward the antenna / power terminal, +X away from the mounting wall.
//
// The board's size, holes, LED/button positions and the board stand-in come
// from controller_box.scad (included below), so a correction there carries
// over here. The flat box itself is unchanged.
//
// Open in OpenSCAD, pick `part` in the Customizer, F6, F7.

include <controller_box.scad>

/* [What to render] */
part = "assembly"; // [assembly, base, lid, plate, fit_test]

/* [Layout] */
back_t = 2.4;        // the wall against the mounting surface
side_floor_t = 2.0;  // the face the board screws to (no wall behind it now)
chan_min = 10;       // least room between the back wall and the board edge, for wires
button_pipes = false; // BOOT/RST pin holes in the lid; off: pull the lid to press them
front_clear = 3;     // board edge to the front (+X) wall
relay_gap = 12;      // relay terminal face to the bottom wall: room to bend wire
top_gap_min = 12;    // least room between the power terminal and the top wall
bay_extra = 0;       // extra height in the top bay
// The wiring bay is at the top, above the power terminal (2026-12-09).
// It sits right above the ESP32 antenna; keep it clear of metal.

/* [Splice connectors, on the back wall] */
// Inline lever splice connectors (30 x 8 x 13 mm, one wire in each end,
// levers on top) clip together side by side. Since 2026-12-16 they mount
// on the inside of the back wall, in the wiring channel just below the
// back-wall wire slot: lying on their backs with the levers toward the
// board, running up and down the box, stacked from the floor toward the
// lid. Two end posts on the back wall grip the ends of the block; each has
// a window the wires go through. A zip tie through two slots in the back
// wall straps the block to the wall; outside, the tie lies in a groove so
// the box still sits flat. The block stays in the base when the lid comes
// off. (Before, the cradle hung from the lid at the top.)
cradle = true;
stack_n = 4;         // connectors in the block
conn_l = 30;         // connector length
conn_w = 8;          // connector width
conn_h = 13;         // connector height (out from the wall)
cradle_clear = 0.1;  // per end: the end posts grip the connector's ends
post_t = 3;          // end post thickness (along the connector)
post_h = 9;          // how far the end posts stand out from the back wall
post_bar = 2;        // outer bar of each post; the wire window is the rest
end_room = 8;        // back-wall slot to the top end of the connectors: room for the wire
conn_y_offset = 0;   // + moves the connectors up, - down
chan_wire_room = 9;  // room in the channel beside the connectors, for wires passing
tie_slots = true;    // two slots through the back wall for a zip tie around the block
tie_w = 4.5;         // slot length, across the tie (fits a 3.6 mm tie)
tie_t = 2;           // slot height, along the tie
strap_t = 1.2;       // room under and over the block for the tie
tie_groove_d = 1.4;  // depth of the groove for the tie on the outside of the back wall

/* [Wire entries] */
// Each one: length (0 = not cut), width, and an offset that moves its centre.
top_slot_l = 22;     // top wall, over the power terminal
top_slot_w = 10;
top_slot_offset = 0; // + moves it away from the mounting wall
bottom_slot_l = 50;  // bottom wall, under the relay terminals
bottom_slot_w = 14;
bottom_slot_offset = 0;
back_slot_l = 30;    // back wall, top end: for wires coming out of the wall
back_slot_w = 14;
back_slot_offset = 0; // - moves it down (0 = as high as it fits inside the top wall)
back_slot_top_gap = 1; // inside top corner to the top of the slot
side_slot_z = 18;    // top and bottom slot centres above the inside floor

/* [Lid screws] */
// One through the front wall low down, one through the bottom wall: both
// reachable on the wall and well away from the antenna at the top.
side_lid_screws = true;
front_screw_y = 5;   // on the board: mm above the board's relay-end edge
bottom_screw_dx = 0; // + moves it away from the mounting wall

/* [Mounting ears] */
s_ear_len = 20;      // past each end; the hole is 11 mm out, room for a 1/4" nut driver
s_ear_t = 5;         // thickness (out from the wall)
s_ear_w = 18;        // width of the rounded end
// ear_screw_d (5.5, 3/16" Tapcon) comes from controller_box.scad

/* [Hidden] */
library_only = true;

// ---------- derived ----------
s_pipes = button_pipes ? pipes : [for (p = pipes) if (p[8]) p];
relay_box = [5.0, 63.3, 45.1];   // relays on the board (board_ghost): x from, x to, top edge y
// The channel is wide enough for the connectors on the back wall plus
// chan_wire_room beside them.
chan_w = cradle ? max(chan_min, conn_h + chan_wire_room) : chan_min;
s_in_x = chan_w + pcb_w + front_clear;
bay_h = top_gap_min + bay_extra;
s_in_y = relay_gap + relay_oh + pcb_l + pwr_oh + bay_h;
s_out_x = back_t + s_in_x + wall;
s_out_y = s_in_y + 2 * wall;
s_bx = back_t + chan_w;                               // board origin
s_by = wall + relay_gap + relay_oh;
s_pcb_bot_z = side_floor_t + standoff_h;
s_pcb_top_z = s_pcb_bot_z + pcb_t;
s_h = s_pcb_top_z + tallest + headroom;              // base height
s_lip_z0 = s_h - lip_h;
s_snap_z = s_h - lip_h / 2;
s_ear_hole_y = s_ear_len - 9;                        // from the end of the box
// Back-wall wire slot: its top end just below the inside of the top wall,
// running down the wiring channel. It used to be centred on the top bay;
// once the bay shrank to 12 mm (2026-12-09) the 30 mm slot ran into the
// top wall (2026-12-16).
back_slot_cy = wall + s_in_y - corner_r - back_slot_top_gap - back_slot_l / 2
               + min(0, back_slot_offset);
// Splice connectors on the back wall: x from the wall face, y along the
// box (c_y1 = top end), z stacked up from the floor with room for the tie.
c_x0 = back_t;
c_y1 = (back_slot_l > 0 ? back_slot_cy - back_slot_l / 2 : wall + s_in_y - bay_h)
       - end_room + conn_y_offset;
c_y0 = c_y1 - conn_l;
c_z0 = side_floor_t + strap_t + 0.2;
c_z1 = c_z0 + stack_n * conn_w;
tie_y = (c_y0 + c_y1) / 2;

// ESP32 module on the board (from board_ghost): x 37.4..56.8, top at y 83
echo(str("Side-mount box: ", s_out_x, " mm out from the wall x ", s_out_y,
         " mm tall x ", s_h + lid_t, " mm wide; ", s_out_y + 2 * s_ear_len, " mm tall with ears"));
echo(str("ESP32 module: ", s_bx + 37.4, "..", s_bx + 56.8,
         " mm out from the wall (flat box: about ", floor_t + standoff_h, " mm)"));

if (cradle) {
    echo(str("Splice connectors on the back wall: y ", c_y0, "..", c_y1, " (box ", s_out_y,
             " tall), z ", c_z0, "..", c_z1, ", out to x ", c_x0 + conn_h, "; channel ", chan_w,
             " mm; top bay ", bay_h, " mm"));
    if (c_z1 + strap_t > s_lip_z0 - 0.1)
        echo("WARNING: the connector block reaches the lid lip; lower stack_n");
    if (c_y0 - cradle_clear - post_t < wall)
        echo("WARNING: the connector block runs into the bottom wall; raise conn_y_offset");
}

// ---------- 2D helpers ----------
module s_interior2d() { translate([back_t, wall]) rrect(s_in_x, s_in_y, corner_r); }
module s_outer2d() { rrect(s_out_x, s_out_y, corner_r + wall); }

// [outer-face point x, y, rotation about Z that turns +X into the wall's outward normal]
function s_lid_screw_points() = [
    [s_out_x, s_by + front_screw_y, 0],                      // front wall
    [s_bx + pcb_w / 2 + bottom_screw_dx, 0, -90],            // bottom wall
];

// ---------- base ----------
module side_base() {
    difference() {
        union() {
            linear_extrude(s_h) s_outer2d();
            side_ears();
        }
        translate([0, 0, side_floor_t]) linear_extrude(s_h) s_interior2d();
        // lead-in chamfer on the inside top edge
        hull() {
            translate([0, 0, s_h - 0.8]) linear_extrude(eps) s_interior2d();
            translate([0, 0, s_h]) linear_extrude(eps) offset(0.8) s_interior2d();
        }
        if (snap)
            translate([0, 0, s_snap_z - 0.8]) linear_extrude(1.6)
                offset(snap_bump - fit_clear + 0.1) s_interior2d();
        if (side_lid_screws)
            for (sp = s_lid_screw_points())
                translate([sp[0], sp[1], s_snap_z]) rotate([0, 0, sp[2]])
                    translate([1, 0, 0]) rotate([0, -90, 0]) cylinder(d = lid_screw_clear_d, h = wall + 2);
        side_openings();
        if (cradle && tie_slots) wall_tie_cuts();
        // pry notches: middle of the front wall, and the bottom wall near the back
        translate([s_out_x - wall - 1, s_out_y / 2 - 6, s_h - 1.5]) cube([wall + 2, 12, 2]);
        translate([back_t + 6, -1, s_h - 1.5]) cube([12, wall + 2, 2]);
    }
    side_standoffs(side_floor_t);
    if (cradle) wall_cradle();
}

// Two end posts on the back wall grip the ends of the connector block. Each
// is a frame: a bar standing post_h out from the wall, joined to the wall
// under and over the block, with a window between for the wires.
module wall_cradle() {
    for (y = [c_y0 - cradle_clear - post_t, c_y1 + cradle_clear])
        translate([back_t - eps, y, side_floor_t - eps]) difference() {
            cube([post_h + eps, post_t, c_z1 + strap_t - side_floor_t + eps]);
            translate([-1, -1, c_z0 - side_floor_t + eps])
                cube([post_h - post_bar + 1, post_t + 2, c_z1 - c_z0]);
        }
}

// Zip-tie slots through the back wall, under and over the block, joined by
// a groove on the outside so the box sits flat.
module wall_tie_cuts() {
    zl = side_floor_t - 0.4;
    zh = c_z1;
    for (z = [zl, zh])
        translate([-1, tie_y - tie_w / 2, z]) cube([back_t + 2, tie_w, tie_t]);
    translate([-1, tie_y - tie_w / 2, zl]) cube([1 + tie_groove_d, tie_w, zh + tie_t - zl]);
}

// stand-ins for the connectors, for the assembly view and clash checks
module splice_ghosts() {
    for (i = [0 : stack_n - 1])
        color("orange", 0.8)
            translate([c_x0, c_y0, c_z0 + i * conn_w]) cube([conn_h, conn_l, conn_w]);
}

module side_standoffs(z0) {
    for (h = hole_offsets())
        translate([s_bx + h[0], s_by + h[1], z0 - eps]) difference() {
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

module side_openings() {
    zc = side_floor_t + side_slot_z;
    if (top_slot_l > 0) {
        cx = s_bx + (pwr_x0 + pwr_x1) / 2 + top_slot_offset;
        y_slot(cx - top_slot_l / 2, cx + top_slot_l / 2, zc, top_slot_w, s_out_y - wall);
    }
    if (bottom_slot_l > 0) {
        cx = s_bx + (relay1_x0 + relay2_x1) / 2 + bottom_slot_offset;
        y_slot(cx - bottom_slot_l / 2, cx + bottom_slot_l / 2, zc, bottom_slot_w, 0);
    }
    if (back_slot_l > 0) {
        cy = back_slot_cy;
        translate([-1, 0, s_h / 2]) rotate([0, 90, 0]) hull() for (s = [-1, 1])
            translate([0, cy + s * (back_slot_l - back_slot_w) / 2, 0])
                cylinder(d = back_slot_w, h = back_t + 2);
    }
}

// An ear at each end, in the plane of the back wall, full box height.
// Screws go straight into the wall (along X).
module side_ears() {
    for (end = [0, 1]) {
        y0 = end == 0 ? 0 : s_out_y;
        dir = end == 0 ? -1 : 1;
        translate([0, y0, 0]) mirror([0, end == 0 ? 1 : 0, 0])
            difference() {
                hull() {
                    translate([0, -(corner_r + wall), 0]) cube([s_ear_t, corner_r + wall, s_h]);
                    translate([0, s_ear_len - s_ear_w / 2, s_h / 2]) rotate([0, 90, 0])
                        cylinder(d = min(s_ear_w, s_h), h = s_ear_t);
                    translate([0, 0, 0]) cube([s_ear_t, s_ear_len - s_ear_w / 2, s_h]);
                }
                hull() for (dy = [-1.5, 1.5])
                    translate([-1, s_ear_hole_y + dy, s_h / 2]) rotate([0, 90, 0])
                        cylinder(d = ear_screw_d, h = s_ear_t + 2);
            }
    }
}

// ---------- lid (modelled in its assembled position) ----------
module side_lid() {
    difference() {
        union() {
            translate([0, 0, s_h]) linear_extrude(lid_t) s_outer2d();
            translate([0, 0, s_lip_z0]) linear_extrude(lip_h + eps) difference() {
                offset(-fit_clear) s_interior2d();
                offset(-fit_clear - lip_t) s_interior2d();
            }
            if (snap) side_snap_bumps();
            if (side_lid_screws)
                for (sp = s_lid_screw_points())
                    translate([sp[0], sp[1], 0]) rotate([0, 0, sp[2]])
                        translate([-(wall + fit_clear + lip_t) - lid_boss_d, -lid_boss_w / 2, s_lip_z0])
                            cube([lid_boss_d + 0.5, lid_boss_w, lip_h + eps]);
            for (p = s_pipes) {
                z0 = s_pcb_top_z + p[4];
                translate([s_bx + p[0], s_by + p[1], z0]) cylinder(d = p[3], h = s_h - z0 + eps);
                if (tube_cone_h > 0)
                    translate([s_bx + p[0], s_by + p[1], s_h - min(tube_cone_h, s_h - z0)])
                        cylinder(d1 = p[3], d2 = p[3] + 2 * tube_cone_w,
                                 h = min(tube_cone_h, s_h - z0) + eps);
            }
        }
        if (side_lid_screws)
            for (sp = s_lid_screw_points())   // pilot hole, stops 1 mm short of the boss's inner face
                translate([sp[0], sp[1], s_snap_z]) rotate([0, 0, sp[2]])
                    translate([1, 0, 0]) rotate([0, -90, 0])
                        cylinder(d = self_tap_d, h = wall + fit_clear + lip_t + lid_boss_d);
        for (p = s_pipes) {
            top = (p[8] && led_skin > 0) ? s_h + lid_t - led_skin : s_h + lid_t + 1;
            z0 = s_pcb_top_z + p[4] - 1;
            translate([s_bx + p[0], s_by + p[1], z0]) cylinder(d = p[2], h = top - z0);
        }
        if (labels)
            for (p = s_pipes)
                translate([s_bx + p[0] + p[6], s_by + p[1] + p[7], s_h + lid_t - label_depth])
                    linear_extrude(label_depth + 1)
                        text(p[5], size = label_size, halign = "center", valign = "center",
                             font = "Liberation Sans:style=Bold");
    }
}

module side_snap_bumps() {
    for (i = [0 : 3])
        translate([0, 0, s_snap_z - 0.6 + i * 0.15]) linear_extrude(i < 3 ? 0.15 : 0.75)
            side_snap_ring((i + 1) / 4);
}

module side_snap_ring(frac) {
    intersection() {
        difference() {
            offset(-fit_clear + frac * snap_bump) s_interior2d();
            offset(-fit_clear - 0.5) s_interior2d();
        }
        union() {
            translate([back_t + s_in_x / 2 - snap_len / 2, -1]) square([snap_len, s_out_y + 2]);
            translate([-1, wall + s_in_y / 2 - snap_len / 2]) square([s_out_x + 2, snap_len]);
        }
    }
}

// ---------- fit test: outline, standoffs and board frame only ----------
module side_fit_test() {
    linear_extrude(ft_floor) union() {
        difference() { s_outer2d(); offset(-ft_bar_w) s_interior2d(); }
        difference() {
            translate([s_bx - ft_bar_w / 2, s_by - ft_bar_w / 2])
                square([pcb_w + ft_bar_w, pcb_l + ft_bar_w]);
            translate([s_bx + ft_bar_w / 2, s_by + ft_bar_w / 2])
                square([pcb_w - ft_bar_w, pcb_l - ft_bar_w]);
        }
        translate([0, s_by + pcb_l / 2 - ft_bar_w / 2]) square([s_out_x, ft_bar_w]);
        translate([s_bx + pcb_w / 2 - ft_bar_w / 2, 0]) square([ft_bar_w, s_out_y]);
    }
    linear_extrude(ft_wall_h) difference() { s_outer2d(); s_interior2d(); }
    side_standoffs(ft_floor);
}

// board_ghost() draws at the flat box's board position; move it here
module side_board() {
    translate([s_bx - bx, s_by - by, s_pcb_bot_z - pcb_bot_z]) board_ghost();
}

// ---------- output ----------
if (part == "base") {
    side_base();
} else if (part == "lid") {
    // flipped so the top face prints on the bed; no supports needed
    translate([0, s_out_y, s_h + lid_t]) rotate([180, 0, 0]) side_lid();
} else if (part == "plate") {
    side_base();
    translate([s_out_x + 10, s_out_y, s_h + lid_t]) rotate([180, 0, 0]) side_lid();
} else if (part == "fit_test") {
    side_fit_test();
} else if (part == "clash_base") {          // checks: should render empty
    intersection() { side_base(); side_board(); }
} else if (part == "clash_cradle") {
    intersection() { union() { side_base(); side_board(); } splice_ghosts(); }
} else if (part == "clash_lid") {
    intersection() { side_lid(); union() { side_board(); if (cradle) splice_ghosts(); } }
} else if (part == "clash_fit") {           // lid in place vs base: should be empty except the snap bumps
    intersection() { side_lid(); side_base(); }

} else {
    // as mounted: back wall on the wall (x = 0 plane), antenna end up
    rotate([90, 0, 0]) {
        color("lightgray") side_base();
        side_board();
        if (cradle) splice_ghosts();
        %translate([0, 0, 25]) side_lid();
    }
    color("tan", 0.25) translate([-6, -s_h - 40, -s_ear_len - 20]) cube([6, s_h + 80, s_out_y + 2 * s_ear_len + 40]);
}
