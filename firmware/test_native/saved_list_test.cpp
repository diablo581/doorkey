// g++ -std=c++17 -Ifirmware/src -I<ArduinoJson>/src firmware/test_native/saved_list_test.cpp -o /tmp/t && /tmp/t
#include <cassert>
#include <cstdio>
#include "saved_list.h"

static JsonDocument doc(const char* json) {
  JsonDocument d;
  assert(!deserializeJson(d, json));
  return d;
}

int main() {
  const char* base = R"({"card_numbers":["1-2","345"],"blocked_numbers":["7-345"],"unlock_seconds":5,"propped_alert_seconds":60,"door_name":"A","ap_rssi":-60})";
  JsonDocument a = doc(base);
  assert(sameSavedList(a, doc(base)));
  // Wi-Fi readings change on every poll and must not count
  assert(sameSavedList(a, doc(R"({"ap_rssi":-71,"wifi_tx_power":"auto","door_name":"A","card_numbers":["1-2","345"],"blocked_numbers":["7-345"],"unlock_seconds":5,"propped_alert_seconds":60})")));
  const char* changed[] = {
      R"({"card_numbers":["1-2"],"blocked_numbers":["7-345"],"unlock_seconds":5,"propped_alert_seconds":60,"door_name":"A"})",
      R"({"card_numbers":["1-2","346"],"blocked_numbers":["7-345"],"unlock_seconds":5,"propped_alert_seconds":60,"door_name":"A"})",
      R"({"card_numbers":["1-2","345"],"blocked_numbers":[],"unlock_seconds":5,"propped_alert_seconds":60,"door_name":"A"})",
      R"({"card_numbers":["1-2","345"],"unlock_seconds":5,"propped_alert_seconds":60,"door_name":"A"})",
      R"({"card_numbers":["1-2","345"],"blocked_numbers":["7-345"],"unlock_seconds":6,"propped_alert_seconds":60,"door_name":"A"})",
      R"({"card_numbers":["1-2","345"],"blocked_numbers":["7-345"],"unlock_seconds":5,"propped_alert_seconds":90,"door_name":"A"})",
      R"({"card_numbers":["1-2","345"],"blocked_numbers":["7-345"],"unlock_seconds":5,"propped_alert_seconds":60,"door_name":"B"})",
      R"({"card_numbers":[],"blocked_numbers":["7-345"],"unlock_seconds":5,"propped_alert_seconds":60,"door_name":"A"})",
      // who may enter during a lockdown
      R"({"card_numbers":["1-2","345"],"blocked_numbers":["7-345"],"lockdown_override":["1-2"],"unlock_seconds":5,"propped_alert_seconds":60,"door_name":"A"})",
  };
  for (const char* c : changed) assert(!sameSavedList(a, doc(c)) && !sameSavedList(doc(c), a));
  puts("saved_list ok");
}
