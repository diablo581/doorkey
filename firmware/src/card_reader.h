#pragma once
#include <Arduino.h>
#include "wiegand.h"

// Abstraction over physical reader technologies. Two implementations:
// WiegandReader and OsdpReader. Which one runs is selected at claim time by
// an admin (Controller.reader_type) and learned by the device over the
// announce response exactly like door_slug/api_key.
class CardReader {
public:
  virtual ~CardReader() {}
  virtual void begin() = 0;
  // Call every loop() iteration. Returns true exactly once whenever a
  // complete read was received, whether or not it decoded as a
  // recognized/valid credential - check lastDecodeOk() before trusting
  // cardNumber()/facilityCode().
  virtual bool available() = 0;
  // Widened past Wiegand's 8/16-bit fields so a reader format with longer
  // credential numbers (OSDP, 35/37-bit Wiegand) can't truncate silently.
  virtual uint64_t cardNumber() const = 0;
  virtual uint32_t facilityCode() const = 0;
  virtual bool lastDecodeOk() const = 0;
  // One line for a diagnostic log on an unrecognized/undecodable read
  // (e.g. Wiegand's raw bit count) - never used for any access decision.
  virtual String lastReadDiagnostic() const = 0;
  // 0-9/'*'/'#' when the last available() read was one keystroke of a
  // keypad (never a complete credential by itself - lastDecodeOk() stays
  // false for these), or 0 (NUL) when it wasn't a recognized keypad key.
  // Accumulating these into a PIN is main.cpp's job, not the reader's -
  // see its PIN entry state machine.
  virtual char lastKeypadKey() const = 0;
  // For a read that wasn't a credential or a keypad key: a short reason
  // to report to the server as a denied event ("reader_wires_swapped",
  // "reader_bad_read"), or nullptr when it isn't worth reporting (line
  // noise). lastProblemCard() is the card value to report with it, when
  // one could still be worked out (empty otherwise). Neither is ever used
  // to grant access.
  virtual const char* lastReadProblem() const { return nullptr; }
  virtual String lastProblemCard() const { return String(); }

  // LED feedback. A Wiegand reader's LEDs are separate wires that main.cpp
  // drives straight from GPIO (setReaderLed()). An OSDP reader's LEDs are
  // commands on its data link, and its old LED pad (G32) is the RS-485
  // direction pin - so it returns true here, main.cpp leaves those GPIOs
  // alone, and these two calls go to the reader instead.
  virtual bool drivesOwnLeds() const { return false; }
  // Steady state: red, green, or neither (both is shown as green).
  virtual void showLed(bool red, bool green) { (void)red; (void)green; }
  // A short "denied" flash, then back to the steady state.
  virtual void flashDenied() {}
};

// Wraps the existing Wiegand class (unchanged - see wiegand.h, verified
// against real hardware and a real Net2 database, not worth disturbing)
// behind the CardReader interface above. Pin numbers are fixed at
// construction, same as Wiegand::begin()'s own parameters always were.
class WiegandReader : public CardReader {
public:
  WiegandReader(uint8_t d0Pin, uint8_t d1Pin) : _d0Pin(d0Pin), _d1Pin(d1Pin) {}

  void begin() override { _wiegand.begin(_d0Pin, _d1Pin); }
  bool available() override { return _wiegand.available(); }
  uint64_t cardNumber() const override { return _wiegand.cardNumber; }
  uint32_t facilityCode() const override { return _wiegand.facilityCode; }
  bool lastDecodeOk() const override { return _wiegand.lastDecodeOk; }
  String lastReadDiagnostic() const override {
    // All 64 bits, not just the low 32: otherwise a long frame shows only its
    // tail.
    uint64_t raw = _wiegand.lastRawBits;
    uint32_t hi = raw >> 32;
    String hex = String((uint32_t)raw, HEX);
    if (hi) {
      while (hex.length() < 8) hex = "0" + hex;
      hex = String(hi, HEX) + hex;
    }
    return String(_wiegand.lastBitCount) + " bits, raw=0x" + hex;
  }
  char lastKeypadKey() const override { return _wiegand.lastKeypadKey; }
  const char* lastReadProblem() const override {
    if (_wiegand.lastLineNoise == 1) return "reader_noise_d0";
    if (_wiegand.lastLineNoise == 2) return "reader_noise_d1";
    if (_wiegand.lastLooksSwapped) return "reader_wires_swapped";
    // Under 8 bits (other than a keypad's 4) is line noise, not a card.
    if (_wiegand.lastBitCount < 8) return nullptr;
    return "reader_bad_read";
  }
  String lastProblemCard() const override {
    if (_wiegand.lastLooksSwapped && _wiegand.lastBitCount == 26) {
      return String(_wiegand.facilityCode) + "-" + String(_wiegand.cardNumber);
    }
    return String();
  }

private:
  Wiegand _wiegand;
  uint8_t _d0Pin, _d1Pin;
};
