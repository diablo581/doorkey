#pragma once
// Does a freshly fetched door list need writing to flash? Every poll also
// carries values that change each time (Wi-Fi readings) or are stored elsewhere
// (the transmit power mode), so comparing the whole reply would rewrite the
// file on every poll and wear the flash.

#include <ArduinoJson.h>

// Everything read back from the file at boot: isCardAllowed() and
// applyAllowlistSettings() in main.cpp. Add a new saved field here too.
static const char* const SAVED_LIST_KEYS[] = {
    "card_numbers", "blocked_numbers", "lockdown_override", "unlock_seconds", "propped_alert_seconds", "door_name"};

inline bool sameSavedList(const JsonDocument& a, const JsonDocument& b) {
  for (const char* key : SAVED_LIST_KEYS) {
    if (a[key] != b[key]) return false;
  }
  return true;
}
