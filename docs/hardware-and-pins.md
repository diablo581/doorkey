# Hardware and pins

Board: `ESP32_Relay_30A_X2_V1.1`, two 30 A relays, 7–28 V DC in. Photos, header layout and
drawing: [`hardware/board/`](../hardware/board/README.md). Enclosures and DIN mount:
[`hardware/enclosure/`](../hardware/enclosure/README.md).

**Don't trust a pinout from another board**, even one with nearly the same name. Community
pinouts for a similar 10 A board were wrong here on almost every pin. Pins below marked
"confirmed" were found on this board with real swipes and relay clicks.

| Signal | Pin | Header | Set where | State |
|---|---|---|---|---|
| Relay 1 (the door) | G12 | JP1 | Settings → Firmware | confirmed |
| Relay 2 | G13 | JP1 | not used by the firmware | clicks; unused |
| Wiegand D0 (green wire) | G26 | JP1 | Settings → Firmware | confirmed |
| Wiegand D1 (white wire) | G27 | JP1 | Settings → Firmware | confirmed |
| Reader LED green (orange wire) | G32 | JP1 | `main.cpp` define | not recorded as confirmed |
| Reader LED red (brown wire) | G33 | JP1 | `main.cpp` define | not recorded as confirmed |
| Door sensor | G25 | JP1 | `main.cpp` define | confirmed on a bench ESP32, not on this board |
| Status LED | G5 | JP2 | `main.cpp` define | confirmed; lit when the pin is LOW |
| Unclaim button | G0 (BOOT) | JP2 | fixed | confirmed |

- The JP1 and JP2 labels are printed **only on the back**, so they read mirrored. The pin
  diagram in Settings → Firmware → Advanced shows the front view. Work from it or from
  `hardware/board/README.md`.
- Live pin values are in the `FirmwareSettings` database row. Changing a default in code or
  in `config.h.example` changes nothing on an existing install.
- G6–G11 belong to the flash chip and G34–G39 can't be outputs. The backend refuses them
  where they can't work.
- G12 selects the flash voltage at reset, so it is normally a pin to avoid. Here it is
  soldered to relay 1. A reset during an unlock pulse could misread it; accepted as unlikely.
- A second door per board isn't supported yet. Pins planned for it, all on JP2: D0 G16, D1
  G17, green G18, red G19, sensor G23.

## Before wiring a real lock

`RELAY_ACTIVE_HIGH` decides which relay state means unlocked. **Check on the bench that the
lock is secure when the controller is idle and when it has no power.** If it is backwards the
door stands unlocked.

## Wiegand readers

- Format: 26-bit HID Prox (H10301): 8-bit facility code, 16-bit card number, two parity bits.
  The decode was checked against an existing Net2 database. Net2 stores only the card number,
  so migrated badges are entered as bare numbers.
- To support another bit length, extend `decode()` in `wiegand.h`.
- `available()` is true for any finished frame. Check `lastDecodeOk` before using the number.
- A keypad sends each key as its own 4-bit frame (`0xA` = `*`, `0xB` = `#`). The frame is
  decoded as a key, not a card.
- Swapped D0/D1 wires invert every bit. The firmware recognises this and says so on the Events
  tab. Noise on one wire is reported too; check grounds and the cable.

## OSDP readers (HID Signo)

Pick "OSDP / RS-485" as the reader when claiming. Same firmware image.

- Needs a MAX3485 module on the same pads: RX = G26, TX = G27, EN = G32. **The module labels
  RXD and TXD from its own side, so ESP32 TX goes to RXD.**
- The module needs 3.3 V. The board has no 3.3 V pin, and 5 V would damage the ESP32. See the
  wiring tables in [`firmware/osdp_probe/README.md`](../firmware/osdp_probe/README.md).
- The Signo runs on 12 V, not the 24 V a ProxPro takes.
- Baud rate and address are found automatically and remembered.
- The reader must be in OSDP mode. Only 26-bit Prox cards are accepted; other formats are
  logged to serial.
- The bus is clear text. Secure Channel isn't implemented.
- The LEDs are driven by commands on the bus.

`firmware/osdp_probe/` is a separate bench sketch for testing a reader. It replaces the door
firmware, so use a bench board.

## Reader LEDs

Red = idle. Green = unlocked or held open. Two blinks = denied. Flashing red = lockdown.

- A ProxPro lights an LED when its wire is pulled to ground, and its supply is 12 or 24 V.
  **Don't connect LED wires straight to an ESP32 pin**; use a transistor or an open-drain output.
- The firmware drives the pin HIGH for "on" (`READER_LED_ACTIVE_HIGH`). That is right through an
  NPN transistor, which inverts. With wiring that doesn't invert, the colours come out swapped.
- `READER_LED_ACTIVE_HIGH` can't be set in the GUI, and firmware-builder overwrites `config.h`. It
  can only be changed in `main.cpp`, for every board at once.
- ProxPro DIP switches: 1-1 ON for Wiegand, 1-5 ON to control the two LEDs separately.
- By default a ProxPro pulls D0 and D1 up to 5 V (DIP 1-6 and 1-7). ESP32 pins are 3.3 V, so check
  the level first or set the outputs to open collector.

## Flash layout

`firmware/partitions.csv`: two app slots of 1.625 MB, 640 KB for files, 64 KB for crash dumps.
It changes only with a full USB reflash. Keep the bootloader, partition table, boot data and
first app at their standard offsets (0x1000, 0x8000, 0xE000, 0x10000); firmware-builder writes
the image with those.

## Antenna placement

A board lying flat against a wall puts its antenna about 7 mm from the masonry. In one case the
board heard its APs well but they barely heard it. The side-mount enclosure stands the board away
from the wall. Keep wire and metal away from the antenna end.
