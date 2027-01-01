#pragma once
// Counts separate connection problems, to decide when an access point isn't
// working for this board. No Arduino calls in here, so it can be tested on a
// computer (test_native/link_trouble_test.cpp).
//
// One disconnect shows up several times within seconds: the broker session
// ends, Wi-Fi is lost, the first reconnect fails. Counted one by one, the
// daily disconnect every access point does would look like repeated trouble and
// move the board to a weaker access point. So anything within SAME_INCIDENT_MS
// of the last counted problem belongs to it. A link that keeps failing still
// adds one every SAME_INCIDENT_MS.
#include <stdint.h>

class LinkTrouble {
 public:
  static const int COUNT = 3;
  static const uint32_t WINDOW_MS = 20UL * 60UL * 1000UL;
  static const uint32_t SAME_INCIDENT_MS = 60UL * 1000UL;

  void note(uint32_t now) {
    if (held_ > 0 && now - times_[held_ - 1] < SAME_INCIDENT_MS) return;
    if (held_ == COUNT) {
      for (int i = 1; i < COUNT; i++) times_[i - 1] = times_[i];
      held_--;
    }
    times_[held_++] = now;
  }

  // COUNT separate problems within the window.
  bool repeated(uint32_t now) const { return held_ == COUNT && now - times_[0] <= WINDOW_MS; }

 private:
  uint32_t times_[COUNT] = {}; // oldest first
  int held_ = 0;
};
