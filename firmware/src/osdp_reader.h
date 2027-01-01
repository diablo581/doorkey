#pragma once
// OSDP reader (e.g. HID Signo) behind the CardReader interface, selected
// when Controller.reader_type is "osdp". One reader per controller,
// clear text (no Secure Channel yet), over a 3.3 V RS-485 transceiver
// (MAX3485 module) on UART2.
//
// Pins reuse the Wiegand reader's pads, so an OSDP reader goes on the same
// header: RX = WIEGAND_D0_PIN (G26), TX = WIEGAND_D1_PIN (G27), and the
// transceiver's direction pin (EN / DE+RE) = READER_LED_GREEN_PIN (G32) -
// an OSDP reader's LEDs are bus commands, so that pad is free. Any of
// these can be overridden with OSDP_RX_PIN / OSDP_TX_PIN / OSDP_DE_PIN.
//
// The reader's line speed and address are found automatically and cached
// in NVS ("osdp" namespace): try the cached pair; else find the baud rate
// with a broadcast poll, then the address by asking 0..126 in turn (a
// reply to the broadcast address doesn't reveal the real one). A reader
// that stays silent for 30 s is searched for again, so swapping a reader
// or changing its address needs no reconfiguration. Bench-found: a stock
// HID Signo 20 answered at 9600 baud, address 1.
//
// Runs entirely on the door task: available() drives the poll loop, and
// showLed()/flashDenied() are called from the same task by main.cpp.

#include <Arduino.h>
#include <Preferences.h>
#include "card_reader.h"
#include "osdp.h"
#include "osdp_cp.h"

class OsdpReader : public CardReader {
public:
  OsdpReader(int rxPin, int txPin, int dePin) : _rx(rxPin), _tx(txPin), _de(dePin) {}

  void begin() override {
    Preferences p;
    if (p.begin("osdp", true)) {
      _cachedBaud = p.getUInt("baud", 0);
      _cachedAddr = p.getUChar("addr", 0xFF);
      p.end();
    }
    OsdpControlPanel::Config cfg;
    cfg.port = &Serial2;
    cfg.rxPin = _rx;
    cfg.txPin = _tx;
    cfg.dePin = _de;
    cfg.baud = _cachedBaud ? _cachedBaud : BAUDS[0];
    cfg.address = _cachedAddr <= 0x7E ? _cachedAddr : 0;
    _cp.onReply = [this](const osdp::Packet& pkt) { onReply(pkt); };
    _cp.begin(cfg);
    Serial.printf("OSDP reader on UART2: RX=G%d TX=G%d DE=G%d\n", _rx, _tx, _de);
    startSearch();
  }

  bool available() override {
    _cp.service();
    stepSearch();
    if (_phase == RUNNING) {
      if (_cp.online()) {
        _lastOnlineMs = millis();
        flushLed();
      } else if (millis() - _lastOnlineMs > LOST_AFTER_MS) {
        Serial.println("OSDP reader silent for 30 s - searching for it again");
        startSearch();
      }
    }
    if (_evCount == 0) return false;
    _cur = _events[_evHead];
    _evHead = (_evHead + 1) % EVENT_SLOTS;
    _evCount--;
    return true;
  }

  uint64_t cardNumber() const override { return _cur.card; }
  uint32_t facilityCode() const override { return _cur.facility; }
  bool lastDecodeOk() const override { return _cur.ok; }
  char lastKeypadKey() const override { return _cur.key; }
  String lastReadDiagnostic() const override {
    char buf[96];
    snprintf(buf, sizeof(buf), "OSDP card, format 0x%02X, %u bits, raw=0x%llX", _cur.format, _cur.bits,
             (unsigned long long)_cur.raw);
    return String(buf);
  }

  bool drivesOwnLeds() const override { return true; }
  void showLed(bool red, bool green) override {
    _wantColor = green ? osdp::GREEN : red ? osdp::RED : osdp::BLACK;
    flushLed();
  }
  void flashDenied() override {
    uint8_t b[16];
    // Red/off blinking for 0.6 s, then back to the steady colour.
    _cp.queueCommand(osdp::CMD_LED, b, osdp::ledTemporary(b, osdp::RED, 1, 1, 6));
  }

private:
  enum Phase { TRY_CACHED, FIND_BAUD, FIND_ADDR, RUNNING, PAUSE };
  struct Event {
    bool ok = false;
    uint32_t facility = 0;
    uint64_t card = 0;
    char key = 0;
    uint8_t format = 0;
    uint16_t bits = 0;
    uint64_t raw = 0;
  };
  static constexpr size_t EVENT_SLOTS = 16;
  static constexpr uint32_t BAUDS[5] = {9600, 19200, 38400, 57600, 115200};
  static constexpr uint32_t LOST_AFTER_MS = 30000;

  void push(const Event& e) {
    if (_evCount == EVENT_SLOTS) return;  // door task not keeping up; drop
    _events[(_evHead + _evCount) % EVENT_SLOTS] = e;
    _evCount++;
  }

  void onReply(const osdp::Packet& p) {
    _gotReply = true;
    if (p.code == osdp::REPLY_RAW) {
      osdp::RawCard c;
      Event e;
      if (!osdp::decodeRaw(p, c)) {
        push(e);  // ok=false, bits=0: logged as unrecognized
        return;
      }
      e.format = c.format;
      e.bits = c.bitCount;
      uint64_t bits;
      if (osdp::rawBitsToU64(c, bits)) {
        e.raw = bits;
        // 26-bit H10301, the same decode (and parity check) as wiegand.h,
        // so a card gives the same "<facility>-<card>" value either way.
        if (c.bitCount == 26) e.ok = osdp::decodeH10301(bits, e.facility, e.card);
      }
      push(e);
    } else if (p.code == osdp::REPLY_KEYPAD) {
      char keys[16];
      size_t n = osdp::decodeKeypad(p, keys, sizeof(keys));
      for (size_t i = 0; i < n; i++) {
        Event e;
        e.key = keys[i];
        push(e);
      }
    } else if (p.code == osdp::REPLY_NAK) {
      uint8_t r = p.dataLen ? p.data[0] : 0;
      if (r != _lastNak) Serial.printf("OSDP reader NAK 0x%02X: %s\n", r, osdp::nakReason(r));
      _lastNak = r;
    }
  }

  // ---- finding the reader -------------------------------------------------

  void startSearch() {
    _sentColor = 0xFF;
    if (_cachedBaud && _cachedAddr <= 0x7E) {
      attempt(TRY_CACHED, _cachedBaud, _cachedAddr, 1500);
    } else {
      _baudIdx = 0;
      attempt(FIND_BAUD, BAUDS[0], osdp::ADDR_BROADCAST, 1200);
    }
  }

  void attempt(Phase phase, uint32_t baud, uint8_t addr, uint32_t windowMs) {
    _phase = phase;
    _cp.reconfigure(baud, addr);
    _gotReply = false;
    _attemptStart = millis();
    _attemptWindow = windowMs;
  }

  void stepSearch() {
    if (_phase == RUNNING) return;
    uint32_t now = millis();
    if (_phase == PAUSE) {
      if (now - _attemptStart >= _attemptWindow) startSearch();
      return;
    }
    if (_gotReply) {
      uint32_t baud = _cp.config().baud;
      if (_phase == FIND_BAUD) {
        Serial.printf("OSDP reader answers at %lu baud - finding its address\n", (unsigned long)baud);
        _sweepAddr = 0;
        attempt(FIND_ADDR, baud, 0, 350);
      } else {
        uint8_t addr = _cp.config().address;
        Serial.printf("OSDP reader online: %lu baud, address %u\n", (unsigned long)baud, addr);
        if (addr != _cachedAddr || baud != _cachedBaud) save(baud, addr);
        enterRunning();
      }
      return;
    }
    if (now - _attemptStart < _attemptWindow) return;

    switch (_phase) {
      case TRY_CACHED:
        _baudIdx = 0;
        attempt(FIND_BAUD, BAUDS[0], osdp::ADDR_BROADCAST, 1200);
        break;
      case FIND_BAUD:
        if (++_baudIdx < sizeof(BAUDS) / sizeof(BAUDS[0])) {
          attempt(FIND_BAUD, BAUDS[_baudIdx], osdp::ADDR_BROADCAST, 1200);
        } else {
          if (!_reportedMissing) Serial.println("OSDP reader not answering at any baud rate - retrying");
          _reportedMissing = true;
          _phase = PAUSE;
          _attemptStart = now;
          _attemptWindow = 5000;
        }
        break;
      case FIND_ADDR:
        if (++_sweepAddr < osdp::ADDR_BROADCAST) {
          attempt(FIND_ADDR, _cp.config().baud, _sweepAddr, 350);
        } else {
          // Answers the broadcast but no single address: poll it on the
          // broadcast address, which works with one reader on the bus.
          Serial.println("OSDP reader found no individual address - using broadcast");
          _cp.reconfigure(_cp.config().baud, osdp::ADDR_BROADCAST);
          enterRunning();
        }
        break;
      default:
        break;
    }
  }

  void enterRunning() {
    _phase = RUNNING;
    _reportedMissing = false;
    _lastOnlineMs = millis();
    _sentColor = 0xFF;  // reconfigure() emptied the command queue
  }

  void save(uint32_t baud, uint8_t addr) {
    Preferences p;
    if (p.begin("osdp", false)) {
      p.putUInt("baud", baud);
      p.putUChar("addr", addr);
      p.end();
    }
    _cachedBaud = baud;
    _cachedAddr = addr;
  }

  void flushLed() {
    if (_phase != RUNNING || _wantColor == _sentColor) return;
    uint8_t b[16];
    if (_cp.queueCommand(osdp::CMD_LED, b, osdp::ledPermanent(b, _wantColor))) _sentColor = _wantColor;
  }

  int _rx, _tx, _de;
  OsdpControlPanel _cp;
  Phase _phase = PAUSE;
  uint32_t _cachedBaud = 0;
  uint8_t _cachedAddr = 0xFF;
  size_t _baudIdx = 0;
  uint8_t _sweepAddr = 0;
  bool _gotReply = false;
  bool _reportedMissing = false;
  uint8_t _lastNak = 0;
  uint32_t _attemptStart = 0, _attemptWindow = 0, _lastOnlineMs = 0;
  uint8_t _wantColor = osdp::RED, _sentColor = 0xFF;
  Event _events[EVENT_SLOTS];
  size_t _evHead = 0, _evCount = 0;
  Event _cur;
};
