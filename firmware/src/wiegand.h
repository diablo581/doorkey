#pragma once
#include <Arduino.h>

// Minimal interrupt-driven Wiegand reader.
// Supports standard 26-bit HID Prox format (1 even parity + 8-bit
// facility code + 16-bit card number + 1 odd parity). If your cards
// use a different bit length, adjust decode() accordingly — read a
// raw bit count first (Serial.println(bitCount)) to confirm format
// before assuming 26-bit.

class Wiegand {
public:
  void begin(uint8_t d0Pin, uint8_t d1Pin) {
    _d0Pin = d0Pin;
    _d1Pin = d1Pin;
    pinMode(d0Pin, INPUT_PULLUP);
    pinMode(d1Pin, INPUT_PULLUP);
    _instance = this;
    attachInterrupt(digitalPinToInterrupt(d0Pin), isr0, FALLING);
    attachInterrupt(digitalPinToInterrupt(d1Pin), isr1, FALLING);
  }

  // Call every loop() iteration. Returns true exactly once per complete
  // frame, whether or not it decoded: check lastDecodeOk before trusting
  // cardNumber/facilityCode.
  bool available() {
    // A Wiegand frame is done once ~25ms has passed since the last pulse edge
    // with at least one bit received. count, bits and the elapsed-time check
    // must all come from the same snapshot, and the state must be cleared
    // before interrupts are re-enabled — a bit arriving between reading _bits
    // and clearing it (or between re-enabling interrupts and a later read of
    // _bits) would otherwise corrupt either this frame or the start of the
    // next one.
    noInterrupts();
    uint32_t last = _lastBitMillis;
    uint8_t count = _bitCount;
    uint64_t bits = _bits;
    bool done = count > 0 && (millis() - last) > 25;
    if (done) {
      _bitCount = 0;
      _bits = 0;
    }
    interrupts();

    if (done) {
      decode(count, bits);
      return true;
    }
    return false;
  }

  uint32_t cardNumber = 0;
  uint8_t facilityCode = 0;
  uint8_t lastBitCount = 0;
  // Raw frame value, left-justified at bit 0 (i.e. exactly what came in,
  // MSB-first) - kept for every frame, decoded or not, so an unrecognized
  // short frame (e.g. a keypad's one-nibble-per-keystroke bursts, which
  // this decoder doesn't accumulate into a PIN yet) can still be read back
  // off the serial log to confirm the reader's actual bit encoding before
  // writing decode logic for it, rather than guessing.
  uint64_t lastRawBits = 0;
  // 1 = only D0 pulsed, 2 = only D1 pulsed (see decode()), 0 = neither.
  uint8_t lastLineNoise = 0;
  bool lastDecodeOk = false;
  // Keypad sends 4-bit frames for 0-9, *, #; 0 (NUL) means invalid frame.
  // lastLooksSwapped is set when inverted bits form a valid frame, indicating
  // swapped D0/D1 wires.
  // Accumulating keystrokes into a PIN is the caller's responsibility.
  char lastKeypadKey = 0;
  // Set when a frame failed to decode but the same frame with every bit
  // inverted is valid: what a reader with its D0 and D1 wires swapped
  // sends (each 1 arrives on the 0 line and the other way round). For a
  // 26-bit card, facilityCode/cardNumber then hold the inverted decode,
  // which is the card's real number. Never evaluated for access.
  bool lastLooksSwapped = false;

private:
  static void IRAM_ATTR isr0() { _instance->handleBit(0); }
  static void IRAM_ATTR isr1() { _instance->handleBit(1); }

  void IRAM_ATTR handleBit(uint8_t bitValue) {
    if (_bitCount < 64) {
      _bits <<= 1;
      _bits |= bitValue;
      _bitCount++;
    }
    _lastBitMillis = millis();
  }

  void decode(uint8_t count, uint64_t bits) {
    lastBitCount = count;
    lastRawBits = bits;
    lastDecodeOk = false;
    lastKeypadKey = 0;
    lastLooksSwapped = false;
    lastLineNoise = 0;

    // Electrical noise on a single wire: 8+ bits all zeros (D0 pulsed) or all
    // ones (D1 pulsed). No valid card format sends this; a 26-bit frame would
    // fail parity.
    if (count >= 8) {
      uint64_t mask = count >= 64 ? ~0ULL : ((1ULL << count) - 1);
      if ((bits & mask) == 0) { lastLineNoise = 1; return; }
      if ((bits & mask) == mask) { lastLineNoise = 2; return; }
    }

    if (count == 4) {
      // HID keypad 4-bit burst format (5355A-900 section 5.4): 0-9 are
      // plain binary, 0xA = '*', 0xB = '#'. 0xC-0xF are not used by this
      // reader - treated as an unrecognized frame like any other bad count.
      uint8_t nibble = bits & 0x0F;
      if (nibble <= 9) lastKeypadKey = '0' + nibble;
      else if (nibble == 0x0A) lastKeypadKey = '*';
      else if (nibble == 0x0B) lastKeypadKey = '#';
      // A correctly wired keypad never sends 0xC-0xF; inverted, those are
      // the keys 3, 2, 1, 0.
      else lastLooksSwapped = true;
      return;
    }

    if (count == 26) {
      // 26-bit Wiegand frame: [P_even][8 facility][16 card][P_odd]. Parity
      // checks detect line noise or misreads. Treat parity mismatch as
      // invalid (lastDecodeOk false) to avoid evaluating corrupted
      // facility/card values.
      if (parity26Ok(bits)) {
        facilityCode = (bits >> 17) & 0xFF;
        cardNumber = (bits >> 1) & 0xFFFF;
        lastDecodeOk = true;
      } else {
        // Inverting all 26 bits flips both parity groups (13 bits each),
        // so a swapped-wire read always fails parity, and its inverse
        // always passes. A read with one corrupted bit never does (the
        // inverse then fails the other group).
        uint64_t inverted = ~bits & 0x3FFFFFFULL;
        if (parity26Ok(inverted)) {
          lastLooksSwapped = true;
          facilityCode = (inverted >> 17) & 0xFF;
          cardNumber = (inverted >> 1) & 0xFFFF;
        }
      }
    }
    // else: unrecognized bit length. Extend here for 34/37-bit formats
    // once you've confirmed what your cards actually send.
  }

  static bool parity26Ok(uint64_t bits) {
    bool pEven = (bits >> 25) & 1;
    bool pOdd = bits & 1;
    uint32_t group1 = (bits >> 13) & 0xFFF;
    uint32_t group2 = (bits >> 1) & 0xFFF;
    bool evenOk = (__builtin_popcountll(group1) + (pEven ? 1 : 0)) % 2 == 0;
    bool oddOk = (__builtin_popcountll(group2) + (pOdd ? 1 : 0)) % 2 == 1;
    return evenOk && oddOk;
  }

  static Wiegand* _instance;
  volatile uint64_t _bits = 0;
  volatile uint8_t _bitCount = 0;
  volatile uint32_t _lastBitMillis = 0;
  uint8_t _d0Pin, _d1Pin;
};

// Defined here, not in main.cpp: the ISR trampolines above need it, and the
// class owns it.
inline Wiegand* Wiegand::_instance = nullptr;
