// Host-side tests for firmware/src/osdp.h (no Arduino needed). From firmware/:
//   g++ -std=c++17 -Wall -Wextra -Isrc test_native/osdp_test.cpp -o /tmp/osdp_test && /tmp/osdp_test
#include <cstdio>
#include <string>
#include <utility>
#include <vector>
#include "osdp.h"

using namespace osdp;
static int failures = 0;
#define CHECK(c) do { if (!(c)) { std::printf("FAIL %s:%d  %s\n", __FILE__, __LINE__, #c); failures++; } } while (0)

static std::vector<Parser::Result> feedAll(Parser& p, const std::vector<uint8_t>& bytes, int* packets = nullptr) {
  std::vector<Parser::Result> out;
  for (uint8_t b : bytes) {
    auto r = p.feed(b);
    if (r != Parser::NONE) out.push_back(r);
    if (r == Parser::PACKET && packets) (*packets)++;
  }
  return out;
}

// Builds a reply the way a reader would (address bit 7 set, CRC).
static std::vector<uint8_t> reply(uint8_t addr, uint8_t sqn, uint8_t code, std::vector<uint8_t> data) {
  uint8_t buf[MAX_PACKET];
  size_t n = buildCommand(buf, sizeof(buf), addr, sqn, code, data.data(), data.size());
  buf[1] = addr | ADDR_REPLY_BIT;
  uint16_t crc = crc16(buf, n - 2);
  buf[n - 2] = crc & 0xFF;
  buf[n - 1] = crc >> 8;
  return std::vector<uint8_t>(buf, buf + n);
}

// 26-bit H10301 frame for facility/card, with correct parity, packed MSB-first.
static std::vector<uint8_t> h10301Bytes(uint32_t fc, uint32_t cn, bool breakParity = false) {
  uint32_t data24 = ((fc & 0xFF) << 16) | (cn & 0xFFFF);
  uint32_t hi12 = data24 >> 12, lo12 = data24 & 0xFFF;
  uint32_t pEven = __builtin_popcount(hi12) % 2;          // makes the top 13 bits even
  uint32_t pOdd = (__builtin_popcount(lo12) % 2) ? 0 : 1;  // makes the bottom 13 bits odd
  if (breakParity) pOdd ^= 1;
  uint32_t frame = (pEven << 25) | (data24 << 1) | pOdd;
  uint32_t left = frame << 6;  // 26 bits left-justified in 32
  return {uint8_t(left >> 24), uint8_t(left >> 16), uint8_t(left >> 8), uint8_t(left)};
}

int main() {
  // CRC-16/AUG-CCITT check value, which is what OSDP's CRC is.
  const uint8_t check[] = {'1', '2', '3', '4', '5', '6', '7', '8', '9'};
  CHECK(crc16(check, 9) == 0xE5CC);

  // Worked examples from the OSDP spec's Annex E (as quoted in the Rust
  // `osdp` crate's tests): CRC bytes are sent least-significant first.
  {
    const uint8_t comset[] = {0x53, 0x7F, 0x0D, 0x00, 0x04, 0x6E, 0x00, 0x80, 0x25, 0x00, 0x00};
    uint16_t c = crc16(comset, sizeof(comset));
    CHECK((c & 0xFF) == 0x6E && (c >> 8) == 0x38);
    uint8_t idPkt[16];
    uint8_t zero = 0;
    size_t idLen = buildCommand(idPkt, sizeof(idPkt), 0, 0, CMD_ID, &zero, 1);
    CHECK(idLen == 9 && idPkt[7] == 0xC0 && idPkt[8] == 0x66);
  }

  // osdp_POLL to address 0, sequence 0.
  uint8_t pkt[32];
  size_t n = buildCommand(pkt, sizeof(pkt), 0, 0, CMD_POLL, nullptr, 0);
  CHECK(n == 8);
  CHECK(pkt[0] == 0x53 && pkt[1] == 0x00 && pkt[2] == 0x08 && pkt[3] == 0x00 && pkt[4] == 0x04 && pkt[5] == 0x60);
  std::printf("POLL addr0 sqn0: ");
  for (size_t i = 0; i < n; i++) std::printf("%02X ", pkt[i]);
  std::printf("\n");

  // Sequence numbers: 0 only at start, then 1,2,3,1...
  CHECK(nextSqn(0) == 1 && nextSqn(1) == 2 && nextSqn(2) == 3 && nextSqn(3) == 1);

  // Too-small buffer.
  uint8_t tiny[8];
  CHECK(buildCommand(tiny, 7, 0, 0, CMD_POLL, nullptr, 0) == 0);

  // A reply round-trips through the parser.
  {
    Parser p;
    int pk = 0;
    feedAll(p, reply(0, 1, REPLY_ACK, {}), &pk);
    CHECK(pk == 1);
    CHECK(p.packet().isReply() && p.packet().pdAddress() == 0 && p.packet().sqn == 1);
    CHECK(p.packet().code == REPLY_ACK && p.packet().dataLen == 0);
  }

  // Line noise and a 0xFF mark byte before SOM are skipped.
  {
    Parser p;
    std::vector<uint8_t> bytes = {0x00, 0xFF, 0x12, 0xFF};
    auto r = reply(5, 2, REPLY_ACK, {});
    bytes.insert(bytes.end(), r.begin(), r.end());
    int pk = 0;
    feedAll(p, bytes, &pk);
    CHECK(pk == 1 && p.packet().pdAddress() == 5);
  }

  // A corrupted packet reports BAD_CHECK, and a good one right after still parses.
  {
    Parser p;
    auto bad = reply(0, 1, REPLY_ACK, {});
    bad[5] ^= 0x01;
    auto good = reply(0, 2, REPLY_NAK, {0x03});
    std::vector<uint8_t> bytes = bad;
    bytes.insert(bytes.end(), good.begin(), good.end());
    int pk = 0;
    auto res = feedAll(p, bytes, &pk);
    CHECK(!res.empty() && res[0] == Parser::BAD_CHECK);
    CHECK(pk == 1 && p.packet().code == REPLY_NAK && p.packet().dataLen == 1 && p.packet().data[0] == 0x03);
    CHECK(std::string(nakReason(0x03)) == "unknown command");
  }

  // A bogus length field is rejected without swallowing what follows.
  {
    Parser p;
    std::vector<uint8_t> bytes = {0x53, 0x80, 0x02, 0x00, 0x04};  // LEN = 2, impossible
    auto good = reply(0, 3, REPLY_ACK, {});
    bytes.insert(bytes.end(), good.begin(), good.end());
    int pk = 0;
    auto res = feedAll(p, bytes, &pk);
    CHECK(!res.empty() && res[0] == Parser::BAD_LENGTH);
    CHECK(pk == 1 && p.packet().sqn == 3);
  }

  // 8-bit checksum mode parses too.
  {
    std::vector<uint8_t> b = {0x53, 0x80, 0x07, 0x00, 0x01, 0x40};
    b.push_back(checksum8(b.data(), b.size()));
    Parser p;
    int pk = 0;
    feedAll(p, b, &pk);
    CHECK(pk == 1 && !p.packet().useCrc && p.packet().sqn == 1 && p.packet().code == REPLY_ACK);
  }

  // Our own command echoed back parses, but isn't a reply.
  {
    Parser p;
    int pk = 0;
    feedAll(p, std::vector<uint8_t>(pkt, pkt + n), &pk);
    CHECK(pk == 1 && !p.packet().isReply());
  }

  // Security block with a MAC (SCS_16): data excludes the SCB and the 4-byte MAC.
  {
    std::vector<uint8_t> b = {0x53, 0x80, 0, 0, 0x04 | 0x08 | 0x01, 0x02, 0x16, 0x40, 0xAA, 0xBB, 0xCC, 0xDD};
    size_t total = b.size() + 2;
    b[2] = total & 0xFF;
    uint16_t crc = crc16(b.data(), b.size());
    b.push_back(crc & 0xFF);
    b.push_back(crc >> 8);
    Parser p;
    int pk = 0;
    feedAll(p, b, &pk);
    CHECK(pk == 1 && p.packet().hasScb && p.packet().scbType == 0x16 && p.packet().code == 0x40 &&
          p.packet().dataLen == 0);
  }

  // osdp_PDID.
  {
    Parser p;
    int pk = 0;
    feedAll(p, reply(0, 1, REPLY_PDID, {0x0A, 0x0B, 0x0C, 7, 2, 0x78, 0x56, 0x34, 0x12, 1, 4, 9}), &pk);
    PdId id;
    CHECK(pk == 1 && decodePdId(p.packet(), id));
    CHECK(id.vendor == 0x0C0B0A && id.model == 7 && id.version == 2 && id.serial == 0x12345678);
    CHECK(id.fwMajor == 1 && id.fwMinor == 4 && id.fwBuild == 9);
  }

  // osdp_RAW carrying a 26-bit Prox card decodes to the same facility/card
  // a Wiegand reader of the same card produces.
  {
    auto bytes = h10301Bytes(12, 4821);
    std::vector<uint8_t> data = {0x00, 0x01, 26, 0x00};
    data.insert(data.end(), bytes.begin(), bytes.end());
    Parser p;
    int pk = 0;
    feedAll(p, reply(0, 2, REPLY_RAW, data), &pk);
    RawCard c;
    CHECK(pk == 1 && decodeRaw(p.packet(), c));
    CHECK(c.reader == 0 && c.format == 1 && c.bitCount == 26 && c.byteCount == 4);
    uint64_t bits;
    CHECK(rawBitsToU64(c, bits));
    uint32_t fc;
    uint64_t cn;
    CHECK(decodeH10301(bits, fc, cn));
    CHECK(fc == 12 && cn == 4821);

    auto badBytes = h10301Bytes(12, 4821, true);
    RawCard c2 = c;
    c2.bytes = badBytes.data();
    CHECK(rawBitsToU64(c2, bits));
    CHECK(!decodeH10301(bits, fc, cn));
  }

  // Edge values decode.
  for (auto fcCn : std::vector<std::pair<uint32_t, uint32_t>>{{255, 65535}, {0, 0}, {1, 1}}) {
    auto bytes = h10301Bytes(fcCn.first, fcCn.second);
    RawCard c;
    c.bitCount = 26;
    c.bytes = bytes.data();
    c.byteCount = 4;
    uint64_t bits;
    uint32_t fc;
    uint64_t cn;
    CHECK(rawBitsToU64(c, bits) && decodeH10301(bits, fc, cn) && fc == fcCn.first && cn == fcCn.second);
  }

  // A RAW claiming more bits than it carries is rejected.
  {
    Parser p;
    int pk = 0;
    feedAll(p, reply(0, 1, REPLY_RAW, {0, 1, 40, 0, 0xFF, 0xFF}), &pk);
    RawCard c;
    CHECK(pk == 1 && !decodeRaw(p.packet(), c));
  }

  // osdp_KEYPAD: '*' is 0x7F and '#' is 0x0D on the wire.
  {
    Parser p;
    int pk = 0;
    feedAll(p, reply(0, 1, REPLY_KEYPAD, {0, 4, '1', '9', 0x7F, 0x0D}), &pk);
    char keys[8];
    size_t k = decodeKeypad(p.packet(), keys, sizeof(keys));
    CHECK(pk == 1 && k == 4 && keys[0] == '1' && keys[1] == '9' && keys[2] == '*' && keys[3] == '#');
  }

  // Command payloads have the lengths OSDP specifies.
  {
    uint8_t b[16];
    CHECK(ledTemporary(b, GREEN, 2, 0, 15) == 14 && b[2] == 0x02 && b[5] == GREEN && b[7] == 15 && b[9] == 0);
    CHECK(buzzer(b, 1, 1, 2) == 5 && b[1] == 0x02 && b[4] == 2);
    CHECK(ledPermanent(b, RED) == 14 && b[2] == 0x01 && b[9] == 0x01 && b[10] == 1 && b[11] == 0 && b[12] == RED);
  }

  std::printf(failures ? "%d FAILED\n" : "all osdp tests passed\n", failures);
  return failures ? 1 : 0;
}
