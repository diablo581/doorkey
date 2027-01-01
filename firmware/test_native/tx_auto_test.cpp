// Host-side tests for firmware/src/tx_auto.h (no Arduino needed). From firmware/:
//   g++ -std=c++17 -Wall -Wextra -Isrc test_native/tx_auto_test.cpp -o /tmp/tx_auto_test && /tmp/tx_auto_test
#include <cstdio>
#include "tx_auto.h"

using namespace txauto;
static int failures = 0;
#define CHECK(c) do { if (!(c)) { std::printf("FAIL line %d: %s (level %d)\n", __LINE__, #c, s.a.level); failures++; } } while (0)

// A board whose clock is stepped ten seconds at a time.
struct Sim {
  Auto a;
  uint32_t now;
  uint32_t upSince;
  bool wifi = true, server = true, ap = false;
  int rssi, apRssi = 0, highest = START_IDX, lowest = START_IDX;
  explicit Sim(int r, uint32_t start = 5000) : now(start), upSince(start), rssi(r) { a.reset(now); }
  void run(uint32_t ms) {
    for (uint32_t t = 0; t < ms; t += 10000) {
      now += 10000;
      a.tick(now, {wifi, server, rssi, server ? now - upSince : 0, ap, true, apRssi});
      if (a.level < highest) highest = a.level;
      if (a.level > lowest) lowest = a.level;
    }
  }
  void down(bool wifiToo) { if (server) a.onDrop(now); server = false; if (wifiToo) wifi = false; }
  void up() { wifi = server = true; upSince = now; }
  void blip() { down(true); run(30000); up(); }
};

int main() {
  { Sim s(-60); CHECK(s.a.level == START_IDX); s.run(24 * HOUR); CHECK(s.highest == START_IDX && s.lowest == START_IDX); }
  // Strong signal: one level per ten steady minutes, down to the lowest.
  { Sim s(-45); s.run(9 * MINUTE); CHECK(s.a.level == START_IDX); s.run(2 * MINUTE); CHECK(s.a.level == 3);
    s.run(5 * MINUTE); CHECK(s.a.level == 3); s.run(HOUR); CHECK(s.a.level == LEVEL_COUNT - 1); }
  // A drop right after a step down undoes it, and it isn't retried for hours.
  { Sim s(-45); s.run(11 * MINUTE); CHECK(s.a.level == 3); s.blip(); CHECK(s.a.level == START_IDX);
    s.run(5 * HOUR); CHECK(s.a.level == START_IDX); s.run(2 * HOUR); CHECK(s.a.level > START_IDX); }
  // Single drops change nothing; three close together raise one level only.
  { Sim s(-60); for (int i = 0; i < 6; i++) { s.blip(); s.run(HOUR); } CHECK(s.highest == START_IDX);
    s.blip(); s.run(MINUTE); s.blip(); s.run(MINUTE); CHECK(s.a.level == START_IDX); s.blip(); CHECK(s.a.level == RAISED_IDX);
    s.run(25 * MINUTE); CHECK(s.a.level == RAISED_IDX); s.run(10 * MINUTE); CHECK(s.a.level == START_IDX); CHECK(s.highest == RAISED_IDX); }
  // Raising didn't help: back to 15 and left there. Never maximum.
  { Sim s(-60); for (int i = 0; i < 40; i++) { s.blip(); s.run(3 * MINUTE); } CHECK(s.a.level == START_IDX); CHECK(s.highest == RAISED_IDX); }
  // Weak signal: 17, and back once it recovers. A brief dip is ignored.
  { Sim s(-80); s.run(MINUTE); CHECK(s.a.level == RAISED_IDX); s.run(5 * HOUR); CHECK(s.highest == RAISED_IDX && s.a.level == RAISED_IDX);
    s.rssi = -60; s.run(HOUR); CHECK(s.a.level == START_IDX); }
  { Sim s(-62); s.run(5 * MINUTE); s.rssi = -85; s.run(MINUTE); s.rssi = -62; s.run(HOUR); CHECK(s.highest == START_IDX); }
  // Can't join Wi-Fi: maximum after five minutes (before the ten-minute restart), then held.
  { Sim s(-70); s.run(HOUR); s.down(true); s.run(4 * MINUTE); CHECK(s.a.level == START_IDX); s.run(2 * MINUTE); CHECK(s.a.level == MAX_IDX);
    s.up(); s.run(HOUR); CHECK(s.a.level == MAX_IDX); s.run(2 * HOUR); CHECK(s.a.level == START_IDX); }
  // Server outage with Wi-Fi up: comes back down soon after.
  { Sim s(-60); s.down(false); s.run(30 * MINUTE); CHECK(s.a.level == MAX_IDX); s.up(); s.run(25 * MINUTE); CHECK(s.a.level == START_IDX); }
  // Dropping at maximum doesn't get stuck there.
  { Sim s(-60); s.down(true); s.run(6 * MINUTE); s.up(); CHECK(s.a.level == MAX_IDX);
    for (int i = 0; i < 3; i++) { s.run(2 * MINUTE); s.blip(); } CHECK(s.a.level == START_IDX); }
  // Joined only at maximum while unclaimed.
  { Sim s(-70); s.a.forceMax(s.now); s.run(HOUR); CHECK(s.a.level == MAX_IDX); }
  // Mist: a bad figure never raises above 15, but blocks and undoes steps down.
  { Sim s(-45); s.ap = true; s.apRssi = -93; s.run(24 * HOUR); CHECK(s.highest == START_IDX && s.lowest == START_IDX); }
  { Sim s(-45); s.run(11 * MINUTE); CHECK(s.a.level == 3); s.ap = true; s.apRssi = -80; s.run(MINUTE); CHECK(s.a.level == START_IDX);
    s.run(HOUR); CHECK(s.a.level == START_IDX); }
  { Sim s(-45); s.ap = true; s.apRssi = -43; s.run(HOUR); CHECK(s.a.level == LEVEL_COUNT - 1); }
  // Signal fades after stepping down: back up to 15, no further.
  { Sim s(-45); s.run(2 * HOUR); s.rssi = -68; s.run(HOUR); CHECK(s.a.level == START_IDX); CHECK(s.highest == START_IDX); }
  // Across the 49-day millis() wrap.
  { Sim s(-45, 0xFFFFFFFFu - 5 * MINUTE); s.run(9 * MINUTE); CHECK(s.a.level == START_IDX); s.run(HOUR); CHECK(s.a.level == LEVEL_COUNT - 1); CHECK(s.highest == START_IDX); }
  std::printf(failures ? "%d FAILED\n" : "all passed\n", failures);
  return failures ? 1 : 0;
}
