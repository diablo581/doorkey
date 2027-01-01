#pragma once
// OSDP (Open Supervised Device Protocol, SIA OSDP v2.2) wire format:
// packet building, parsing and the few reply decoders a door controller
// needs. Plain C++ with no Arduino dependency, so it can be unit-tested on
// a PC (firmware/test_native/). The serial/RS-485 side and the poll loop
// live in osdp_cp.h.
//
// Scope: this controller is the CP (control panel); the reader is the PD
// (peripheral device). One reader per bus (point-to-point), clear text only.
// Secure Channel is not implemented yet - a reader that insists on it
// answers with NAK 0x05/0x06, which the probe reports.
//
// Packet layout:
//   SOM(0x53) ADDR LEN_LSB LEN_MSB CTRL [SCB...] CODE DATA... [MAC x4] CRC_LSB CRC_MSB
// LEN counts every byte from SOM through the CRC. CTRL bits 0-1 = sequence
// number, bit 2 = CRC-16 (else a 1-byte checksum), bit 3 = security block
// present. A reply's ADDR is the reader's address with bit 7 set.

#include <stddef.h>
#include <stdint.h>
#include <string.h>

namespace osdp {

constexpr uint8_t SOM = 0x53;
constexpr uint8_t ADDR_BROADCAST = 0x7F;
constexpr uint8_t ADDR_REPLY_BIT = 0x80;
constexpr uint8_t CTRL_SQN_MASK = 0x03;
constexpr uint8_t CTRL_CRC = 0x04;
constexpr uint8_t CTRL_SCB = 0x08;
// Large enough for any reply a card reader sends here; longer packets
// (file transfer, biometrics) are rejected as oversized.
constexpr size_t MAX_PACKET = 512;
// SOM ADDR LEN LEN CTRL CODE CKSUM - the shortest legal packet.
constexpr size_t MIN_PACKET = 7;

// Commands (CP -> PD)
enum Command : uint8_t {
  CMD_POLL = 0x60,
  CMD_ID = 0x61,
  CMD_CAP = 0x62,
  CMD_LSTAT = 0x64,
  CMD_ISTAT = 0x65,
  CMD_OSTAT = 0x66,
  CMD_RSTAT = 0x67,
  CMD_OUT = 0x68,
  CMD_LED = 0x69,
  CMD_BUZ = 0x6A,
  CMD_TEXT = 0x6B,
  CMD_COMSET = 0x6E,
};

// Replies (PD -> CP)
enum Reply : uint8_t {
  REPLY_ACK = 0x40,
  REPLY_NAK = 0x41,
  REPLY_PDID = 0x45,
  REPLY_PDCAP = 0x46,
  REPLY_LSTATR = 0x48,
  REPLY_ISTATR = 0x49,
  REPLY_OSTATR = 0x4A,
  REPLY_RSTATR = 0x4B,
  REPLY_RAW = 0x50,
  REPLY_FMT = 0x51,
  REPLY_KEYPAD = 0x53,
  REPLY_COM = 0x54,
  REPLY_BIOREADR = 0x57,
  REPLY_BIOMATCHR = 0x58,
  REPLY_CCRYPT = 0x76,
  REPLY_BUSY = 0x79,
};

// CRC-16 as OSDP defines it: polynomial 0x1021, initial value 0x1D0F, no
// reflection (the CRC-16/AUG-CCITT parameters; check value for "123456789"
// is 0xE5CC). Sent least-significant byte first.
inline uint16_t crc16(const uint8_t* data, size_t len) {
  uint16_t crc = 0x1D0F;
  for (size_t i = 0; i < len; i++) {
    crc ^= (uint16_t)data[i] << 8;
    for (int b = 0; b < 8; b++) {
      crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021) : (uint16_t)(crc << 1);
    }
  }
  return crc;
}

// 8-bit checksum mode (CTRL bit 2 clear): two's complement of the byte sum.
inline uint8_t checksum8(const uint8_t* data, size_t len) {
  uint8_t sum = 0;
  for (size_t i = 0; i < len; i++) sum += data[i];
  return (uint8_t)(0x100 - sum);
}

// Next sequence number after `sqn`: 0 is only used for the first message
// after a (re)start; normal traffic cycles 1, 2, 3, 1, ...
inline uint8_t nextSqn(uint8_t sqn) { return (sqn % 3) + 1; }

// Builds a clear-text command with CRC-16. Returns the packet length, or 0
// if `cap` is too small.
inline size_t buildCommand(uint8_t* out, size_t cap, uint8_t addr, uint8_t sqn,
                           uint8_t cmd, const uint8_t* data, size_t dataLen) {
  size_t total = 5 + 1 + dataLen + 2;
  if (total > cap || total > MAX_PACKET) return 0;
  out[0] = SOM;
  out[1] = addr & 0x7F;
  out[2] = (uint8_t)(total & 0xFF);
  out[3] = (uint8_t)(total >> 8);
  out[4] = (uint8_t)((sqn & CTRL_SQN_MASK) | CTRL_CRC);
  out[5] = cmd;
  if (dataLen) memcpy(out + 6, data, dataLen);
  uint16_t crc = crc16(out, total - 2);
  out[total - 2] = (uint8_t)(crc & 0xFF);
  out[total - 1] = (uint8_t)(crc >> 8);
  return total;
}

// One parsed packet. `data` points into the parser's buffer and is valid
// until the next feed().
struct Packet {
  uint8_t addr = 0;     // as sent, including the reply bit
  uint8_t sqn = 0;
  bool useCrc = false;
  bool hasScb = false;
  uint8_t scbType = 0;
  uint8_t code = 0;
  const uint8_t* data = nullptr;
  size_t dataLen = 0;

  bool isReply() const { return (addr & ADDR_REPLY_BIT) != 0; }
  uint8_t pdAddress() const { return addr & 0x7F; }
};

// Byte-at-a-time parser. Skips line noise and the optional 0xFF mark byte
// before SOM, and resynchronises after a bad packet by rescanning from the
// byte after the false SOM.
class Parser {
public:
  enum Result { NONE, PACKET, BAD_CHECK, BAD_LENGTH };

  void reset() { _len = 0; }

  Result feed(uint8_t byte) {
    if (_len == 0 && byte != SOM) return NONE;
    if (_len >= MAX_PACKET) {  // can't happen with the length check below
      _len = 0;
      return BAD_LENGTH;
    }
    _buf[_len++] = byte;
    return tryComplete();
  }

  const Packet& packet() const { return _pkt; }

private:
  Result tryComplete() {
    if (_len < 5) return NONE;
    size_t want = (size_t)_buf[2] | ((size_t)_buf[3] << 8);
    if (want < MIN_PACKET || want > MAX_PACKET) {
      resyncFrom(1);
      return BAD_LENGTH;
    }
    if (_len < want) return NONE;

    uint8_t ctrl = _buf[4];
    bool useCrc = ctrl & CTRL_CRC;
    size_t checkLen = useCrc ? 2 : 1;
    bool ok;
    if (useCrc) {
      uint16_t got = (uint16_t)_buf[want - 2] | ((uint16_t)_buf[want - 1] << 8);
      ok = crc16(_buf, want - 2) == got;
    } else {
      ok = checksum8(_buf, want - 1) == _buf[want - 1];
    }
    if (!ok) {
      resyncFrom(1);
      return BAD_CHECK;
    }

    Packet p;
    p.addr = _buf[1];
    p.sqn = ctrl & CTRL_SQN_MASK;
    p.useCrc = useCrc;
    p.hasScb = ctrl & CTRL_SCB;
    size_t pos = 5;
    size_t macLen = 0;
    if (p.hasScb) {
      uint8_t scbLen = _buf[5];
      if (scbLen < 2 || 5 + scbLen + 1 + checkLen > want) {
        resyncFrom(1);
        return BAD_LENGTH;
      }
      p.scbType = _buf[6];
      // SCS_15..SCS_18 carry a 4-byte MAC ahead of the CRC.
      if (p.scbType >= 0x15 && p.scbType <= 0x18) macLen = 4;
      pos += scbLen;
    }
    if (pos + 1 + macLen + checkLen > want) {
      resyncFrom(1);
      return BAD_LENGTH;
    }
    p.code = _buf[pos];
    p.data = _buf + pos + 1;
    p.dataLen = want - (pos + 1) - macLen - checkLen;
    _pkt = p;

    // A complete packet consumed exactly `want` bytes; keep any extra that
    // arrived in the same feed (only possible via resync shifting).
    _len = 0;
    return PACKET;
  }

  // Drop bytes before `from`, then rescan the rest for the next SOM.
  void resyncFrom(size_t from) {
    size_t i = from;
    while (i < _len && _buf[i] != SOM) i++;
    size_t keep = _len - i;
    memmove(_buf, _buf + i, keep);
    _len = keep;
    // The kept bytes may themselves already hold a complete packet; the
    // next feed() will finish it. Nested resyncs are bounded by _len.
  }

  uint8_t _buf[MAX_PACKET];
  size_t _len = 0;
  Packet _pkt;
};

// ---- Reply decoders -------------------------------------------------------

struct PdId {
  uint32_t vendor = 0;   // IEEE OUI, 3 bytes
  uint8_t model = 0;
  uint8_t version = 0;
  uint32_t serial = 0;
  uint8_t fwMajor = 0, fwMinor = 0, fwBuild = 0;
};

inline bool decodePdId(const Packet& p, PdId& out) {
  if (p.code != REPLY_PDID || p.dataLen < 12) return false;
  const uint8_t* d = p.data;
  out.vendor = (uint32_t)d[0] | ((uint32_t)d[1] << 8) | ((uint32_t)d[2] << 16);
  out.model = d[3];
  out.version = d[4];
  out.serial = (uint32_t)d[5] | ((uint32_t)d[6] << 8) | ((uint32_t)d[7] << 16) | ((uint32_t)d[8] << 24);
  out.fwMajor = d[9];
  out.fwMinor = d[10];
  out.fwBuild = d[11];
  return true;
}

// osdp_RAW: reader number, format code, bit count (LSB first), then the
// bits packed MSB-first. Format 0x00 = raw bit array, 0x01 = Wiegand
// (parity bits included, same frame a Wiegand reader would send).
struct RawCard {
  uint8_t reader = 0;
  uint8_t format = 0;
  uint16_t bitCount = 0;
  const uint8_t* bytes = nullptr;
  size_t byteCount = 0;
};

inline bool decodeRaw(const Packet& p, RawCard& out) {
  if (p.code != REPLY_RAW || p.dataLen < 4) return false;
  out.reader = p.data[0];
  out.format = p.data[1];
  out.bitCount = (uint16_t)p.data[2] | ((uint16_t)p.data[3] << 8);
  out.bytes = p.data + 4;
  out.byteCount = p.dataLen - 4;
  return out.byteCount * 8 >= out.bitCount;
}

// The first `bitCount` bits (<= 64) as an integer, MSB first - the same
// shape wiegand.h accumulates from D0/D1 pulses.
inline bool rawBitsToU64(const RawCard& c, uint64_t& out) {
  if (c.bitCount == 0 || c.bitCount > 64 || c.byteCount * 8 < c.bitCount) return false;
  uint64_t v = 0;
  for (uint16_t i = 0; i < c.bitCount; i++) {
    uint8_t bit = (c.bytes[i / 8] >> (7 - (i % 8))) & 1;
    v = (v << 1) | bit;
  }
  out = v;
  return true;
}

// 26-bit HID Prox (H10301): [P_even][8 facility][16 card][P_odd]. Same
// rules as wiegand.h's decode(), so a card produces the same
// "<facility>-<card>" credential value whichever reader type reads it.
inline bool decodeH10301(uint64_t bits, uint32_t& facility, uint64_t& card) {
  bool pEven = (bits >> 25) & 1;
  bool pOdd = bits & 1;
  uint32_t group1 = (bits >> 13) & 0xFFF;
  uint32_t group2 = (bits >> 1) & 0xFFF;
  bool evenOk = (__builtin_popcount(group1) + (pEven ? 1 : 0)) % 2 == 0;
  bool oddOk = (__builtin_popcount(group2) + (pOdd ? 1 : 0)) % 2 == 1;
  facility = (bits >> 17) & 0xFF;
  card = (bits >> 1) & 0xFFFF;
  return evenOk && oddOk;
}

// osdp_KEYPAD: reader number, digit count, then one byte per key. Digits are
// ASCII '0'-'9'; '*' is sent as 0x7F and '#' as 0x0D. Returns how many keys
// were written to `out` (as '0'-'9', '*', '#'); unknown codes are skipped.
inline size_t decodeKeypad(const Packet& p, char* out, size_t cap) {
  if (p.code != REPLY_KEYPAD || p.dataLen < 2) return 0;
  size_t n = p.data[1];
  if (n > p.dataLen - 2) n = p.dataLen - 2;
  size_t w = 0;
  for (size_t i = 0; i < n && w < cap; i++) {
    uint8_t k = p.data[2 + i];
    if (k >= '0' && k <= '9') out[w++] = (char)k;
    else if (k == 0x7F) out[w++] = '*';
    else if (k == 0x0D) out[w++] = '#';
  }
  return w;
}

inline const char* nakReason(uint8_t code) {
  switch (code) {
    case 0x01: return "bad checksum/CRC";
    case 0x02: return "bad command length";
    case 0x03: return "unknown command";
    case 0x04: return "unexpected sequence number";
    case 0x05: return "security block not supported";
    case 0x06: return "encrypted communication required";
    case 0x07: return "biometric type not supported";
    case 0x08: return "biometric format not supported";
    case 0x09: return "unable to process command record";
    default: return "unknown NAK code";
  }
}

// ---- Command payload builders ---------------------------------------------

enum LedColor : uint8_t { BLACK = 0, RED = 1, GREEN = 2, AMBER = 3, BLUE = 4 };

// osdp_LED, temporary override: `color` on for `onTenths`, off for
// `offTenths` (100 ms units), repeating for `durationTenths`, then back to
// the reader's permanent state. 14 bytes.
inline size_t ledTemporary(uint8_t* out, uint8_t color, uint8_t onTenths, uint8_t offTenths,
                           uint16_t durationTenths, uint8_t reader = 0, uint8_t led = 0) {
  out[0] = reader;
  out[1] = led;
  out[2] = 0x02;  // temporary: set state and start timer
  out[3] = onTenths;
  out[4] = offTenths;
  out[5] = color;
  out[6] = BLACK;
  out[7] = (uint8_t)(durationTenths & 0xFF);
  out[8] = (uint8_t)(durationTenths >> 8);
  out[9] = 0x00;  // permanent: no change
  out[10] = 0;
  out[11] = 0;
  out[12] = 0;
  out[13] = 0;
  return 14;
}

// osdp_LED, permanent state: a steady `color` (BLACK = off). Also cancels
// any temporary flash so the new state shows at once. 14 bytes.
inline size_t ledPermanent(uint8_t* out, uint8_t color, uint8_t reader = 0, uint8_t led = 0) {
  out[0] = reader;
  out[1] = led;
  out[2] = 0x01;  // temporary: cancel, show the permanent state
  for (int i = 3; i <= 8; i++) out[i] = 0;
  out[9] = 0x01;  // permanent: set
  out[10] = 1;    // on time (any non-zero with off time 0 = steady)
  out[11] = 0;    // off time
  out[12] = color;
  out[13] = BLACK;
  return 14;
}

// osdp_BUZ with the default tone. 5 bytes.
inline size_t buzzer(uint8_t* out, uint8_t onTenths, uint8_t offTenths, uint8_t count, uint8_t reader = 0) {
  out[0] = reader;
  out[1] = 0x02;  // default tone
  out[2] = onTenths;
  out[3] = offTenths;
  out[4] = count;
  return 5;
}

}  // namespace osdp
