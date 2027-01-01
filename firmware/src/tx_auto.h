#pragma once
// Decides the Wi-Fi transmit level for a controller set to "auto". No
// Arduino calls in here, so it can be tested on a computer
// (test_native/tx_auto_test.cpp); main.cpp feeds it and applies the result.
//
// Starts at 15 dBm, where field boards hold their connection best (they
// dropped more at maximum). From there:
//  - Lower, one level at a time, while the signal is strong and the link has
//    been steady. A drop soon after a step down undoes that step.
//  - Higher, one level (17), after repeated drops or when the access point
//    is heard weakly. If that doesn't help either, back to 15 for a while.
//  - Maximum only when the server can't be reached at all.
// The board can't measure how well the access point hears it. Mist's figure
// for that has been wrong before, so it may hold a step down or undo one,
// but never raises power above 15.
#include <stdint.h>

namespace txauto {

const float LEVEL_DBM[] = {19.5f, 17.0f, 15.0f, 13.0f, 11.0f, 8.5f};
const int LEVEL_COUNT = sizeof(LEVEL_DBM) / sizeof(LEVEL_DBM[0]);
const int MAX_IDX = 0;
const int RAISED_IDX = 1; // as high as drops or a weak signal may take it
const int START_IDX = 2;

const uint32_t MINUTE = 60UL * 1000UL;
const uint32_t HOUR = 60UL * MINUTE;
const uint32_t CHECK_MS = MINUTE;
const uint32_t STEADY_MS = 10 * MINUTE;      // link steady this long before a step down
const uint32_t BLAME_MS = 15 * MINUTE;       // a drop this soon after a step down undoes it
const uint32_t DROP_WINDOW_MS = 20 * MINUTE; // this many drops inside this window = repeated
const int REPEATED_DROPS = 3;
const uint32_t RAISED_HOLD_MS = 30 * MINUTE; // stay raised at least this long
// Less than WIFI_DOWN_RESTART_MS (10 min) in main.cpp, or the board would
// restart at 15 dBm before maximum was ever tried.
const uint32_t UNREACHABLE_MS = 5 * MINUTE;
const uint32_t RESCUE_HOLD_MS = 2 * HOUR;    // after maximum was needed to join Wi-Fi
const uint32_t RELEARN_MS = 6 * HOUR;        // how long a "that didn't work" is remembered

const float TARGET_RSSI = -62.0f; // each dB above this is a dB that could be spared, from maximum
const float RAISE_MARGIN_DB = 3.0f;
const float WEAK_RSSI = -75.0f;
const float WEAK_CLEAR_RSSI = -71.0f;
const int TARGET_AP_RSSI = -67;
const int LOW_AP_RSSI = -72;

struct Inputs {
  bool wifiUp;
  bool serverUp;       // broker connected, or the server just answered
  int rssi;            // how strongly the board hears the AP
  uint32_t steadyForMs; // how long the broker session has been up (0 = not up)
  bool apKnown;        // a recent Mist reading of how the AP hears the board
  bool apAtThisLevel;  // ...taken since the current level was set
  int apRssi;
};

class Auto {
 public:
  int level = START_IDX;

  void reset(uint32_t now) {
    *this = Auto();
    lastReachedMs_ = lastChangeMs_ = now;
  }

  // Wi-Fi could only be joined at maximum (or may be about to be).
  void forceMax(uint32_t now) {
    set(MAX_IDX, now);
    holdMs_ = RESCUE_HOLD_MS;
  }

  // A broker session that was up has ended. One outage is one call,
  // however many reconnects fail during it.
  void onDrop(uint32_t now) {
    if (level > START_IDX && steppedDown_ && now - stepDownMs_ < BLAME_MS) {
      limitTo(level - 1, now);
      set(level - 1, now);
      return;
    }
    if (dropCount_ == REPEATED_DROPS) {
      for (int i = 1; i < REPEATED_DROPS; i++) drops_[i - 1] = drops_[i];
      dropCount_--;
    }
    drops_[dropCount_++] = now;
    if (dropCount_ < REPEATED_DROPS || now - drops_[0] > DROP_WINDOW_MS) return;
    dropCount_ = 0;
    if (level < START_IDX) {
      // Still dropping with more power, so power isn't the answer.
      raiseBlocked_ = true;
      raiseBlockedMs_ = now;
      set(START_IDX, now);
    } else if (level > START_IDX) {
      limitTo(level - 1, now);
      set(level - 1, now);
    } else if (!raiseBlocked_) {
      set(RAISED_IDX, now);
      holdMs_ = RAISED_HOLD_MS;
    }
  }

  // Call often; returns the level to use.
  int tick(uint32_t now, const Inputs& in) {
    if (in.serverUp) {
      lastReachedMs_ = now;
    } else if (level != MAX_IDX && now - lastReachedMs_ > UNREACHABLE_MS) {
      set(MAX_IDX, now);
      // A server outage leaves Wi-Fi up; only a failure to join says the
      // radio needed it.
      holdMs_ = in.wifiUp ? STEADY_MS : RESCUE_HOLD_MS;
      return level;
    }
    if (checked_ && now - lastCheckMs_ < CHECK_MS) return level;
    checked_ = true;
    lastCheckMs_ = now;
    if (deepest_ < LEVEL_COUNT - 1 && now - limitMs_ > RELEARN_MS) deepest_ = LEVEL_COUNT - 1;
    if (raiseBlocked_ && now - raiseBlockedMs_ > RELEARN_MS) raiseBlocked_ = false;
    if (!in.wifiUp || in.rssi >= 0) {
      rssiKnown_ = false;
      return level;
    }
    rssi_ = rssiKnown_ ? rssi_ + ((float)in.rssi - rssi_) / 5.0f : (float)in.rssi;
    rssiKnown_ = true;
    if (!in.serverUp) return level;
    if (rssi_ <= WEAK_RSSI) weak_ = true;
    else if (rssi_ > WEAK_CLEAR_RSSI) weak_ = false;

    float spare = rssi_ - TARGET_RSSI;
    if (level > START_IDX) {
      bool apLow = in.apKnown && in.apAtThisLevel && in.apRssi < LOW_AP_RSSI;
      if (apLow) limitTo(level - 1, now);
      if (apLow || spare + RAISE_MARGIN_DB < reduction(level)) {
        set(level - 1, now);
        return level;
      }
    }
    bool raise = weak_ && !raiseBlocked_;
    if (level == START_IDX && raise) {
      set(RAISED_IDX, now);
      holdMs_ = RAISED_HOLD_MS;
      return level;
    }

    if (in.steadyForMs < STEADY_MS || now - lastChangeMs_ < STEADY_MS) return level;
    if (level < START_IDX) {
      if (now - lastChangeMs_ >= holdMs_ && !(level == RAISED_IDX && raise)) set(level + 1, now);
      return level;
    }
    int next = level + 1;
    if (next > deepest_ || next >= LEVEL_COUNT || weak_) return level;
    if (spare < reduction(next)) return level;
    if (in.apKnown) {
      if (!in.apAtThisLevel) return level; // wait for a reading at this level
      if ((float)(in.apRssi - TARGET_AP_RSSI) < LEVEL_DBM[level] - LEVEL_DBM[next]) return level;
    }
    set(next, now);
    steppedDown_ = true;
    stepDownMs_ = now;
    return level;
  }

 private:
  static float reduction(int idx) { return LEVEL_DBM[0] - LEVEL_DBM[idx]; }
  void set(int idx, uint32_t now) {
    level = idx;
    lastChangeMs_ = now;
    steppedDown_ = false;
    holdMs_ = STEADY_MS; // a longer stay is set by the caller, for this level only
  }
  void limitTo(int idx, uint32_t now) {
    deepest_ = idx;
    limitMs_ = now;
  }

  uint32_t lastReachedMs_ = 0, lastChangeMs_ = 0, lastCheckMs_ = 0;
  uint32_t stepDownMs_ = 0, limitMs_ = 0, raiseBlockedMs_ = 0;
  uint32_t holdMs_ = STEADY_MS; // minimum stay at a level above 15
  uint32_t drops_[REPEATED_DROPS] = {};
  int dropCount_ = 0;
  int deepest_ = LEVEL_COUNT - 1;
  float rssi_ = 0;
  bool rssiKnown_ = false, weak_ = false, checked_ = false;
  bool steppedDown_ = false, raiseBlocked_ = false;
};

} // namespace txauto
