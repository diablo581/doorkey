// g++ -std=c++17 -Ifirmware/src firmware/test_native/link_trouble_test.cpp -o /tmp/t && /tmp/t
#include <cstdio>
#include <cstdlib>

#include "link_trouble.h"

#define CHECK(c) do { if (!(c)) { printf("FAILED line %d: %s\n", __LINE__, #c); exit(1); } } while (0)

const uint32_t S = 1000, MIN = 60 * S;

int main() {
  { // the daily disconnect: lost session, failed connect, lost Wi-Fi in seconds
    LinkTrouble t;
    uint32_t now = 100 * MIN;
    t.note(now); t.note(now + S); t.note(now + S); t.note(now + 18 * S);
    CHECK(!t.repeated(now + 20 * S));
  }
  { // three separate drops in 20 minutes
    LinkTrouble t;
    t.note(1 * MIN); t.note(8 * MIN);
    CHECK(!t.repeated(8 * MIN));
    t.note(15 * MIN);
    CHECK(t.repeated(15 * MIN));
    CHECK(!t.repeated(22 * MIN)); // the first is too old
  }
  { // a link that keeps failing every 10 seconds
    LinkTrouble t;
    uint32_t at = 0;
    for (uint32_t s = 5; s < 600; s += 10) { t.note(s * S); if (!at && t.repeated(s * S)) at = s; }
    CHECK(at >= 120 && at < 150);
  }
  { // drops hours apart never add up; the clock wrapping doesn't matter
    LinkTrouble t;
    for (int i = 0; i < 10; i++) { t.note(i * 240 * MIN); CHECK(!t.repeated(i * 240 * MIN)); }
    LinkTrouble w;
    uint32_t start = 0u - 5 * MIN;
    w.note(start); w.note(start + 4 * MIN); w.note(start + 8 * MIN);
    CHECK(w.repeated(start + 8 * MIN));
  }
  printf("link_trouble: all passed\n");
}
