# OSDP reader bench probe

A throwaway-safe sketch for bringing up an OSDP (RS-485) reader such as an
HID Signo on an ESP32, before any of it goes into the door firmware. It
finds the reader, prints its identity and capabilities, then prints every
card read and keypress. A card read also flashes the reader green and beeps
it, which shows that the ESP32 is both sending and receiving.

The protocol code it uses (`../src/osdp.h`, `../src/osdp_cp.h`) is the code
the door firmware will use later; only `src/main.cpp` here is probe-only.

## Wiring (MAX3485 module, 3.3 V)

Pin names below are from the module bought for this (blue board marked
"RS485 V2.01": EN, VCC, RXD, TXD, GND on one header; GND, A, B on the other).

| ESP32 | MAX3485 module | Notes |
|---|---|---|
| 3V3 | VCC | The MAX3485 is a 3.3 V part, so no level shifting is needed. Don't feed it 5 V. |
| GND | GND | |
| G27 (TX) | **RXD** | Crossed: the module labels its pins from its own side. Confirmed on the bench 2026-11-06; straight through got no answer. |
| G26 (RX) | **TXD** | |
| G32 | EN | DE and /RE tied together: drives the transmit/receive direction. |

### On the production board (ESP32_Relay_30A_X2_V1.1)

The board brings out **no 3.3 V pin**. P2 (the programming header) is
`5V TXD RXD IO0 GND GND`, and the power terminal is `7–28V GND 5V`. Do not
power the MAX3485 from 5 V: its RXD output would then drive 5 V into an
ESP32 pin. Take 3.3 V from the board's regulator instead. That's the small
3-legged chip (SOT-223) just left of JP1. Its large tab is normally the
3.3 V output, but **measure it against GND with a meter first**. The module
draws only a few mA.

| Board | MAX3485 module |
|---|---|
| 3.3 V regulator tab (measure first) | VCC |
| P2 GND (or the power terminal's GND) | GND (logic-side header) |
| JP1 G27 (top row, 2nd from left, front view) | RXD (crossed, see above) |
| JP1 G26 (bottom row, 3rd from left) | TXD |
| JP1 G32 (top row, 4th from left) | EN |

G32 is the Wiegand green-LED pad. An OSDP reader's LEDs are set by commands
on the bus, so the pad is free.

### MAX3485 to an HID Signo 20

From HID's Signo install guide (PLT-03704 rev A.4), pigtail colours /
terminal-strip numbers:

| Signo | MAX3485 module / power |
|---|---|
| White (terminal 3): RS485-A | A |
| Green (terminal 4): RS485-B | B |
| Black (terminal 2): ground | GND (bus-side header), and the 12 V supply's negative |
| Red (terminal 1): +VDC | **+12 V DC** (the Signo is rated 12 V, up to 250 mA peak, not the ProxPro's 24 V) |
| Bare drain | Ground, at the controller end only |
| Orange, yellow, blue, brown, violet, violet/white | Insulate, don't connect. They're Wiegand LED/beeper/hold and tamper lines; over OSDP the LED and beeper are bus commands. |

The guide warns that older iCLASS readers had A and B the other way round,
and that wiring the reader incorrectly can damage it. So check red/black
twice before powering up. A and B being swapped only stops it answering.
Join the grounds: the 12 V supply's negative, the board's GND, and the
reader's black. If the board itself runs from 12 V, the reader can share that
supply. If it runs from 24 V, the reader needs its own 12 V. Short bench
wires don't need termination. The module has 120 Ω resistors fitted already.

The reader has to be in OSDP mode, at its default address 0. The probe tries
9600, 19200, 38400, 57600 and 115200 baud.

The pins can be changed in `platformio.ini` (`OSDP_RX_PIN`, `OSDP_TX_PIN`,
`OSDP_DE_PIN`). The defaults use the JP1 pads a Wiegand reader uses on the
production board.

## Flash and watch

The work host's firmware-builder image can compile it. It produces
`firmware.factory.bin`, a complete image you flash at address 0:

```bash
esptool --chip esp32 write_flash 0x0 osdp-probe-factory.bin
pio device monitor -b 115200     # or any serial terminal at 115200
```

Or build and flash directly with PlatformIO from this folder:
`pio run -t upload && pio device monitor`.

Flashing the probe replaces the door firmware, including the board's claim.
Use a bench board, or reflash the door firmware afterwards (Settings → Firmware) and re-claim it.

## What to expect

```
=== OSDP reader probe ===
[scan] 9600 baud, address 0 ... reply from address 0
[link] reader ONLINE
[id] vendor code ..., model ..., serial ..., firmware x.y.z
[cap] function / compliance / count: ...
[card] reader 0, format 0x01 (Wiegand), 26 bits, data ...
       26-bit HID Prox: facility 12, card 4821, parity OK -> credential value "12-4821"
```

Serial commands: `s` scan again, `l` LED test, `b` beep, `i` re-read
identity, `?` link statistics.

## If it doesn't work

- **`[scan] no reader answered`.** Swap TX and RX, then A and B. Check that
  the reader is powered, is in OSDP mode, and shares a ground with the ESP32.
  If `?` shows `badCRC` climbing, bytes are arriving but garbled: that
  usually means the wrong baud rate, or A and B swapped.
- **`[nak] ... encrypted communication required`.** The reader is set to
  insist on Secure Channel, which the probe doesn't speak yet. Note the
  output; Secure Channel is the next step either way.
- **Card reads show a bit count other than 26.** That's a different card
  format (for example a 35-bit or 37-bit badge, or a smart card's serial
  number). Note the bit count and data. Decoding it needs a decision on how
  those credentials are stored.
- **Hardware direction mode.** If the reader answers some commands and not
  others, add `-DOSDP_MANUAL_DE` to `build_flags`. It switches DE with
  `digitalWrite` instead of the UART's hardware RS-485 mode.

## Tests

The packet code has host tests that need no ESP32. From `firmware/`:

```bash
g++ -std=c++17 -Wall -Wextra -Isrc test_native/osdp_test.cpp -o /tmp/osdp_test && /tmp/osdp_test
```
