# Controller board

The board this project was built and tested on, silkscreened
`ESP32_Relay_30A_X2_V1.1` on the back. It has an ESP32-32E module, two
Songle SLA-05VDC 30 A relays, and a 7–28 V DC input. The pin table and the
wiring notes are in the main README's "Hardware" section.

## Front

![Board front](board_front.jpg)

The component side. Power comes in on the green 3-pin terminal at the top
right (7–28V, GND, 5V), and the relay outputs (NO/COM/NC for each relay)
are on the two terminal blocks on the left. JP1 is the header beside the
ESP32 module, and JP2 is the one in the bottom corner beside the BOOT
button. The PWR LED (red) and the status LED (blue, labelled LED) are
lit here.

## Back

![Board back](board_back.jpg)

The JP1 and JP2 pin names are printed **only on this side**. Because the
board is flipped, the columns read mirror-image compared with the front.
This is how the 2026-10-07 pin diagram was worked out. Seen from the
front, the headers are:

| Header | Top row (left to right) | Bottom row (left to right) |
|---|---|---|
| JP1 | G12, G27, G25, G32, G34, G36 | G13, G14, G26, G33, G35, G39 |
| JP2 | G2, G4, G17, G18, G21, G23 | G15, G0, G16, G5, G19, G22 |

## Manufacturer drawing

![Board drawing](board_drawing.png)

The seller's dimensioned drawing: a 68 × 83 mm board with mounting holes
62 × 77.2 mm apart. The enclosure in `../enclosure` is sized from it.
Note the drawing is rotated from the photos: here the power terminal is at
the top left and the relay terminals are along the bottom.
