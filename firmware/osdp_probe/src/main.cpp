// OSDP reader bench probe.
//
// Finds an OSDP reader on the RS-485 bus (tries the common baud rates, at
// the default address 0 and then the broadcast address), prints what the
// reader says about itself, then polls it and prints every card read and
// keypress. Each card read flashes the reader's LED green and beeps, which
// proves the link works in both directions.
//
// Serial monitor (115200) commands:
//   s  scan again        l  LED test (red, green, amber, blue)
//   b  beep              i  ask the reader for its ID and capabilities again
//   a  find the reader's real address (when it only answered the broadcast)
//   ?  link statistics
//
// Nothing here talks to the backend or the network.

#include <Arduino.h>
#include "osdp.h"
#include "osdp_cp.h"

#ifndef OSDP_RX_PIN
#define OSDP_RX_PIN 26
#endif
#ifndef OSDP_TX_PIN
#define OSDP_TX_PIN 27
#endif
#ifndef OSDP_DE_PIN
#define OSDP_DE_PIN 32
#endif

static OsdpControlPanel cp;
static const uint32_t BAUDS[] = {9600, 19200, 38400, 57600, 115200};
static bool scanning = false;
static bool gotScanReply = false;
static uint8_t scanReplyAddr = 0;

static void printHex(const uint8_t* d, size_t n) {
  for (size_t i = 0; i < n; i++) Serial.printf("%02X", d[i]);
}

static void printU64(uint64_t v) {
  char buf[24];
  snprintf(buf, sizeof(buf), "%llu", (unsigned long long)v);
  Serial.print(buf);
}

static const char* capName(uint8_t fn) {
  switch (fn) {
    case 1: return "contact status monitoring";
    case 2: return "output control";
    case 3: return "card data format";
    case 4: return "reader LED control";
    case 5: return "reader audible output";
    case 6: return "reader text output";
    case 7: return "time keeping";
    case 8: return "check character support";
    case 9: return "communication security";
    case 10: return "receive buffer size";
    case 11: return "largest combined message";
    case 12: return "smart card support";
    case 13: return "readers";
    case 14: return "biometrics";
    case 15: return "secure PIN entry";
    case 16: return "OSDP version";
    default: return "?";
  }
}

static void feedback(bool good) {
  uint8_t buf[16];
  size_t n = osdp::ledTemporary(buf, good ? osdp::GREEN : osdp::RED, 2, 0, 15);
  cp.queueCommand(osdp::CMD_LED, buf, n);
  n = osdp::buzzer(buf, good ? 1 : 3, 1, good ? 1 : 2);
  cp.queueCommand(osdp::CMD_BUZ, buf, n);
}

static void handleCard(const osdp::Packet& p) {
  osdp::RawCard c;
  if (!osdp::decodeRaw(p, c)) {
    Serial.print("[card] malformed osdp_RAW: ");
    printHex(p.data, p.dataLen);
    Serial.println();
    return;
  }
  Serial.printf("[card] reader %u, format 0x%02X (%s), %u bits, data ", c.reader, c.format,
                c.format == 0x01 ? "Wiegand" : c.format == 0x00 ? "raw" : "?", c.bitCount);
  printHex(c.bytes, c.byteCount);
  Serial.println();

  uint64_t bits;
  if (osdp::rawBitsToU64(c, bits)) {
    Serial.print("       as integer: ");
    printU64(bits);
    Serial.printf(" (0x%llX)\n", (unsigned long long)bits);
    if (c.bitCount == 26) {
      uint32_t fc;
      uint64_t cn;
      bool ok = osdp::decodeH10301(bits, fc, cn);
      Serial.printf("       26-bit HID Prox: facility %u, card ", fc);
      printU64(cn);
      Serial.printf(", parity %s -> credential value \"%u-", ok ? "OK" : "BAD", fc);
      printU64(cn);
      Serial.println("\"");
      feedback(ok);
      return;
    }
  }
  Serial.println("       (not a 26-bit frame - format not decoded yet; note the bit count and data above)");
  feedback(true);
}

static void onReply(const osdp::Packet& p) {
  if (scanning) {
    gotScanReply = true;
    scanReplyAddr = p.pdAddress();
  }
  switch (p.code) {
    case osdp::REPLY_ACK:
      break;  // routine answer to POLL/LED/BUZ
    case osdp::REPLY_PDID: {
      osdp::PdId id;
      if (osdp::decodePdId(p, id)) {
        Serial.printf("[id] vendor code %06lX, model %u, version %u, serial %lu (0x%08lX), firmware %u.%u.%u\n",
                      (unsigned long)id.vendor, id.model, id.version,
                      (unsigned long)id.serial, (unsigned long)id.serial, id.fwMajor, id.fwMinor, id.fwBuild);
      }
      break;
    }
    case osdp::REPLY_PDCAP:
      Serial.println("[cap] function / compliance / count:");
      for (size_t i = 0; i + 2 < p.dataLen; i += 3) {
        Serial.printf("      %2u %-28s %3u %3u\n", p.data[i], capName(p.data[i]), p.data[i + 1], p.data[i + 2]);
      }
      break;
    case osdp::REPLY_RAW:
      handleCard(p);
      break;
    case osdp::REPLY_FMT:
      Serial.print("[card] osdp_FMT (formatted/ASCII card data): ");
      for (size_t i = 0; i < p.dataLen; i++) Serial.write(isprint(p.data[i]) ? p.data[i] : '.');
      Serial.println();
      break;
    case osdp::REPLY_KEYPAD: {
      char keys[32];
      size_t n = osdp::decodeKeypad(p, keys, sizeof(keys));
      Serial.print("[keypad] ");
      Serial.write((const uint8_t*)keys, n);
      Serial.println();
      break;
    }
    case osdp::REPLY_NAK: {
      uint8_t r = p.dataLen ? p.data[0] : 0;
      Serial.printf("[nak] code 0x%02X: %s\n", r, osdp::nakReason(r));
      if (r == 0x05 || r == 0x06) {
        Serial.println("      The reader wants OSDP Secure Channel, which this probe doesn't do yet.");
      }
      break;
    }
    case osdp::REPLY_BUSY:
      break;
    case osdp::REPLY_LSTATR:
    case osdp::REPLY_ISTATR:
    case osdp::REPLY_RSTATR:
    case osdp::REPLY_OSTATR:
      Serial.printf("[status] reply 0x%02X: ", p.code);
      printHex(p.data, p.dataLen);
      Serial.println();
      break;
    case osdp::REPLY_CCRYPT:
      Serial.println("[secure] reader started a Secure Channel handshake - not supported yet");
      break;
    default:
      Serial.printf("[reply] code 0x%02X, %u bytes: ", p.code, (unsigned)p.dataLen);
      printHex(p.data, p.dataLen);
      Serial.println();
  }
}

static void askIdentity() {
  uint8_t zero = 0;
  cp.queueCommand(osdp::CMD_ID, &zero, 1);
  cp.queueCommand(osdp::CMD_CAP, &zero, 1);
}

// Blocking scan (fine for a bench tool): at each baud rate, ask address 0
// and then broadcast for an ID, giving each try about a second.
static bool scan() {
  scanning = true;
  bool found = false;
  for (uint32_t baud : BAUDS) {
    for (uint8_t addr : {(uint8_t)0, osdp::ADDR_BROADCAST}) {
      Serial.printf("[scan] %lu baud, address %s ... ", (unsigned long)baud,
                    addr == osdp::ADDR_BROADCAST ? "broadcast (0x7F)" : "0");
      cp.reconfigure(baud, addr);
      gotScanReply = false;
      uint8_t zero = 0;
      cp.queueCommand(osdp::CMD_ID, &zero, 1);
      uint32_t start = millis();
      while (!gotScanReply && millis() - start < 1200) {
        cp.service();
        delay(1);
      }
      if (gotScanReply) {
        uint8_t realAddr = scanReplyAddr == osdp::ADDR_BROADCAST ? addr : scanReplyAddr;
        if (realAddr == osdp::ADDR_BROADCAST) Serial.println("answered the broadcast (its own address is hidden - press a to find it)");
        else Serial.printf("reply from address %u\n", realAddr);
        cp.reconfigure(baud, realAddr);
        found = true;
        break;
      }
      Serial.println("nothing");
    }
    if (found) break;
  }
  scanning = false;
  if (!found) {
    const auto& s = cp.stats();
    Serial.println("[scan] no reader answered.");
    Serial.printf("       bytes that failed CRC: %lu packets, bad length: %lu\n", (unsigned long)s.badCheck,
                  (unsigned long)s.badLength);
    Serial.println("       Check: reader powered and in OSDP mode; ESP32 TX -> module DI/TXD,");
    Serial.println("       ESP32 RX <- module RO/RXD (swap these two first); DE+RE -> DE pin;");
    Serial.println("       A/B swapped (harmless - try it); common ground between all three.");
  } else {
    askIdentity();
  }
  return found;
}

// A reader that answers the broadcast address replies as 0x7F too, which
// hides its real address. Ask each address 0..126 in turn at the current
// baud rate (about 40 s worst case) and switch to the one that answers.
static void addressSweep() {
  uint32_t baud = cp.config().baud;
  Serial.printf("[addr] sweeping addresses 0-126 at %lu baud ...\n", (unsigned long)baud);
  scanning = true;
  for (int a = 0; a < 0x7F; a++) {
    cp.reconfigure(baud, (uint8_t)a);
    gotScanReply = false;
    cp.queueCommand(osdp::CMD_POLL);
    uint32_t start = millis();
    while (!gotScanReply && millis() - start < 300) {
      cp.service();
      delay(1);
    }
    if (gotScanReply) {
      scanning = false;
      Serial.printf("[addr] reader answers at address %d - polling it there now\n", a);
      return;
    }
  }
  scanning = false;
  Serial.println("[addr] no individual address answered - staying on broadcast");
  cp.reconfigure(baud, osdp::ADDR_BROADCAST);
}

static void ledTest() {
  uint8_t buf[16];
  for (uint8_t color : {osdp::RED, osdp::GREEN, osdp::AMBER, osdp::BLUE}) {
    size_t n = osdp::ledTemporary(buf, color, 5, 0, 5);
    cp.queueCommand(osdp::CMD_LED, buf, n);
  }
  Serial.println("[led] queued red, green, amber, blue (the reader may show them too fast to see each)");
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println();
  Serial.println("=== OSDP reader probe ===");
  Serial.printf("UART2: RX=G%d  TX=G%d  DE=G%d\n", OSDP_RX_PIN, OSDP_TX_PIN, OSDP_DE_PIN);

  OsdpControlPanel::Config cfg;
  cfg.port = &Serial2;
  cfg.rxPin = OSDP_RX_PIN;
  cfg.txPin = OSDP_TX_PIN;
  cfg.dePin = OSDP_DE_PIN;
#ifdef OSDP_MANUAL_DE
  cfg.manualDirection = true;
#endif
  cp.onReply = onReply;
  cp.onOnlineChange = [](bool on) { Serial.printf("[link] reader %s\n", on ? "ONLINE" : "OFFLINE"); };
  cp.begin(cfg);
  scan();
}

void loop() {
  cp.service();

  if (Serial.available()) {
    char c = Serial.read();
    if (c == 's') scan();
    else if (c == 'a') addressSweep();
    else if (c == 'l') ledTest();
    else if (c == 'b') {
      uint8_t buf[8];
      cp.queueCommand(osdp::CMD_BUZ, buf, osdp::buzzer(buf, 2, 2, 2));
    } else if (c == 'i') askIdentity();
    else if (c == '?') {
      const auto& s = cp.stats();
      Serial.printf("[stats] %lu baud addr %u | sent %lu replies %lu timeouts %lu badCRC %lu badLen %lu "
                    "wrongSeq %lu NAKs %lu | %s, last reply %lu ms ago\n",
                    (unsigned long)cp.config().baud, cp.config().address, (unsigned long)s.sent,
                    (unsigned long)s.replies, (unsigned long)s.timeouts, (unsigned long)s.badCheck,
                    (unsigned long)s.badLength, (unsigned long)s.wrongSeq, (unsigned long)s.naks,
                    cp.online() ? "online" : "offline", (unsigned long)cp.lastReplyAgeMs());
    }
  }
}
