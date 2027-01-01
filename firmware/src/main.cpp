#include <Arduino.h>
#include <utility>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <time.h>
#include <sys/time.h>
#include "esp_sntp.h"
#include "lwip/netdb.h"
#include <HTTPClient.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <LittleFS.h>
#include <Preferences.h>
#include <Update.h>
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "driver/gpio.h"
#include "esp_mac.h"
#include "esp_wifi.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "esp_core_dump.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "freertos/queue.h"
#include "mbedtls/sha256.h"
#include "mbedtls/pk.h"
#include "mbedtls/base64.h"
#include <math.h>  // sinf() - updateStatusLed()'s breathing curve

#include "config.h"     // shared WiFi/backend/MQTT/provision key + hardware pins
#include "card_reader.h"
#include "saved_list.h"
#include "tx_auto.h"
#include "link_trouble.h"
#include "osdp_reader.h"
#include "ca_cert.h"    // ROOT_CA_PEM - this stack's own private CA, the only thing we trust (generated per build)
#include "ota_verify_pub.h"  // OTA_VERIFY_PUBLIC_KEY_PEM(_2) - see verifyOtaSignature() below (generated per build)

// GUI builds don't set this, so fall back to the real pin instead of failing
// to compile. A manual config.h still wins. G5 is the production board's
// onboard status LED. Its trace is shared with the G4/G5 pads, so the card
// reader must not use those pins.
#ifndef LED_PIN
#define LED_PIN 5
#endif

// GUI-driven builds don't set these either (only WIEGAND_*/RELAY_* are
// admin-configurable build fields) - fall back to GPIO32/33, free on the
// common ESP32-WROOM-32 DevKitC pinout. A manual config.h still wins,
// same as LED_PIN above. See config.h.example for what these do.
#ifndef READER_LED_GREEN_PIN
#define READER_LED_GREEN_PIN 32
#endif
#ifndef READER_LED_RED_PIN
#define READER_LED_RED_PIN 33
#endif
#ifndef READER_LED_ACTIVE_HIGH
#define READER_LED_ACTIVE_HIGH true
#endif

// Optional door position sensor (reed switch to GND, internal pull-up):
// closed reads LOW, open reads HIGH. Always read, since every controller runs
// the same image. A door with nothing wired reads a constant "open", which
// the backend ignores unless Door.has_position_sensor is set.
#ifndef DOOR_SENSOR_PIN
#define DOOR_SENSOR_PIN 25
#endif

// Two clients rather than one shared between very different connection
// lifetimes. mqttWifiClient stays open for the life of the MQTT session.
// httpsClient is reused sequentially by every REST request (never
// concurrently).
WiFiClientSecure mqttWifiClient;
WiFiClientSecure httpsClient;
PubSubClient mqttClient(mqttWifiClient);

// ---- Two tasks ---------------------------------------------------------------
// The door task (Arduino's loop()) reads the badge reader, decides from the
// cached list, drives the relay and LEDs and watches the door sensor. It
// never touches the network, so it never waits on it.
// The network task (netTask()) owns Wi-Fi, MQTT, every REST request and
// firmware updates. A TLS handshake to an unreachable server can take ten
// seconds or more; before the split, a badge read or the end of an unlock
// pulse waited behind that.
// What crosses between them:
//   allowlistMutex  the cached allow-list (net writes, door reads)
//   queueMutex      the event queue file (door appends, net uploads)
//   mqttOutbox      publishes the door task wants sent (net sends them)
//   remote requests unlock/hold/lockdown commands from MQTT (door acts)
//   a few volatile flags (mqttUp, flushRequested)
// Only the network task may call mqttClient or the TLS clients.
SemaphoreHandle_t allowlistMutex = nullptr;
SemaphoreHandle_t queueMutex = nullptr;
QueueHandle_t mqttOutbox = nullptr;
struct OutMsg {
  char topic[96];
  char payload[224];
  bool retain;
};
volatile bool mqttUp = false;          // net -> door: status LED
volatile bool flushRequested = false;  // door -> net: an event was just queued
portMUX_TYPE remoteRequestMux = portMUX_INITIALIZER_UNLOCKED;
volatile bool reqUnlock = false;       // net -> door, see serviceRemoteRequests()
volatile int8_t reqHold = -1;          // -1 none, 0 release, 1 engage
volatile int8_t reqLockdown = -1;
// Set by mqttCallback() on restart/set, acted on from netLoopOnce() after
// mqttClient.loop() returns. Both run on the network task, so a plain flag
// (no mutex) is enough.
volatile bool reqRestart = false;
// Same treatment for the allowlist "something changed" trigger: the poll it
// asks for is a blocking REST request, and a poll can go straight on into
// a firmware download that disconnects this very MQTT client.
volatile bool reqPoll = false;
volatile bool reqSayOnline = false; // our retained status was overwritten; see mqttCallback()

// Queues a publish for the network task. Dropped if the outbox is full or
// the text doesn't fit; state topics are re-sent on every MQTT connect.
void mqttPublishAsync(const String& topic, const char* payload, bool retain) {
  if (mqttOutbox == nullptr) return;
  OutMsg msg;
  if (topic.length() >= sizeof(msg.topic) || strlen(payload) >= sizeof(msg.payload)) return;
  strcpy(msg.topic, topic.c_str());
  strcpy(msg.payload, payload);
  msg.retain = retain;
  xQueueSend(mqttOutbox, &msg, 0);
}

// ---- Watchdog ----------------------------------------------------------------
// Both tasks must check in at least this often or the board resets. Without
// it a hung network call (or any hang) left the reader dead until someone
// cycled power. Longer than the longest legitimate wait: one REST request
// with a retry on a new connection is about 40 s worst case.
const uint32_t WATCHDOG_TIMEOUT_MS = 90000;
void startWatchdog() {
  esp_task_wdt_config_t cfg = {WATCHDOG_TIMEOUT_MS, 0, true};
  if (esp_task_wdt_reconfigure(&cfg) != ESP_OK) esp_task_wdt_init(&cfg);
  esp_task_wdt_add(NULL); // the calling task
}
// Harmless from a task that isn't being watched.
inline void feedWatchdog() { esp_task_wdt_reset(); }
void restartWhenDoorIdle(); // defined with the MQTT command handling
void keepWifiRetrying();

// Serial-only diagnostics for a failed TLS connect: without the mbedTLS
// error text, "handshake failed" (wrong CA, name mismatch, bad clock,
// firewall) all just look like a generic connection failure.
void logTlsError(const char* what, WiFiClientSecure& client) {
  char buf[128];
  int code = client.lastError(buf, sizeof(buf));
  if (code != 0) Serial.printf("%s: TLS error %d (%s)\n", what, code, buf);
}

// millis() wraps after 49.7 days, which would look like a restart; this doesn't.
uint32_t uptimeSeconds() { return (uint32_t)(esp_timer_get_time() / 1000000LL); }

const char* resetReasonName() {
  switch (esp_reset_reason()) {
    case ESP_RST_POWERON:   return "power-on";
    case ESP_RST_EXT:       return "external-reset";
    case ESP_RST_SW:        return "software-restart";
    case ESP_RST_PANIC:     return "crash";
    case ESP_RST_INT_WDT:   return "interrupt-watchdog";
    case ESP_RST_TASK_WDT:  return "task-watchdog";
    case ESP_RST_WDT:       return "watchdog";
    case ESP_RST_DEEPSLEEP: return "deep-sleep";
    case ESP_RST_BROWNOUT:  return "brownout";
    case ESP_RST_SDIO:      return "sdio";
    default:                return "unknown";
  }
}

// Health telemetry sent with every request. Largest free block matters more
// than free heap: mbedTLS needs one contiguous buffer per TLS session, so a
// fragmented board can fail a handshake with plenty of heap free.
void addHealthHeaders(HTTPClient& http) {
  http.addHeader("X-Free-Heap", String(ESP.getFreeHeap()));
  http.addHeader("X-Largest-Free-Block", String(ESP.getMaxAllocHeap()));
  http.addHeader("X-Uptime-Seconds", String(uptimeSeconds()));
  // WiFi.getHostname() is what the Wi-Fi stack really uses, so this also
  // shows when setHostname() had no effect.
  const char* hn = WiFi.getHostname();
  http.addHeader("X-Wifi-Hostname", hn ? hn : "");
  // How well THIS board hears the AP, in dBm. Mist only shows the other
  // direction (how well the AP hears the board).
  http.addHeader("X-Wifi-Rssi", String(WiFi.RSSI()));
  // What ceiling the radio is actually configured with right now, not
  // just what setup() asked for - getTxPower() reads it back from the
  // driver (esp_wifi_get_max_tx_power()), so this would show a low value
  // if the explicit setTxPower() call below silently didn't take, same
  // "ask the driver, don't trust what we think we configured" reasoning
  // as X-Wifi-Hostname above. Quarter-dBm units, converted to dBm.
  http.addHeader("X-Wifi-Tx-Power-Dbm", String((float)WiFi.getTxPower() / 4.0, 1));
  // Country the radio is actually using, read back from the driver.
  char wifiCountry[3] = {0};
  if (esp_wifi_get_country_code(wifiCountry) == ESP_OK) {
    wifiCountry[2] = 0;
    http.addHeader("X-Wifi-Country", wifiCountry);
  }
  // Why the board last started - tells a brownout or crash apart from a
  // normal power-on or a commanded restart.
  http.addHeader("X-Reset-Reason", resetReasonName());
}
// Construct both readers cheaply; only the selected one's begin() runs.
// OSDP reuses Wiegand pins: RX on D0, TX on D1, direction on green LED pad.
#ifndef OSDP_RX_PIN
#define OSDP_RX_PIN WIEGAND_D0_PIN
#endif
#ifndef OSDP_TX_PIN
#define OSDP_TX_PIN WIEGAND_D1_PIN
#endif
#ifndef OSDP_DE_PIN
#define OSDP_DE_PIN READER_LED_GREEN_PIN
#endif
WiegandReader wiegandReader(WIEGAND_D0_PIN, WIEGAND_D1_PIN);
OsdpReader osdpReader(OSDP_RX_PIN, OSDP_TX_PIN, OSDP_DE_PIN);
CardReader* reader = nullptr;

// Which physical reader technology this controller uses - chosen by an
// admin at claim time (see schemas.ClaimIn.reader_type in the backend)
// and learned the same way door_slug/api_key are, over the announce
// response: "wiegand" or "osdp". Defaults to "wiegand" for a device claimed before this field
// existed (NVS has nothing stored for it yet). Declared here, ahead of
// selectCardReader() below, since it's referenced there.
String cfgReaderType = "wiegand";

// Called once in setup(), after loadClaim() has populated cfgReaderType.
// Falls back to Wiegand for any unrecognized value (not just "wiegand"
// itself) rather than leaving reader null - e.g. firmware rolled back to
// a version older than whatever reader_type a newer build last saved
// should still read badges, not silently stop working.
void selectCardReader() {
  // if/else, not a switch - deliberately one branch per reader type so
  // adding the next one is an obvious, isolated diff.
  if (cfgReaderType == "wiegand") {
    reader = &wiegandReader;
  } else if (cfgReaderType == "osdp") {
    reader = &osdpReader;
  } else {
    Serial.printf("Unrecognized reader_type '%s' - defaulting to wiegand\n", cfgReaderType.c_str());
    reader = &wiegandReader;
  }
}
Preferences claimPrefs;
Preferences otaPrefs;

// Learned once via the claim flow, then cached in NVS so a reboot
// doesn't need to re-announce/re-claim.
String cfgDoorSlug, cfgApiKey;
// This controller's own MQTT login, fetched from the backend over TLS
// after claim and cached in NVS (see fetchMqttCredentials()). Empty until
// then - the firmware image itself carries no MQTT secret.
String cfgMqttUser, cfgMqttPass;
int mqttAuthFailures = 0;
String cfgDoorName = "Door"; // refined once the first allowlist arrives

const char* ALLOWLIST_FILE = "/allowlist.json";
const char* QUEUE_FILE = "/event_queue.jsonl";
// Generous for a pilot's card list (a few thousand entries easily fit),
// well short of exhausting this board's heap if a response were ever
// unexpectedly huge.
const int MAX_ALLOWLIST_RESPONSE_BYTES = 65536;

unsigned long lastPollMs = 0;
const unsigned long POLL_INTERVAL_MS = 20UL * 60UL * 1000UL; // 20 min fallback poll
// After a failed poll, retry in 1, 2, 4 and 8 minutes, then back to every 20.
const unsigned long POLL_RETRY_FIRST_MS = 60UL * 1000UL;
unsigned long nextPollDelayMs = POLL_INTERVAL_MS;
int consecutivePollFailures = 0;
unsigned long lastFlushAttemptMs = 0;
const unsigned long FLUSH_RETRY_MS = 30UL * 1000UL;
unsigned long lastFlushCheckMs = 0; // the network task's timer for leftover events; see netLoopOnce()
unsigned long lastWifiReconnectAttemptMs = 0;
// Long enough for one all-channel scan plus association on a weak link.
const unsigned long WIFI_RECONNECT_RETRY_MS = 15UL * 1000UL;
// 0 = connected (or never down this boot); otherwise when WiFi.status() first
// read disconnected. A wedged driver can retry WiFi.reconnect() forever
// without rejoining (seen for 46 hours). Restarting the driver is tried first
// (restartWifiRadio()); restarting the board always clears it.
unsigned long wifiDownSinceMs = 0;
const unsigned long WIFI_RADIO_RESTART_FIRST_MS = 2UL * 60UL * 1000UL;
const unsigned long WIFI_RADIO_RESTART_AGAIN_MS = 3UL * 60UL * 1000UL;
unsigned long wifiRadioRestartDueMs = 0; // valid while wifiDownSinceMs != 0
const unsigned long WIFI_DOWN_RESTART_MS = 10UL * 60UL * 1000UL;
unsigned long lastLockdownBlinkMs = 0;
const unsigned long LOCKDOWN_BLINK_INTERVAL_MS = 500UL;
bool lockdownBlinkOn = false;
unsigned long lastNtpRetryMs = 0;
const unsigned long NTP_RETRY_INTERVAL_MS = 5UL * 60UL * 1000UL;
unsigned long lastMqttAttemptMs = 0;
// Each failed attempt holds the network task for a whole TLS handshake
// timeout, so the wait doubles after each failure, up to 2 minutes, to
// leave room for polls and event uploads between attempts.
const unsigned long MQTT_RETRY_INTERVAL_MS = 10UL * 1000UL;
const unsigned long MQTT_RETRY_MAX_MS = 120UL * 1000UL;
unsigned long mqttRetryDelayMs = MQTT_RETRY_INTERVAL_MS;
// The broker drops a client it hasn't heard from for 1.5x this. 15 s (the
// library default) meant two or three lost packets ended the session.
const uint16_t MQTT_KEEPALIVE_S = 60;
// Proof to the backend that the link is passing data, and the health
// numbers without a TLS handshake. See heartbeatTopic().
const unsigned long HEARTBEAT_INTERVAL_MS = 60UL * 1000UL;
unsigned long lastHeartbeatMs = 0;

// ---- Door position sensor state --------------------------------------------
bool doorSensorOpen = false;            // debounced current reading
unsigned long doorSensorChangeMs = 0;   // when the raw reading last flipped (debounce timer, 0 = settled)
unsigned long doorOpenSinceMs = 0;      // when it last became "open" (0 = currently closed)
bool doorProppedPublished = false;      // already published "propped" for this open period
const unsigned long DOOR_SENSOR_DEBOUNCE_MS = 250UL;
// Open this long -> published as "propped" instead of "open". Set for all
// doors in Settings (AppSettings.default_propped_alert_minutes) and sent with
// the allow-list; this default applies until the first list arrives. Longer
// than a normal walk-through (10-20 s).
unsigned long cachedProppedAlertMs = 60UL * 1000UL;
// True only once SNTP has genuinely set the clock (see onNtpSynced()) -
// NOT merely "the clock reads a plausible date": the fallback below sets
// a plausible-looking clock from the build stamp so TLS can validate
// certificates, and that must never be mistaken for real time.
volatile bool ntpSynced = false;

// ---- MQTT topics -----------------------------------------------------------
// Same topic tree the backend publishes allow-list updates to. The
// unlock/status/last_event topics are also consumed directly by Home
// Assistant, with no backend involvement needed.

String allowlistTopic() { return "doors/" + cfgDoorSlug + "/allowlist"; }
String statusTopic()    { return "doors/" + cfgDoorSlug + "/status"; }       // online/offline, LWT
String unlockSetTopic() { return "doors/" + cfgDoorSlug + "/unlock/set"; }   // HA/GUI -> device, momentary
String holdSetTopic()   { return "doors/" + cfgDoorSlug + "/hold/set"; }     // HA/GUI -> device, ON/OFF
String holdStateTopic() { return "doors/" + cfgDoorSlug + "/hold/state"; }   // device -> HA, reflects actual state
String lockdownSetTopic()   { return "doors/" + cfgDoorSlug + "/lockdown/set"; }   // backend -> device, ON/OFF
String heartbeatTopic() { return "doors/" + cfgDoorSlug + "/heartbeat"; }    // device -> backend, every minute, not retained
String diagTopic()      { return "doors/" + cfgDoorSlug + "/diag"; }         // device -> backend: link log + AP scans, not retained
String restartSetTopic()    { return "doors/" + cfgDoorSlug + "/restart/set"; }     // admin GUI or backend automation -> device, "RESTART"
String lockdownStateTopic() { return "doors/" + cfgDoorSlug + "/lockdown/state"; } // device -> HA, reflects actual state
String lastEventTopic() { return "doors/" + cfgDoorSlug + "/last_event"; }   // device -> HA
String positionStateTopic() { return "doors/" + cfgDoorSlug + "/position/state"; } // device -> backend/HA: closed|open|propped

int cachedUnlockSeconds = 5;

// ---- Claim state (NVS) -----------------------------------------------------

bool loadClaim() {
  claimPrefs.begin("claim", true);
  cfgDoorSlug = claimPrefs.getString("door_slug", "");
  cfgApiKey = claimPrefs.getString("api_key", "");
  cfgReaderType = claimPrefs.getString("reader_type", "wiegand");
  claimPrefs.end();
  return cfgDoorSlug.length() > 0 && cfgApiKey.length() > 0;
}

// Wi-Fi host name "<door>-<last 6 of MAC>", so a board can be recognised in
// Mist and DHCP. Call before WiFi.begin(): setHostname() does nothing once
// connected, so a newly claimed board shows its name after the next restart.
//
// Reads the MAC with esp_read_mac(): on core 3.x WiFi.macAddress() returns
// all zeros before WiFi.begin().
String macSuffix() {
  uint8_t macBytes[6];
  esp_read_mac(macBytes, ESP_MAC_WIFI_STA);
  char suffix[7];
  snprintf(suffix, sizeof(suffix), "%02x%02x%02x", macBytes[3], macBytes[4], macBytes[5]);
  return String(suffix);
}
String buildWifiHostname() {
  String slug = cfgDoorSlug;
  slug.replace("_", "-"); // DNS/mDNS hostnames don't allow underscores; slugs may contain one
  return slug + "-" + macSuffix();
}

void loadMqttCredentials() {
  claimPrefs.begin("claim", true);
  cfgMqttUser = claimPrefs.getString("mqtt_user", "");
  cfgMqttPass = claimPrefs.getString("mqtt_pass", "");
  claimPrefs.end();
}

void saveMqttCredentials(const String& user, const String& pass) {
  claimPrefs.begin("claim", false);
  claimPrefs.putString("mqtt_user", user);
  claimPrefs.putString("mqtt_pass", pass);
  claimPrefs.end();
  cfgMqttUser = user;
  cfgMqttPass = pass;
}

void forgetMqttCredentials() {
  claimPrefs.begin("claim", false);
  claimPrefs.remove("mqtt_user");
  claimPrefs.remove("mqtt_pass");
  claimPrefs.end();
  cfgMqttUser = "";
  cfgMqttPass = "";
}

// Established on first /announce call. Prevents race condition where an
// attacker with PROVISION_KEY and MAC could steal the one-time api_key.
// Stored in NVS to survive BOOT-hold resets; clearClaim() does not affect it.
String loadClaimSecret() {
  claimPrefs.begin("claim", true);
  String s = claimPrefs.getString("claim_secret", "");
  claimPrefs.end();
  return s;
}
void saveClaimSecret(const String& secret) {
  claimPrefs.begin("claim", false);
  claimPrefs.putString("claim_secret", secret);
  claimPrefs.end();
}

void saveClaim(const String& doorSlug, const String& apiKey, const String& readerType) {
  claimPrefs.begin("claim", false);
  claimPrefs.putString("door_slug", doorSlug);
  claimPrefs.putString("api_key", apiKey);
  claimPrefs.putString("reader_type", readerType);
  claimPrefs.end();
  // On a re-claim the door task is already using these Strings, and a
  // restart follows that reloads them, so leave them alone.
  if (cfgDoorSlug.length() == 0 || cfgApiKey.length() == 0) {
    cfgDoorSlug = doorSlug;
    cfgApiKey = apiKey;
    cfgReaderType = readerType;
  }
  // A fresh claim means a fresh API key, which the MQTT login is derived
  // from on the server - any login cached from an earlier claim is stale.
  forgetMqttCredentials();
}

// Own handle: this runs on the door task while the network task may be using claimPrefs.
void clearClaim() {
  Preferences prefs;
  prefs.begin("claim", false);
  prefs.remove("door_slug");
  prefs.remove("api_key");
  prefs.remove("reader_type");
  prefs.remove("mqtt_user");
  prefs.remove("mqtt_pass");
  prefs.remove("lockdown_slug"); // see setLockdown()'s own comment on why this clears too
  // claim_secret is deliberately not cleared: the backend ties it to this
  // board's MAC, not to a door, so it must survive a BOOT-hold reset.
  prefs.end();
}

// The status LED is wired active-low. Callers use brightness (0 = off, 255 =
// full on); this is the one place that inverts it.
inline void writeStatusLedDuty(uint32_t duty) {
  ledcWrite(LED_PIN, 255 - duty);
}

// Physical confirmation that a BOOT-hold clear actually happened — the
// only other way to tell is checking the GUI for it showing up
// unclaimed, which isn't obvious to someone standing at the device.
// Uses ledcWrite() (via writeStatusLedDuty()), not digitalWrite() -
// LED_PIN is permanently ledcAttach()'d in setup() for
// updateStatusLed()'s breathing effect below, and this needs to share
// that same PWM attachment rather than fight it for control of the pin.
void blinkClaimClearedFeedback() {
  for (int i = 0; i < 6; i++) {
    writeStatusLedDuty(255);
    delay(150);
    writeStatusLedDuty(0);
    delay(150);
  }
}

// Breathing blue LED indicates controller is alive and connected to backend.
// Fades 0 to full and back on a sine curve over STATUS_BREATHE_PERIOD_MS.
// LED is off if WiFi or MQTT is down; a dark LED signals a fault.
// Reads connection state fresh each loop() to immediately reflect OTA or
// reconnects.
#define STATUS_LED_PWM_FREQ_HZ 5000
#define STATUS_LED_PWM_RESOLUTION_BITS 8
#define STATUS_BREATHE_PERIOD_MS 4000
void updateStatusLed() {
  if (WiFi.status() != WL_CONNECTED || !mqttUp) {
    writeStatusLedDuty(0);
    return;
  }
  float phase = (millis() % STATUS_BREATHE_PERIOD_MS) / (float)STATUS_BREATHE_PERIOD_MS;
  float brightness = (sinf(phase * 2.0f * PI - PI / 2.0f) + 1.0f) / 2.0f;
  writeStatusLedDuty((uint32_t)(brightness * 255.0f));
}

// Hold BOOT (GPIO0) low for 3s WHILE THE DEVICE IS ALREADY RUNNING to
// un-claim it, e.g. before moving it to a different door. Deliberately
// NOT checked at power-on/reset: GPIO0 is an ESP32 strapping pin, so
// holding it low across an actual reset tells the ROM to enter the
// UART flashing bootloader instead of running this app at all — a
// "hold BOOT at power-on" gesture can never reach application code.
// Polled from loop() instead, once boot is long past.
unsigned long bootHeldSinceMs = 0;
void checkBootHoldReset() {
  if (digitalRead(0) != LOW) {
    bootHeldSinceMs = 0;
    return;
  }
  if (bootHeldSinceMs == 0) {
    bootHeldSinceMs = millis();
  } else if (millis() - bootHeldSinceMs > 3000) {
    Serial.println("BOOT held 3s - clearing claim and restarting");
    clearClaim();
    blinkClaimClearedFeedback();
    ESP.restart();
  }
}

// ---- OTA updates ------------------------------------------------------------
// Checked once per allow-list poll against latest_firmware_version. Two
// layers roll a bad build back:
//
// 1. The ESP-IDF bootloader: an image left unconfirmed (PENDING_VERIFY) at
//   the next boot is abandoned for the other slot. Arduino's initArduino()
//   confirms it before setup() unless verifyRollbackLater() returns true, so
//   that is overridden below and confirmOtaHealthy() confirms it instead.
// 2. Our own, in NVS, for a build that runs but never gets healthy.
//   "good_partition" is the last confirmed one; "pending_ver" is written
//   before rebooting into a new image. If that isn't confirmed in time,
//   enforceOtaSafetyTimeout() switches back. The first time, the build is
//   offered again at the next poll: the server or access point may have been
//   down. The second time it is blacklisted (noteUnhealthyBuild()).
//
// A hung board is reset by the task watchdog, and checkForRollback() rolls
// back after OTA_MAX_PENDING_BOOTS unconfirmed restarts. A hang in setup()
// before checkForRollback() is not covered and needs a USB reflash.

// Weak hook Arduino's initArduino() checks before auto-confirming a
// freshly-booted OTA partition as valid (see the comment above) -
// returning true here defers that decision to confirmOtaHealthy() instead
// of letting it happen unconditionally, unverified, before setup() runs.
extern "C" bool verifyRollbackLater() {
  return true;
}

// Must prove healthy within this or roll back. Five minutes, not two: on a
// weak link the first successful request can take a few tries.
const unsigned long OTA_VERIFY_TIMEOUT_MS = 300UL * 1000UL;
// Still unproven after this long: try maximum Wi-Fi power before giving up.
const unsigned long OTA_TX_RESCUE_MS = 180UL * 1000UL;
// A new build that resets this many times before proving healthy is rolled
// back at boot. With the watchdog, that covers a build that hangs or
// crashes in setup(), which the timeout above never got the chance to catch.
const uint8_t OTA_MAX_PENDING_BOOTS = 3;
volatile bool otaPendingVerify = false;
unsigned long otaPendingSinceMs = 0;

String getFailedOtaVersion() {
  otaPrefs.begin("ota", true);
  String v = otaPrefs.getString("failed_ver", "");
  otaPrefs.end();
  return v;
}

void recordOtaFailure(const String& version) {
  otaPrefs.begin("ota", false);
  otaPrefs.putString("failed_ver", version);
  otaPrefs.remove("pending_ver");
  otaPrefs.end();
}

// A build that was installed but never proved healthy: one more try, then
// never again. prefs must be open on "ota" for writing.
void noteUnhealthyBuild(Preferences& prefs, const String& version) {
  if (version.length() == 0) return;
  if (prefs.getString("retry_ver", "") == version) {
    prefs.putString("failed_ver", version);
    prefs.remove("retry_ver");
  } else {
    prefs.putString("retry_ver", version);
  }
}

void recordOtaPending(const String& version) {
  otaPrefs.begin("ota", false);
  otaPrefs.remove("pending_boots");
  otaPrefs.putString("pending_ver", version);
  otaPrefs.end();
}

void clearOtaPending() {
  otaPrefs.begin("ota", false);
  otaPrefs.remove("pending_boots");
  otaPrefs.remove("pending_ver");
  otaPrefs.remove("retry_ver");
  otaPrefs.end();
}

void recordGoodPartition() {
  const esp_partition_t* running = esp_ota_get_running_partition();
  if (!running) return;
  otaPrefs.begin("ota", false);
  otaPrefs.putString("good_partition", running->label);
  otaPrefs.end();
}

// Call once, early in setup() — before WiFi, since this only reads local
// NVS state.
// Records the unconfirmed build as failed, points the bootloader back at the last
// build that proved healthy, and restarts. Uses its own Preferences handle:
// it can run on the door task while the network task is using otaPrefs.
void rollbackToGoodPartition() {
  Preferences prefs;
  prefs.begin("ota", false);
  String failedVer = prefs.getString("pending_ver", "");
  String goodLabel = prefs.getString("good_partition", "");
  noteUnhealthyBuild(prefs, failedVer);
  prefs.remove("pending_ver");
  prefs.remove("pending_boots");
  prefs.end();
  if (goodLabel.length() > 0) {
    const esp_partition_t* target =
        esp_partition_find_first(ESP_PARTITION_TYPE_APP, ESP_PARTITION_SUBTYPE_ANY, goodLabel.c_str());
    if (target) {
      esp_ota_set_boot_partition(target);
      Serial.printf("Boot partition explicitly reset to '%s'\n", goodLabel.c_str());
    } else {
      Serial.printf("Could not find partition '%s' to roll back to\n", goodLabel.c_str());
    }
  } else {
    Serial.println("No known-good partition on record - rebooting as-is");
  }
  delay(200);
  ESP.restart();
}

void checkForRollback() {
  otaPrefs.begin("ota", false);
  String pendingVer = otaPrefs.getString("pending_ver", "");
  // Back on the build that proved healthy before. The bootloader treats it
  // as unproven again after a rollback, and would leave it at the next
  // restart if the outage that caused the rollback is still going on.
  const esp_partition_t* running = esp_ota_get_running_partition();
  if (pendingVer != String(FIRMWARE_VERSION) && running &&
      otaPrefs.getString("good_partition", "") == running->label) {
    esp_ota_mark_app_valid_cancel_rollback();
  }
  // If pending_ver differs from the currently running firmware, the
  // bootloader already rolled back.
  if (pendingVer.length() > 0 && pendingVer != String(FIRMWARE_VERSION)) {
    Serial.printf("Booted as %s but %s was still marked pending - bootloader already rolled back\n",
                  FIRMWARE_VERSION, pendingVer.c_str());
    noteUnhealthyBuild(otaPrefs, pendingVer);
    otaPrefs.remove("pending_ver");
    otaPrefs.remove("pending_boots");
    otaPrefs.end();
    return;
  }
  uint8_t boots = 0;
  if (pendingVer.length() > 0) {
    boots = otaPrefs.getUChar("pending_boots", 0) + 1;
    otaPrefs.putUChar("pending_boots", boots);
  }
  otaPrefs.end();
  if (pendingVer.length() > 0) {
    if (boots > OTA_MAX_PENDING_BOOTS) {
      Serial.printf("Unconfirmed OTA %s has restarted %u times without proving healthy - rolling back\n",
                    pendingVer.c_str(), (unsigned)boots);
      rollbackToGoodPartition();
    }
    otaPendingVerify = true;
    otaPendingSinceMs = millis();
    Serial.printf(
        "Booted with unconfirmed OTA pending (version %s) - must prove healthy within %lus or will roll back\n",
        pendingVer.c_str(), OTA_VERIFY_TIMEOUT_MS / 1000);
  }
}

// Call once MQTT actually connects — the strongest signal this firmware
// can actually do its job, not just that WiFi came up. Runs on every
// healthy connect (not just post-OTA ones) so good_partition is always
// current, including on this firmware's very first-ever boot.
void confirmOtaHealthy() {
  recordGoodPartition();
  // Tell the bootloader this partition is good based on a real MQTT connect,
  // not automatically at setup().
  // Calling it unconditionally arms layer 1 (bootloader
  // rollback-on-crash-loop) after every OTA, not just those tracked via NVS.
  // Harmless/no-op if already confirmed.
  esp_ota_mark_app_valid_cancel_rollback();
  if (!otaPendingVerify) return;
  clearOtaPending();
  otaPendingVerify = false;
  Serial.println("OTA confirmed healthy - this version is now the fallback target for future rollbacks");
}

// Call every loop() iteration.
void enforceOtaSafetyTimeout() {
  if (!otaPendingVerify || millis() - otaPendingSinceMs <= OTA_VERIFY_TIMEOUT_MS) return;
  Serial.println("OTA never confirmed healthy within timeout - rolling back to last known-good firmware");
  rollbackToGoodPartition();
}

// Tries one candidate public key (PEM text) against the signature -
// helper for verifyOtaSignature() below, which tries up to two so a
// signing-key rotation (see firmware-builder's prepare_key_rotation())
// never needs a reflash: a build made mid-rotation carries both the old
// and new keys, and this device just accepts either. An empty/absent
// key (checked by the caller) is never passed in here.
bool tryVerifyOtaSignature(const char* pubkeyPem, const unsigned char hash[32],
                            const unsigned char* sig, size_t sigLen) {
  mbedtls_pk_context pk;
  mbedtls_pk_init(&pk);
  int ret = mbedtls_pk_parse_public_key(&pk, (const unsigned char*)pubkeyPem, strlen(pubkeyPem) + 1);
  if (ret != 0) {
    Serial.printf("OTA verify public key failed to parse (0x%04x)\n", -ret);
    mbedtls_pk_free(&pk);
    return false;
  }
  ret = mbedtls_pk_verify(&pk, MBEDTLS_MD_SHA256, hash, 32, sig, sigLen);
  mbedtls_pk_free(&pk);
  return ret == 0;
}

// Verifies an RSA/PKCS#1-v1.5/SHA-256 signature against the OTA public key(s)
// built into this image (ota_verify_pub.h). It catches a compromised backend
// serving a swapped image, which could report a matching sha256 but has no
// private key.
//
// The signed digest is SHA256(version + imageHash), so the version label is
// proven too. A signature over the bare image hash is refused.
//
// Changing what is verified here can strand the fleet: the code that checks
// an incoming image is whatever is ALREADY on the device. Never change this
// and firmware-builder's signed_message in the same build.
bool verifyOtaSignature(const unsigned char hash[32], const String& version, const String& signatureB64) {
  if (signatureB64.length() == 0) {
    // Fail closed, same reasoning as an empty expected-sha256: an
    // unsigned image (or a backend too old to have this field) is never
    // flashed rather than silently skipping the check.
    Serial.println("No OTA signature offered by backend - refusing unsigned image");
    return false;
  }

  unsigned char sig[256]; // big enough for any RSA key size this project uses (<=2048 bits)
  size_t sigLen = 0;
  if (mbedtls_base64_decode(sig, sizeof(sig), &sigLen,
                             (const unsigned char*)signatureB64.c_str(), signatureB64.length()) != 0) {
    Serial.println("OTA signature isn't valid base64 - refusing");
    return false;
  }

  // The version-bound digest, computed once up front - version is a
  // fixed "YYYYMMDDHHMMSS" (14 chars) in every real build, but sized
  // generously here rather than assumed.
  unsigned char combined[96];
  size_t verLen = version.length();
  bool haveCombinedHash = verLen + 32 <= sizeof(combined);
  unsigned char combinedHash[32];
  if (haveCombinedHash) {
    memcpy(combined, version.c_str(), verLen);
    memcpy(combined + verLen, hash, 32);
    mbedtls_sha256_context verCtx;
    mbedtls_sha256_init(&verCtx);
    mbedtls_sha256_starts(&verCtx, 0);
    mbedtls_sha256_update(&verCtx, combined, verLen + 32);
    mbedtls_sha256_finish(&verCtx, combinedHash);
    mbedtls_sha256_free(&verCtx);
  }

  // OTA_VERIFY_PUBLIC_KEY_PEM_2 is only ever non-empty mid-rotation (see
  // ota_verify_pub.h's comment) - checked by looking for a real PEM
  // header rather than strlen()==0, since the generated raw-string
  // literal for "no second key" still contains a lone newline.
  const char* keys[2] = {OTA_VERIFY_PUBLIC_KEY_PEM, OTA_VERIFY_PUBLIC_KEY_PEM_2};
  const char* keyNames[2] = {"primary", "secondary/rotation"};
  for (int i = 0; i < 2; i++) {
    if (i == 1 && strncmp(keys[1], "-----BEGIN", 10) != 0) continue;
    if (haveCombinedHash && tryVerifyOtaSignature(keys[i], combinedHash, sig, sigLen)) {
      Serial.printf("OTA signature verified (%s key)\n", keyNames[i]);
      return true;
    }
  }
  Serial.println("OTA signature verification failed against every trusted key - staying on current firmware");
  return false;
}

// VerifyFailed means this image is bad and is worth blacklisting. Any other
// failure is transient and is retried on the next poll.
enum class OtaWriteResult { Success, Transient, VerifyFailed };

// Streams and verifies the OTA image before committing it.
// SHA256 catches corruption or tampering by a third party.
// Signature catches a compromised backend serving a swapped image.
// Resumes stalled downloads using Range headers; a 1.2 MB image may not
// arrive in one piece on weak links.
const int OTA_MAX_RESUMES = 12;
const unsigned long OTA_STALL_MS = 15000;

// Opens the image download at `offset`. For a resume the server must answer
// 206 with exactly the remaining length, or the attempt is abandoned.
bool otaOpen(HTTPClient& http, size_t offset, size_t total, int& lengthOut) {
  String url = String("https://") + BACKEND_HOST + ":" + BACKEND_PORT + "/api/controller/firmware/bin";
  http.begin(httpsClient, url);
  http.addHeader("X-API-Key", cfgApiKey);
  if (offset > 0) http.addHeader("Range", String("bytes=") + String((unsigned long)offset) + "-");
  int code = http.GET();
  lengthOut = http.getSize();
  bool ok = offset == 0 ? (code == 200 && lengthOut > 0)
                        : (code == 206 && lengthOut == (int)(total - offset));
  if (!ok) {
    Serial.printf("OTA download %s failed, HTTP %d, length %d\n", offset ? "resume" : "start", code, lengthOut);
    http.end();
    httpsClient.stop();
  }
  return ok;
}

OtaWriteResult writeAndVerifyOta(
    HTTPClient& http, size_t contentLength, const String& expectedSha256Hex, const String& expectedSignatureB64,
    const String& newVersion) {
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts(&sha, 0); // 0 = SHA-256, not SHA-224

  uint8_t buf[1024];
  size_t written = 0;
  int resumes = 0;
  bool writeFailed = false;
  WiFiClient* stream = http.getStreamPtr();
  unsigned long lastDataMs = millis();
  while (written < contentLength && !writeFailed) {
    feedWatchdog();
    size_t avail = stream ? stream->available() : 0;
    if (avail == 0) {
      if (stream && stream->connected() && millis() - lastDataMs <= OTA_STALL_MS) {
        delay(10);
        continue;
      }
      // Stalled or dropped. Close, wait a little, and ask for the rest.
      http.end();
      httpsClient.stop();
      stream = nullptr;
      if (++resumes > OTA_MAX_RESUMES) {
        Serial.println("OTA download kept stalling - giving up for now");
        break;
      }
      Serial.printf("OTA download stalled at %u of %u bytes - resuming (%d)\n",
                    (unsigned)written, (unsigned)contentLength, resumes);
      unsigned long waitStart = millis();
      unsigned long waitMs = min(2000UL * (unsigned long)resumes, 10000UL);
      while (millis() - waitStart < waitMs || (WiFi.status() != WL_CONNECTED && millis() - waitStart < 30000UL)) {
        feedWatchdog();
        keepWifiRetrying(); // the driver doesn't reconnect by itself
        delay(100);
      }
      int len = 0;
      if (WiFi.status() == WL_CONNECTED && otaOpen(http, written, contentLength, len)) {
        stream = http.getStreamPtr();
        lastDataMs = millis();
      }
      continue;
    }
    size_t toRead = sizeof(buf);
    if (avail < toRead) toRead = avail;
    if (contentLength - written < toRead) toRead = contentLength - written;
    size_t n = stream->readBytes(buf, toRead);
    if (n == 0) continue;
    lastDataMs = millis();
    mbedtls_sha256_update(&sha, buf, n);
    if (Update.write(buf, n) != n) {
      writeFailed = true;
      break;
    }
    written += n;
  }

  unsigned char hash[32];
  mbedtls_sha256_finish(&sha, hash);
  mbedtls_sha256_free(&sha);

  if (writeFailed || written < contentLength) {
    Serial.println("OTA write incomplete - staying on current firmware");
    return OtaWriteResult::Transient;
  }

  char hex[65];
  for (int i = 0; i < 32; i++) sprintf(hex + i * 2, "%02x", hash[i]);
  hex[64] = '\0';

  // Refuse rather than fall back to "no check" if the backend offered no
  // hash at all - an unverifiable image is not something to flash.
  if (expectedSha256Hex.length() == 0) {
    Serial.println("No expected SHA-256 offered by backend - refusing unverified OTA image");
    return OtaWriteResult::VerifyFailed;
  }
  if (!expectedSha256Hex.equalsIgnoreCase(hex)) {
    Serial.printf("OTA SHA-256 mismatch (expected %s, got %s) - staying on current firmware\n",
                  expectedSha256Hex.c_str(), hex);
    return OtaWriteResult::VerifyFailed;
  }
  Serial.println("OTA SHA-256 verified");
  return verifyOtaSignature(hash, newVersion, expectedSignatureB64) ? OtaWriteResult::Success : OtaWriteResult::VerifyFailed;
}

// Only a VerifyFailed result (wrong hash or signature) blacklists newVersion.
// Any other failure is retried on the next poll. Failures here happen before
// the reboot, so enforceOtaSafetyTimeout() never sees them.
//
// Shared REST connection: the TLS handshake is the most expensive thing this
// board does on a weak link, so one HTTPClient keeps its connection open
// between requests. It is closed after REST_IDLE_CLOSE_MS without use, to
// free the TLS buffers and stay inside the gateway's 75 s keep-alive.
HTTPClient restHttp;
unsigned long restLastUseMs = 0;
const unsigned long REST_IDLE_CLOSE_MS = 60UL * 1000UL;

void closeRestConnection() {
  restHttp.end();
  httpsClient.stop();
  restLastUseMs = 0;
}

void closeIdleRestConnection() {
  if (restLastUseMs != 0 && millis() - restLastUseMs > REST_IDLE_CLOSE_MS) closeRestConnection();
}

// Sends one authenticated request on the shared connection and returns the
// HTTP status (negative = transport error). The caller reads the response
// from restHttp and must call restHttp.end() when done. A kept-open
// connection can be dead without this side knowing; if a reused one fails,
// it is closed and the request is tried once more on a fresh connection.
// Safe to repeat: polls are reads, and the backend ignores an event it
// already has.
int restSend(const char* method, const char* path, const String& body, bool isJson, bool sendFailedOta) {
  String url = String("https://") + BACKEND_HOST + ":" + BACKEND_PORT + path;
  int code = -1;
  for (int attempt = 0; attempt < 2; attempt++) {
    bool reused = httpsClient.connected();
    restHttp.begin(httpsClient, url);
    if (isJson) restHttp.addHeader("Content-Type", "application/json");
    restHttp.addHeader("X-API-Key", cfgApiKey);
    restHttp.addHeader("X-Firmware-Version", FIRMWARE_VERSION);
    if (sendFailedOta) restHttp.addHeader("X-Last-Failed-Ota-Version", getFailedOtaVersion());
    addHealthHeaders(restHttp);
    code = restHttp.sendRequest(method, body);
    restLastUseMs = millis();
    if (restLastUseMs == 0) restLastUseMs = 1;
    if (code > 0) return code;
    restHttp.end();
    httpsClient.stop();
    if (!reused) return code;
    Serial.println("Kept-open REST connection was dead - retrying on a new one");
  }
  return code;
}

// After this many failed attempts in a row the board stops trying for a
// while: each attempt drops MQTT and can run for minutes on a bad link.
const int OTA_FAILURES_BEFORE_PAUSE = 3;
const unsigned long OTA_PAUSE_MS = 6UL * 60UL * 60UL * 1000UL;
int otaTransientFailures = 0;
unsigned long otaPausedUntilMs = 0; // 0 = not paused

void noteOtaTransientFailure() {
  if (++otaTransientFailures >= OTA_FAILURES_BEFORE_PAUSE) {
    otaTransientFailures = 0;
    otaPausedUntilMs = millis() + OTA_PAUSE_MS;
    if (otaPausedUntilMs == 0) otaPausedUntilMs = 1;
    Serial.println("Firmware update failed repeatedly - pausing attempts for 6 hours");
  }
}

// Runs on the network task. The door task keeps reading badges and driving
// the relay throughout. Only a failed hash or signature blacklists the
// version; every other failure is treated as transient and retried later.
void performOta(const String& newVersion, const String& expectedSha256Hex, const String& expectedSignatureB64) {
  Serial.printf("Starting OTA to %s...\n", newVersion.c_str());
  // The TLS handshake for this download is the heaviest heap moment this
  // firmware has, so the MQTT session and any kept-open REST connection
  // are closed first.
  Serial.printf("OTA: free heap %u, largest block %u\n", ESP.getFreeHeap(), ESP.getMaxAllocHeap());
  if (mqttClient.connected()) {
    // A clean disconnect suppresses the broker's will, so say "offline"
    // ourselves in case the new build never comes back.
    mqttClient.publish(statusTopic().c_str(), "offline", true);
    mqttClient.disconnect();
  }
  mqttWifiClient.stop();
  mqttUp = false;
  closeRestConnection(); // the download below uses the same TLS client

  HTTPClient http;
  int contentLength = 0;
  if (!otaOpen(http, 0, 0, contentLength)) {
    noteOtaTransientFailure();
    return;
  }
  if (!Update.begin(contentLength, U_FLASH)) {
    Serial.printf("Update.begin failed: %s\n", Update.errorString());
    http.end();
    noteOtaTransientFailure();
    return;
  }

  OtaWriteResult result = writeAndVerifyOta(http, (size_t)contentLength, expectedSha256Hex, expectedSignatureB64, newVersion);
  http.end();
  if (result != OtaWriteResult::Success) {
    Update.abort();
    if (result == OtaWriteResult::VerifyFailed) {
      recordOtaFailure(newVersion); // a real problem with this image - never retry it
    } else {
      noteOtaTransientFailure();
    }
    return;
  }
  if (!Update.end(true)) {
    Serial.printf("Update.end failed: %s\n", Update.errorString());
    noteOtaTransientFailure();
    return;
  }

  otaTransientFailures = 0;
  recordOtaPending(newVersion);
  Serial.println("OTA write complete, rebooting into new firmware...");
  restartWhenDoorIdle();
}

// Takes the already-parsed allow-list document, so the body isn't parsed
// twice.
void checkForOtaUpdate(const JsonDocument& doc) {
  const char* latest = doc["latest_firmware_version"] | "";
  if (strlen(latest) == 0) return; // backend has no build recorded yet
  if (String(latest) == String(FIRMWARE_VERSION)) return; // already running it
  // YYYYMMDDHHMMSS stamps allow plain string comparison as numeric. Prevents
  // accepting legitimately-signed older images from backend restores or
  // signing-key rotation replays, since signatures only prove genuineness,
  // not recency.
  if (String(latest) < String(FIRMWARE_VERSION)) {
    Serial.printf("Backend offers older firmware (%s) than currently running (%s) - ignoring\n",
                  latest, FIRMWARE_VERSION);
    return;
  }
  if (otaPausedUntilMs != 0) {
    if ((long)(millis() - otaPausedUntilMs) < 0) return; // see noteOtaTransientFailure()
    otaPausedUntilMs = 0;
  }
  if (String(latest) == getFailedOtaVersion()) {
    Serial.printf("Newest available firmware (%s) previously failed on this device - not retrying\n", latest);
    return;
  }
  const char* sha256 = doc["latest_firmware_sha256"] | "";
  const char* signature = doc["latest_firmware_signature"] | "";
  performOta(String(latest), String(sha256), String(signature));
}

// ---- Unclaimed loop: announce to backend until an admin claims us --------

bool tryAnnounce() {
  closeRestConnection(); // this request uses the same TLS client
  HTTPClient http;
  String url = String("https://") + BACKEND_HOST + ":" + BACKEND_PORT + "/api/provision/announce";
  http.begin(httpsClient, url);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Provision-Key", PROVISION_KEY);

  JsonDocument doc;
  doc["mac_address"] = WiFi.macAddress();
  doc["firmware_version"] = FIRMWARE_VERSION;
  // Echo back whatever secret the backend established on this MAC's
  // first-ever announce, if any - see loadClaimSecret()'s own comment.
  // Omitted (not an empty string) on a genuinely first-ever call, so the
  // backend can tell "never had one" apart from "has one, sent blank".
  String claimSecret = loadClaimSecret();
  if (claimSecret.length() > 0) doc["claim_secret"] = claimSecret;
  String body;
  serializeJson(doc, body);

  int code = http.POST(body);
  if (code != 200) {
    Serial.printf("Announce failed, HTTP %d\n", code);
    logTlsError("announce", httpsClient);
    http.end();
    return false;
  }

  JsonDocument resp;
  deserializeJson(resp, http.getStream());
  http.end();

  // Only ever present on the call that establishes it (see
  // routers/provision.py) - save it so every later call can prove this
  // is the same device the backend first talked to.
  const char* respSecret = resp["claim_secret"] | "";
  if (strlen(respSecret) > 0) saveClaimSecret(String(respSecret));

  if (resp["claimed"] == true) {
    String doorSlug = resp["door_slug"].as<String>();
    String apiKey = resp["api_key"] | ""; // as<String>() would turn JSON null into "null"
    // Backend only includes api_key in the first post-claim response
    // (see routers/provision.py) — an empty one here means either a
    // retried request that already consumed its one delivery, or a
    // truncated response. Either way, don't save a blank key and
    // falsely report success; keep retrying so an admin can notice
    // and re-claim if it's really stuck.
    if (apiKey.length() == 0) {
      Serial.println("Claimed but no api_key in response - retrying");
      return false;
    }
    // reader_type rides along in this same one-time response - an admin
    // picks it at claim time (see schemas.ClaimIn.reader_type), same
    // moment door_slug/api_key are decided. Falls back to "wiegand" if a
    // backend predating this field ever omits it.
    String readerType = resp["reader_type"].is<String>() ? resp["reader_type"].as<String>() : "wiegand";
    saveClaim(doorSlug, apiKey, readerType);
    Serial.printf("Claimed! door=%s reader=%s\n", doorSlug.c_str(), readerType.c_str());
    return true;
  }
  return false;
}

// setAutoReconnect(false) is set in setup(), so nothing re-associates WiFi
// on its own. The blocking waits below never reach loop()'s own reconnect
// logic, so they must do it themselves - otherwise a failed first association
// (or a drop while waiting to be claimed) leaves the device hung until power-cycled.
void keepWifiRetrying() {
  static unsigned long lastAttemptMs = 0;
  if (WiFi.status() == WL_CONNECTED) return;
  unsigned long now = millis();
  if (now - lastAttemptMs > WIFI_RECONNECT_RETRY_MS) {
    lastAttemptMs = now;
    WiFi.reconnect();
  }
}

void waitForClaim() {
  Serial.println("Not yet claimed - waiting for an admin to assign this device to a door.");
  Serial.print("This device's MAC address: ");
  Serial.println(WiFi.macAddress());
  unsigned long lastWifiMs = millis();
  while (!tryAnnounce()) {
    if (WiFi.status() == WL_CONNECTED) lastWifiMs = millis();
    if (millis() - lastWifiMs > WIFI_DOWN_RESTART_MS) {
      Serial.println("No WiFi for 10 minutes while waiting to be claimed - restarting to clear a possibly stuck driver");
      ESP.restart();
    }
    keepWifiRetrying();
    feedWatchdog();
    delay(5000);
  }
}

// ---- Allowlist cache (LittleFS) -----------------------------------------

// An entry with a "-" (facilityCode-cardNumber) must match on both fields. A
// bare number matches on cardNumber alone, whatever the facility code, unless
// that exact card is in "blocked_numbers": it is on file as someone else's, or
// lost. The backend decides which per credential.
//
// "lockdown_override" lists the entries that also open the door during a
// lockdown (emergency services, services.compute_lockdown_override()). It is a
// subset of "card_numbers" and is matched by the same rules. A list saved by
// an older backend has none, so a lockdown then refuses everyone.
//
// In-memory copy of the allow-list cached in flash, kept in step by
// saveAllowlist() and loadAllowlistFromFlash(), so a swipe doesn't re-read
// flash.
JsonDocument cachedAllowlistDoc;
bool cachedAllowlistLoaded = false;

// The door settings that ride along with the card list: how long a granted
// swipe holds the relay, how long a door may stand open before it counts
// as propped, and the door's name. Applied both when a new list arrives
// (saveAllowlist()) and when the saved one is read back at boot
// (loadAllowlistFromFlash()) - without the second, a controller that
// restarted with the network down ran on the compiled-in 5 s unlock time
// instead of the door's configured one until its first successful poll.
void applyAllowlistSettings(const JsonDocument& doc) {
  // Clamped, not trusted: a negative value cast to unsigned long would hold
  // the relay open for weeks.
  int rawUnlockSeconds = doc["unlock_seconds"] | 5;
  cachedUnlockSeconds = (rawUnlockSeconds < 1 || rawUnlockSeconds > 120) ? 5 : rawUnlockSeconds;
  // Clamped like unlock_seconds above: negative values wrap, and values past
  // ~49 days overflow the multiply below.
  int rawProppedSeconds = doc["propped_alert_seconds"] | 60;
  if (rawProppedSeconds < 10 || rawProppedSeconds > 86400) rawProppedSeconds = 60;
  cachedProppedAlertMs = (unsigned long)rawProppedSeconds * 1000UL;
  const char* name = doc["door_name"] | "";
  if (strlen(name) > 0) cfgDoorName = String(name);
}

// Call once at boot, before the reader can accept a swipe, so a restart
// doesn't have to wait for a fresh MQTT/poll update before isCardAllowed()
// has anything to check against - the flash file from before the reboot
// is already there, it just wasn't in RAM yet.
void loadAllowlistFromFlash() {
  File f = LittleFS.open(ALLOWLIST_FILE, "r");
  if (!f) return; // nothing cached yet (e.g. brand-new device) - not an error
  DeserializationError err = deserializeJson(cachedAllowlistDoc, f);
  f.close();
  // Same shape check saveAllowlist() makes before it writes the file.
  cachedAllowlistLoaded = !err && cachedAllowlistDoc["card_numbers"].is<JsonArray>();
  if (err) Serial.printf("Failed to load cached allowlist from flash (%s)\n", err.c_str());
  if (cachedAllowlistLoaded) applyAllowlistSettings(cachedAllowlistDoc);
}

// The network task swaps in a new list (saveAllowlist()) while the door task
// may be searching the old one, so the lookup holds allowlistMutex. The swap
// itself is a pointer move, so this never waits more than an instant.
// listKey picks the list: "card_numbers" for normal access, or
// "lockdown_override" for who may still enter during a lockdown.
bool isCardAllowedLocked(uint32_t facilityCode, uint64_t cardNumber, const char* listKey);
bool isCardAllowed(uint32_t facilityCode, uint64_t cardNumber, const char* listKey = "card_numbers") {
  if (allowlistMutex) xSemaphoreTake(allowlistMutex, portMAX_DELAY);
  bool allowed = isCardAllowedLocked(facilityCode, cardNumber, listKey);
  if (allowlistMutex) xSemaphoreGive(allowlistMutex);
  return allowed;
}
bool isCardAllowedLocked(uint32_t facilityCode, uint64_t cardNumber, const char* listKey) {
  if (!cachedAllowlistLoaded) return false;

  char strictNeedle[32];
  snprintf(strictNeedle, sizeof(strictNeedle), "%lu-%llu", (unsigned long)facilityCode, (unsigned long long)cardNumber);

  bool bareMatch = false;
  for (JsonVariant v : cachedAllowlistDoc[listKey].as<JsonArray>()) {
    const char* entry = v.as<const char*>();
    if (!entry) continue; // a non-string entry (e.g. null) - skip rather than crash
    if (strchr(entry, '-') != nullptr) {
      if (strcmp(entry, strictNeedle) == 0) return true;
    } else if (entry[0] != '\0' && strlen(entry) <= 20 && strspn(entry, "0123456789") == strlen(entry) &&
               (uint64_t)strtoull(entry, nullptr, 10) == cardNumber) {
      // Digits only: atol() on "visitor" or "12x" would have parsed to 0/12
      // and matched a card with that number.
      bareMatch = true; // keep looking: the exact card may be listed too
    }
  }
  if (!bareMatch) return false;
  for (JsonVariant v : cachedAllowlistDoc["blocked_numbers"].as<JsonArray>()) {
    const char* entry = v.as<const char*>();
    if (entry && strcmp(entry, strictNeedle) == 0) return false;
  }
  return true;
}

// Atomically moves `from` over `to`. Renaming over an existing file is the
// one step that can't leave a half-written `to` behind. If this LittleFS
// build refuses to overwrite, fall back to remove-then-rename - the one
// window where a cut loses `to` is then no worse than it always was.
bool replaceFile(const char* from, const char* to) {
  if (LittleFS.rename(from, to)) return true;
  LittleFS.remove(to);
  return LittleFS.rename(from, to);
}

// Returns whether the payload was accepted, so callers (pollAllowlist())
// can reuse the freshly-cached document for their own follow-up work
// instead of re-parsing the same body again (see checkForOtaUpdate()).
bool saveAllowlist(const String& jsonPayload) {
  // Validate BEFORE writing to flash. A malformed payload must leave the
  // cached allowlist intact, as isCardAllowed() reads it on every swipe.
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, jsonPayload);
  if (err || !doc["card_numbers"].is<JsonArray>()) {
    Serial.printf("Rejected allowlist payload (%s) - keeping previously cached allowlist\n",
                  err ? err.c_str() : "card_numbers missing or not an array");
    return false;
  }

  // The copy in RAM always matches the file. Only this task replaces it, so
  // reading it here needs no lock.
  bool unchanged = cachedAllowlistLoaded && sameSavedList(cachedAllowlistDoc, doc) && LittleFS.exists(ALLOWLIST_FILE);
  if (!unchanged) {
    // Written beside the real file and renamed over it, so a power cut
    // mid-write leaves the old, valid list in place rather than unparsable
    // JSON - which would deny every badge until the network came back.
    const String tmpPath = String(ALLOWLIST_FILE) + ".tmp";
    File f = LittleFS.open(tmpPath, "w");
    if (!f) {
      Serial.println("Failed to open allowlist temp file for write");
      return false;
    }
    size_t written = f.print(jsonPayload);
    f.close();
    if (written != jsonPayload.length() || !replaceFile(tmpPath.c_str(), ALLOWLIST_FILE)) {
      LittleFS.remove(tmpPath);
      Serial.println("Failed to store allowlist - keeping previously cached allowlist");
      return false;
    }
  }

  applyAllowlistSettings(doc);

  // Keep the in-memory match cache in sync with what was just written -
  // isCardAllowed() reads this, not the flash file, from here on.
  if (allowlistMutex) xSemaphoreTake(allowlistMutex, portMAX_DELAY);
  cachedAllowlistDoc = std::move(doc); // doc is not used past this point
  cachedAllowlistLoaded = true;
  if (allowlistMutex) xSemaphoreGive(allowlistMutex);

  Serial.println(unchanged ? "Allowlist unchanged" : "Allowlist updated and cached to flash");
  return true;
}

// ---- Reader LED feedback ---------------------------------------------------
// Only meaningful for readers with separate red/green LED control wires (see
// config.h.example).
// Idle/locked = solid red; granted swipe or active hold-open = solid green
// while door is unlocked; denied swipe = blink red twice.

void setReaderLed(bool red, bool green) {
  if (reader && reader->drivesOwnLeds()) {
    reader->showLed(red, green);
    return;
  }
  digitalWrite(READER_LED_RED_PIN, READER_LED_ACTIVE_HIGH ? (red ? HIGH : LOW) : (red ? LOW : HIGH));
  digitalWrite(READER_LED_GREEN_PIN, READER_LED_ACTIVE_HIGH ? (green ? HIGH : LOW) : (green ? LOW : HIGH));
}

void readerLedIdle();

// The denied blink (off, red, off, red) is stepped from loop(), so the next
// badge is read while it runs. Door task only, like every LED change.
#define DENIED_BLINK_STEP_MS 120UL
bool deniedBlinking = false;
unsigned long deniedBlinkStartMs = 0;

void readerLedGranted() {
  deniedBlinking = false;
  setReaderLed(false, true);
}

void readerLedDenied() {
  if (reader && reader->drivesOwnLeds()) {
    reader->flashDenied();
    return;
  }
  deniedBlinking = true;
  deniedBlinkStartMs = millis();
  setReaderLed(false, false);
}

void serviceDeniedBlink() {
  if (!deniedBlinking) return;
  unsigned long step = (millis() - deniedBlinkStartMs) / DENIED_BLINK_STEP_MS;
  if (step >= 4) readerLedIdle(); // also ends the blink
  else setReaderLed(step % 2 == 1, false);
}

// ---- Relay ---------------------------------------------------------------

volatile bool holdOpenActive = false;
volatile bool lockdownActive = false;

void setRelay(bool energized) {
  digitalWrite(RELAY_PIN, RELAY_ACTIVE_HIGH ? (energized ? HIGH : LOW) : (energized ? LOW : HIGH));
}

// The pulse is a deadline checked from loop(), not a delay(), so lockdown
// commands and the door sensor keep working during a long pulse. 0 means no
// pulse running.
volatile unsigned long unlockPulseEndMs = 0;

// Green while the door is held open or mid-pulse, otherwise red.
void readerLedIdle() {
  deniedBlinking = false;
  bool open = holdOpenActive || unlockPulseEndMs != 0;
  setReaderLed(!open, open);
}
// Guards the hold/pulse state together with the relay pin: the unlock timer
// runs on another task and must not drop the relay just after a new pulse
// or a hold-open took it over.
portMUX_TYPE relayMux = portMUX_INITIALIZER_UNLOCKED;

// The relay is dropped by a hardware timer, not only by loop() noticing the
// deadline. Whatever the door task is doing at that moment (a flash write),
// the door re-locks on time. serviceUnlockPulse()
// still runs after it to put the reader LED back and clear the deadline.
esp_timer_handle_t unlockTimer = nullptr;
void unlockTimerFired(void*) {
  portENTER_CRITICAL(&relayMux);
  unsigned long end = unlockPulseEndMs;
  // Leave it alone if cancelled, held open, or re-armed by a newer swipe
  // (whose own timer will fire).
  if (end != 0 && !holdOpenActive && (long)(millis() - end) >= -50) setRelay(false);
  portEXIT_CRITICAL(&relayMux);
}
void armUnlockTimer(unsigned long durationMs) {
  if (unlockTimer == nullptr) return;
  esp_timer_stop(unlockTimer); // fine if it wasn't running
  esp_timer_start_once(unlockTimer, (uint64_t)durationMs * 1000ULL);
}

void serviceUnlockPulse() {
  if (unlockPulseEndMs == 0) return;
  if ((long)(millis() - unlockPulseEndMs) < 0) return; // wrap-safe comparison
  unlockPulseEndMs = 0;
  // A hold-open engaged during the pulse owns the relay now - don't cut it.
  if (!holdOpenActive) setRelay(false);
  readerLedIdle();
}

// Momentary "buzz it open" — a card swipe, the HA button, or a
// one-off web GUI unlock. Returns whether it actually acted, so a
// caller (currently just the remote-unlock MQTT handler) can report an
// honest granted/denied event instead of always assuming success.
// lockdownOverride: an emergency services credential, which a lockdown lets
// through (see handleCredentialRead()). Remote unlocks never pass it.
bool triggerMomentaryUnlock(bool lockdownOverride = false) {
  if (lockdownActive && !lockdownOverride) {
    Serial.println("Lockdown active - momentary unlock refused");
    readerLedDenied();
    return false;
  }
  if (holdOpenActive) {
    // The door's already unlocked, so there's nothing to do here and —
    // importantly — we must NOT re-lock at the end of a pulse and cut
    // the hold short. Not a refusal though: the door IS open.
    Serial.println("Hold-open active - momentary unlock is a no-op");
    return true;
  }
  Serial.println("ACCESS GRANTED - pulsing relay");
  readerLedGranted();
  unsigned long durationMs = (unsigned long)cachedUnlockSeconds * 1000UL;
  portENTER_CRITICAL(&relayMux);
  setRelay(true);
  unsigned long end = millis() + durationMs;
  unlockPulseEndMs = end == 0 ? 1 : end; // 0 is reserved for "no pulse"
  portEXIT_CRITICAL(&relayMux);
  armUnlockTimer(durationMs);
  return true;
}

// Hold-open: stays engaged until released, independent of the momentary
// pulse. The backend normally releases a hold when its time is up;
// HOLD_OPEN_MAX_MS is a local backstop for an OFF that never comes.
#define HOLD_OPEN_MAX_MS (8UL * 60UL * 60UL * 1000UL)
// 0 = not engaged / no cap pending. Set in setHoldOpen(true), cleared in
// setHoldOpen(false) (including this cap's own release) and checked by
// enforceHoldOpenSafetyCap() below.
volatile unsigned long holdOpenDeadlineMs = 0;

void setHoldOpen(bool active) {
  if (!active && !holdOpenActive) {
    // A retained OFF arrives on every MQTT connect. The relay may be in the
    // middle of a badge's pulse, so only confirm the state.
    mqttPublishAsync(holdStateTopic(), "OFF", true);
    return;
  }
  portENTER_CRITICAL(&relayMux);
  holdOpenActive = active;
  setRelay(active);
  portEXIT_CRITICAL(&relayMux);
  if (active) {
    unsigned long deadline = millis() + HOLD_OPEN_MAX_MS;
    holdOpenDeadlineMs = deadline == 0 ? 1 : deadline; // 0 is reserved for "no cap pending"
  } else {
    holdOpenDeadlineMs = 0;
  }
  if (active) readerLedGranted(); else readerLedIdle();
  mqttPublishAsync(holdStateTopic(), active ? "ON" : "OFF", true);
  Serial.printf("Hold-open %s\n", active ? "ENGAGED" : "released");
}

// Publishes the current debounced reading even if unchanged, so a
// reconnecting controller reports the truth at once. Stays "propped" if this
// open period was already reported so: sending "open" again would read as the
// alert clearing.
const char* doorPositionText() {
  if (!doorSensorOpen) return "closed";
  return doorProppedPublished ? "propped" : "open";
}

void publishDoorPositionNow() {
  mqttPublishAsync(positionStateTopic(), doorPositionText(), true);
}

// Debounced read of DOOR_SENSOR_PIN, called every loop() pass. Publishes
// on every real open<->closed transition, and again as "propped" if it
// stays open past cachedProppedAlertMs without having closed - a third
// state on the same topic rather than a separate one, since "propped" is
// just "open, and it's been too long" rather than an independent fact.
void checkDoorSensor() {
  unsigned long now = millis();
  bool raw = digitalRead(DOOR_SENSOR_PIN) == HIGH;
  if (raw != doorSensorOpen) {
    if (doorSensorChangeMs == 0) {
      doorSensorChangeMs = now;
    } else if (now - doorSensorChangeMs > DOOR_SENSOR_DEBOUNCE_MS) {
      doorSensorOpen = raw;
      doorSensorChangeMs = 0;
      if (doorSensorOpen) {
        doorOpenSinceMs = now;
        doorProppedPublished = false;
        Serial.println("Door position: OPEN");
      } else {
        doorOpenSinceMs = 0;
        Serial.println("Door position: CLOSED");
      }
      publishDoorPositionNow();
    }
  } else {
    doorSensorChangeMs = 0; // reading settled back before the debounce window elapsed - not a real change
  }
  // A door held open on purpose is not propped.
  if (doorSensorOpen && !doorProppedPublished && !holdOpenActive && now - doorOpenSinceMs > cachedProppedAlertMs) {
    doorProppedPublished = true;
    Serial.println("Door position: PROPPED (open too long)");
    mqttPublishAsync(positionStateTopic(), "propped", true);
  }
}

// Lockdown: force shut. Its own flag and topic, so it can't be confused with
// hold-open. While engaged isCardAllowed() is never consulted and
// triggerMomentaryUnlock() refuses, so neither a badge nor a remote unlock
// opens the door. Engaging it also clears a hold.
//
// Kept in NVS so a reboot during a lockdown can't fail open while the broker
// is unreachable. Stored as the door slug it applies to, so a board
// re-claimed for another door doesn't inherit it. Uses its own handle on the
// "claim" namespace: this runs on the door task while the network task may be
// using claimPrefs.
Preferences lockdownPrefs;
void persistLockdown(bool active) {
  lockdownPrefs.begin("claim", false);
  if (active) {
    if (lockdownPrefs.getString("lockdown_slug", "") != cfgDoorSlug) {
      lockdownPrefs.putString("lockdown_slug", cfgDoorSlug);
    }
  } else if (lockdownPrefs.isKey("lockdown_slug")) {
    lockdownPrefs.remove("lockdown_slug");
  }
  lockdownPrefs.end();
}

void restoreLockdown() {
  lockdownPrefs.begin("claim", true);
  String slug = lockdownPrefs.getString("lockdown_slug", "");
  lockdownPrefs.end();
  if (slug.length() > 0 && slug == cfgDoorSlug) {
    lockdownActive = true;
    Serial.println("Lockdown restored from NVS - denying all badges until released");
  }
}

void setLockdown(bool active) {
  lockdownActive = active;
  persistLockdown(active);
  if (active) {
    unlockPulseEndMs = 0; // a pulse already in progress must not outlive the lockdown
    if (unlockTimer) esp_timer_stop(unlockTimer);
    // Calls setHoldOpen(false) to publish hold/state OFF and clear the
    // HOLD_OPEN_MAX_MS deadline, preventing stale "held open" MQTT state.
    if (holdOpenActive) setHoldOpen(false);
    setRelay(false);
  }
  if (!active) readerLedIdle(); // active case: loop()'s blink takes over
  mqttPublishAsync(lockdownStateTopic(), active ? "ON" : "OFF", true);
  Serial.printf("Lockdown %s\n", active ? "ENGAGED" : "released");
}

// ---- Event queue (store-and-forward) --------------------------------------

String makeEventId() {
  return String(millis()) + "-" + String(random(0, 1000000));
}

// Max file size to prevent LittleFS exhaustion and unbounded backlog growth
// during outages. New events are dropped once this limit is reached.
const size_t QUEUE_MAX_FILE_BYTES = 256UL * 1024UL;

void queueEventLocked(const String& cardStr, bool granted, const char* detail);
// Appends one event. Holds queueMutex so an upload in progress on the network
// task never sees (or removes) half a line.
void queueEvent(const String& cardStr, bool granted, const char* detail = "") {
  if (queueMutex) xSemaphoreTake(queueMutex, portMAX_DELAY);
  queueEventLocked(cardStr, granted, detail);
  if (queueMutex) xSemaphoreGive(queueMutex);
}
void queueEventLocked(const String& cardStr, bool granted, const char* detail) {
  // LittleFS.open(path, "a") on this core does not set O_CREAT, so it
  // fails outright if the file has never existed yet (e.g. every event
  // on a freshly flashed device) - create it first if needed.
  if (!LittleFS.exists(QUEUE_FILE)) {
    File create = LittleFS.open(QUEUE_FILE, "w");
    if (!create) {
      Serial.println("Failed to create event queue file");
      return;
    }
    create.close();
  } else {
    File existing = LittleFS.open(QUEUE_FILE, "r");
    size_t currentSize = existing ? existing.size() : 0;
    if (existing) existing.close();
    if (currentSize >= QUEUE_MAX_FILE_BYTES) {
      Serial.println("Event queue file at its size cap - dropping this event rather than growing further");
      return;
    }
  }
  File f = LittleFS.open(QUEUE_FILE, "a");
  if (!f) {
    Serial.println("Failed to open event queue for append");
    return;
  }
  JsonDocument doc;
  doc["device_event_id"] = makeEventId();
  doc["card_number"] = cardStr;
  doc["granted"] = granted;
  // Why a denial was a denial, when it's not just "not on the
  // allowlist" ("lockdown", or a reader problem - see reportReaderProblem()). Omitted
  // entirely rather than sent empty, to keep a normal swipe's payload
  // as small as it always was.
  if (detail[0] != '\0') doc["detail"] = detail;
  // 0 means "unknown" (backend records arrival time instead of a bogus
  // timestamp).
  // int64_t, not unsigned long: unsigned long is 32-bit on this toolchain;
  // narrowing would silently wrap past 2038.
  doc["occurred_at"] = ntpSynced ? (int64_t)time(nullptr) : (int64_t)0;
  String line;
  serializeJson(doc, line);
  f.println(line);
  f.close();
}

int postEventBatch(const String& batchJson) {
  int code = restSend("POST", "/api/controller/events", batchJson, true, true);
  restHttp.end();
  return code;
}

// Cap queued lines per POST to avoid OOM and backend limits. Oldest-first:
// remainder stays queued for the next flush pass.
const size_t QUEUE_FLUSH_BATCH_LINES = 50;
const char* QUEUE_TMP_FILE = "/event_queue.tmp";
bool lastFlushFailed = false;

void flushEventQueue() {
  if (WiFi.status() != WL_CONNECTED) return;
  // After a failure, wait the normal retry interval before trying again.
  unsigned long now = millis();
  if (lastFlushFailed && now - lastFlushAttemptMs < FLUSH_RETRY_MS) return;

  // 1. Read a batch under the lock. The door task may append more lines
  //    while the upload below is in flight; they land after restPosition.
  JsonDocument batch;
  JsonArray events = batch["events"].to<JsonArray>();
  size_t restPosition = 0;
  xSemaphoreTake(queueMutex, portMAX_DELAY);
  if (LittleFS.exists(QUEUE_FILE)) {
    File f = LittleFS.open(QUEUE_FILE, "r");
    if (f) {
      size_t lineCount = 0;
      while (f.available() && lineCount < QUEUE_FLUSH_BATCH_LINES) {
        String line = f.readStringUntil('\n');
        line.trim();
        if (line.length() == 0) continue;
        JsonDocument entry;
        if (deserializeJson(entry, line) == DeserializationError::Ok) {
          events.add(entry.as<JsonObject>());
        }
        lineCount++;
      }
      restPosition = f.position();
      f.close();
    }
  }
  xSemaphoreGive(queueMutex);
  if (restPosition == 0) return; // nothing queued
  lastFlushAttemptMs = now;

  // 2. Upload with the lock released - this is the slow part.
  int code = 200;
  if (events.size() > 0) {
    String payload;
    serializeJson(batch, payload);
    code = postEventBatch(payload);
  }

  // A 4xx that isn't about this moment (bad payload, for example) will be
  // rejected every time; keeping it would block every event behind it.
  // 401 (key rejected), 404 (door unassigned), 408 and 429 can clear.
  bool transientFailure = code < 0 || code == 401 || code == 404 || code == 408 || code == 429 || code >= 500;
  if (code >= 400 && !transientFailure) {
    // Retry one at a time to isolate bad events (schema mismatch, corrupted
    // lines) after the whole batch is rejected. Normal case still costs one
    // request for the whole batch.
    Serial.printf("Backend rejected a batch of %u events (HTTP %d) - retrying one at a time to isolate the bad one(s)\n",
                  (unsigned)events.size(), code);
    bool anyStillPending = false;
    for (JsonObject entry : events) {
      feedWatchdog();
      JsonDocument single;
      single["events"].to<JsonArray>().add(entry);
      String singlePayload;
      serializeJson(single, singlePayload);
      int singleCode = postEventBatch(singlePayload);
      if (singleCode >= 200 && singleCode < 300) continue; // stored - fine to drop below
      bool singleTransient =
          singleCode < 0 || singleCode == 401 || singleCode == 404 || singleCode == 408 || singleCode == 429 || singleCode >= 500;
      if (singleTransient) {
        anyStillPending = true; // this moment, not this event - leave it queued
        break; // no point trying the rest until it clears
      }
      Serial.println("One event in that batch was rejected on its own too - dropping just that one");
    }
    if (anyStillPending) {
      lastFlushFailed = true;
      Serial.println("Flush failed, will retry later");
      return;
    }
    // Every event in the batch is now either stored or permanently bad -
    // safe to trim the whole batch's bytes below, same as a clean success.
  } else if (!(code >= 200 && code < 300)) {
    lastFlushFailed = true;
    Serial.println("Flush failed, will retry later");
    return;
  }
  lastFlushFailed = false;

  // 3. Drop exactly the bytes read in step 1, keeping anything appended
  //    since. LittleFS can't cut from the front, so the rest is copied to
  //    a new file and swapped in.
  bool moreRemains = false;
  xSemaphoreTake(queueMutex, portMAX_DELAY);
  File src = LittleFS.open(QUEUE_FILE, "r");
  size_t size = src ? src.size() : 0;
  if (!src || size <= restPosition) {
    if (src) src.close();
    LittleFS.remove(QUEUE_FILE);
  } else {
    moreRemains = true;
    File dst = LittleFS.open(QUEUE_TMP_FILE, "w");
    bool copied = false;
    if (dst) {
      src.seek(restPosition);
      uint8_t buf[256];
      int n;
      size_t total = 0;
      while ((n = src.read(buf, sizeof(buf))) > 0) {
        if (dst.write(buf, n) != (size_t)n) break;
        total += n;
      }
      dst.close();
      copied = total == size - restPosition;
    }
    src.close();
    if (!copied || !replaceFile(QUEUE_TMP_FILE, QUEUE_FILE)) {
      // Keep the whole queue. The batch is sent again later, which the
      // backend ignores; a short copy would lose events.
      LittleFS.remove(QUEUE_TMP_FILE);
      lastFlushFailed = true;
      moreRemains = false;
      Serial.println("Could not trim the event queue - will retry later");
    }
  }
  xSemaphoreGive(queueMutex);
  Serial.printf("Flushed %u queued events%s\n", (unsigned)events.size(), moreRemains ? " (more remain)" : "");
  if (moreRemains) flushRequested = true; // next batch on the next pass
}

// ---- MQTT ------------------------------------------------------------------

void publishLastEvent(const String& cardStr, bool granted, const char* source, const char* detail = "") {
  JsonDocument doc;
  doc["result"] = granted ? "granted" : "denied";
  // Redact card_number only when source is "card" (real badge/PIN read).
  // Other sources like "remote-unlock" are descriptive labels, not
  // credentials, and must remain visible. Prevents broadcasting clonable
  // credentials in cleartext on retained MQTT topics.
  doc["card_number"] = (strcmp(source, "card") == 0) ? "(redacted)" : cardStr;
  doc["source"] = source; // "card", or "remote" for an MQTT command
  if (detail[0] != '\0') doc["detail"] = detail;
  doc["uptime_s"] = uptimeSeconds();
  String payload;
  serializeJson(doc, payload);
  mqttPublishAsync(lastEventTopic(), payload.c_str(), true);
}

void addHaDevice(JsonDocument& doc) {
  JsonObject device = doc["device"].to<JsonObject>();
  JsonArray ids = device["identifiers"].to<JsonArray>();
  ids.add("door-" + cfgDoorSlug);
  device["name"] = cfgDoorName + " Controller";
  device["manufacturer"] = "DIY";
  device["model"] = "ESP32 Door Controller";
}

void publishDiscoveryEntity(const String& component, const String& objectId, JsonDocument& doc) {
  String topic = "homeassistant/" + component + "/door_" + objectId + "/config";
  String payload;
  serializeJson(doc, payload);
  mqttClient.publish(topic.c_str(), payload.c_str(), true);
}

// Publishes Home Assistant MQTT-discovery configs (retained) so a door
// controller and its entities appear automatically in HA with no
// manual YAML: a button to trigger unlock, a connectivity sensor tied
// to this device's availability (LWT), and a last-access sensor.
void publishHaDiscovery() {
  {
    JsonDocument doc;
    doc["name"] = cfgDoorName + " Unlock";
    doc["unique_id"] = "door_" + cfgDoorSlug + "_unlock";
    doc["command_topic"] = unlockSetTopic();
    doc["payload_press"] = "PRESS";
    doc["availability_topic"] = statusTopic();
    doc["payload_available"] = "online";
    doc["payload_not_available"] = "offline";
    addHaDevice(doc);
    publishDiscoveryEntity("button", cfgDoorSlug + "_unlock", doc);
  }
  {
    JsonDocument doc;
    doc["name"] = cfgDoorName + " Status";
    doc["unique_id"] = "door_" + cfgDoorSlug + "_status";
    doc["state_topic"] = statusTopic();
    doc["payload_on"] = "online";
    doc["payload_off"] = "offline";
    doc["device_class"] = "connectivity";
    addHaDevice(doc);
    publishDiscoveryEntity("binary_sensor", cfgDoorSlug + "_status", doc);
  }
  {
    JsonDocument doc;
    doc["name"] = cfgDoorName + " Last Access";
    doc["unique_id"] = "door_" + cfgDoorSlug + "_last_access";
    doc["state_topic"] = lastEventTopic();
    doc["value_template"] = "{{ value_json.result }}";
    doc["json_attributes_topic"] = lastEventTopic();
    doc["availability_topic"] = statusTopic();
    doc["payload_available"] = "online";
    doc["payload_not_available"] = "offline";
    addHaDevice(doc);
    publishDiscoveryEntity("sensor", cfgDoorSlug + "_last_access", doc);
  }
  {
    JsonDocument doc;
    doc["name"] = cfgDoorName + " Hold Open";
    doc["unique_id"] = "door_" + cfgDoorSlug + "_hold";
    doc["command_topic"] = holdSetTopic();
    doc["state_topic"] = holdStateTopic();
    doc["availability_topic"] = statusTopic();
    doc["payload_available"] = "online";
    doc["payload_not_available"] = "offline";
    addHaDevice(doc);
    publishDiscoveryEntity("switch", cfgDoorSlug + "_hold", doc);
  }
  {
    // Second discovery entity for HA's lock domain (locked/unlocked). Kept
    // alongside the switch for existing dashboards/automations. Payload/state
    // strings are remapped to the same "ON"/"OFF" the device already sends
    // and understands.
    JsonDocument doc;
    doc["name"] = cfgDoorName + " Lock";
    doc["unique_id"] = "door_" + cfgDoorSlug + "_lock";
    doc["command_topic"] = holdSetTopic();
    doc["state_topic"] = holdStateTopic();
    doc["payload_lock"] = "OFF";
    doc["payload_unlock"] = "ON";
    doc["state_locked"] = "OFF";
    doc["state_unlocked"] = "ON";
    doc["availability_topic"] = statusTopic();
    doc["payload_available"] = "online";
    doc["payload_not_available"] = "offline";
    addHaDevice(doc);
    publishDiscoveryEntity("lock", cfgDoorSlug + "_lock", doc);
  }
  {
    // Read-only status only - deliberately no command entity here.
    // Triggering a lockdown is a fan-out-by-location action owned by
    // the backend (routers/admin.py's lockdown_location()), not a
    // per-door toggle HA could use to bypass that.
    JsonDocument doc;
    doc["name"] = cfgDoorName + " Lockdown";
    doc["unique_id"] = "door_" + cfgDoorSlug + "_lockdown";
    doc["state_topic"] = lockdownStateTopic();
    doc["payload_on"] = "ON";
    doc["payload_off"] = "OFF";
    doc["device_class"] = "safety";
    doc["availability_topic"] = statusTopic();
    doc["payload_available"] = "online";
    doc["payload_not_available"] = "offline";
    addHaDevice(doc);
    publishDiscoveryEntity("binary_sensor", cfgDoorSlug + "_lockdown", doc);
  }
  Serial.println("Home Assistant discovery published");
}

// Restarts once no unlock pulse is running, so a restart never cuts a door's
// open time short (bounded: a pulse is at most 120 s).
void restartWhenDoorIdle() {
  unsigned long start = millis();
  while (unlockPulseEndMs != 0 && millis() - start < 130000UL) {
    feedWatchdog();
    delay(100);
  }
  delay(200);
  ESP.restart();
}

// Runs on the network task. Door commands are only recorded here; the door
// task acts on them (serviceRemoteRequests()), so the relay and the lock
// state are only ever changed from one place.
void mqttCallback(char* topic, byte* payload, unsigned int length) {
  String body;
  body.reserve(length);
  for (unsigned int i = 0; i < length; i++) body += (char)payload[i];
  String t(topic);

  if (t == allowlistTopic()) {
    // The payload is only a "something changed" trigger; the list itself
    // comes over REST, which has no MQTT buffer limit.
    // Only a flag here - see reqPoll. netLoopOnce() polls once
    // mqttClient.loop() has returned.
    Serial.println("Allowlist change signaled via MQTT - polling for current list");
    reqPoll = true;
  } else if (t == unlockSetTopic()) {
    // Exact literal required (matches trigger_momentary_unlock()'s own
    // payload). Prevents stray retained messages from re-popping the door on
    // every reconnect. Empty bodies (MQTT retain clears) are ignored rather
    // than treated as commands.
    if (body == "PRESS") {
      portENTER_CRITICAL(&remoteRequestMux);
      reqUnlock = true;
      portEXIT_CRITICAL(&remoteRequestMux);
    } else {
      Serial.println("unlock/set got an unrecognized payload - ignoring");
    }
  } else if (t == holdSetTopic()) {
    // Only "ON" or "OFF" accepted; unrecognized payloads are ignored.
    if (body == "ON") {
      portENTER_CRITICAL(&remoteRequestMux);
      reqHold = 1;
      portEXIT_CRITICAL(&remoteRequestMux);
    } else if (body == "OFF") {
      portENTER_CRITICAL(&remoteRequestMux);
      reqHold = 0;
      portEXIT_CRITICAL(&remoteRequestMux);
    } else {
      Serial.println("hold/set got an unrecognized payload - ignoring");
    }
  } else if (t == lockdownSetTopic()) {
    // Same reasoning as hold/set above, but the stakes are higher here:
    // the old "anything but ON means release" default meant a malformed
    // or stray-cleared message could silently end an active lockdown.
    if (body == "ON") {
      portENTER_CRITICAL(&remoteRequestMux);
      reqLockdown = 1;
      portEXIT_CRITICAL(&remoteRequestMux);
    } else if (body == "OFF") {
      portENTER_CRITICAL(&remoteRequestMux);
      reqLockdown = 0;
      portEXIT_CRITICAL(&remoteRequestMux);
    } else {
      Serial.println("lockdown/set got an unrecognized payload - ignoring");
    }
  } else if (t == statusTopic()) {
    // The last word of another board on this door (one just replaced, or our
    // own session from before a drop). We are here, so say so again.
    if (body == "offline") reqSayOnline = true;
  } else if (t == restartSetTopic()) {
    // Exact literal "RESTART" required. A retained "restart" used to cause a
    // boot loop on every reconnect. reqRestart is just a flag; the actual
    // flush+restart never runs inline in this callback.
    if (body == "RESTART") {
      Serial.println("Remote restart requested (admin or backend automation)");
      reqRestart = true;
    } else {
      Serial.println("restart/set got an unrecognized payload - ignoring");
    }
  }
}

// Door task: act on commands the network task recorded. Lockdown first, so
// a hold or unlock that arrived with it is judged against the new state.
void serviceRemoteRequests() {
  portENTER_CRITICAL(&remoteRequestMux);
  bool unlock = reqUnlock;
  int8_t hold = reqHold;
  int8_t lockdown = reqLockdown;
  reqUnlock = false;
  reqHold = -1;
  reqLockdown = -1;
  portEXIT_CRITICAL(&remoteRequestMux);

  if (lockdown >= 0) {
    bool active = lockdown == 1;
    bool changed = (active != lockdownActive);
    setLockdown(active);
    if (changed) {
      String cardStr = active ? "lockdown-start" : "lockdown-end";
      queueEvent(cardStr, true);
      publishLastEvent(cardStr, true, "remote");
      flushRequested = true;
    }
  }
  if (hold >= 0) {
    if (lockdownActive) {
      Serial.println("Lockdown active - ignoring hold/set");
    } else {
      bool active = hold == 1;
      bool changed = (active != holdOpenActive);
      setHoldOpen(active);
      if (changed) {
        String cardStr = active ? "hold-open-start" : "hold-open-end";
        queueEvent(cardStr, true);
        publishLastEvent(cardStr, true, "remote");
        flushRequested = true;
      }
    }
  }
  if (unlock) {
    Serial.println("Momentary unlock triggered (HA or web GUI)");
    bool acted = triggerMomentaryUnlock();
    String cardStr = "remote-unlock";
    queueEvent(cardStr, acted);
    publishLastEvent(cardStr, acted, "remote");
    flushRequested = true;
  }
}

// Fetches this controller's own MQTT username/password. Authenticated by
// its per-device API key over the TLS REST channel; the broker's ACL then
// confines that login to this door's own topics. Cached in NVS so a
// reboot (or a backend outage) doesn't need it again.
bool fetchMqttCredentials() {
  int code = restSend("GET", "/api/controller/mqtt-credentials", "", false, false);
  if (code != 200) {
    Serial.printf("MQTT credential fetch failed, HTTP %d\n", code);
    logTlsError("mqtt-credentials", httpsClient);
    restHttp.end();
    return false;
  }
  JsonDocument doc;
  // getString(), not the raw stream: on a kept-open connection the stream
  // has no end-of-response to stop at.
  DeserializationError err = deserializeJson(doc, restHttp.getString());
  restHttp.end();
  String user = doc["username"] | "";
  String pass = doc["password"] | "";
  if (err || user.length() == 0 || pass.length() == 0) {
    Serial.println("MQTT credential response was malformed - ignoring");
    return false;
  }
  saveMqttCredentials(user, pass);
  Serial.printf("Fetched MQTT credentials for %s\n", user.c_str());
  return true;
}

// ---- Link diagnostics -------------------------------------------------------
// Why a board drops off is otherwise invisible: the broker only sees a
// silent client, Mist only sees its side. Every Wi-Fi and broker drop is
// written to a small RAM log with the driver's own reason code, and sent on
// doors/<slug>/diag once the board is back online. Lost on a restart (the
// reset reason is reported separately).
enum LinkLogKind : uint8_t {
  LL_WIFI_LOST = 1,      // code = wifi_err_reason_t, bssid/rssi from the event
  LL_WIFI_JOINED = 2,    // bssid, channel
  LL_MQTT_LOST = 3,      // code = PubSubClient state when the session ended
  LL_MQTT_FAILED = 4,    // code = PubSubClient state after a failed connect
  LL_HEARTBEAT_FAILED = 5,
  LL_ROAM = 6,           // code 0 = weak signal, 1 = repeated drops; bssid = the AP moved to, rssi = its signal
  // 7 was "chosen AP stopped answering", sent by older firmware
  LL_RADIO_RESTART = 8,  // code 0 = restarted, 1 = the driver refused to stop or start
};
struct LinkLogEntry {
  uint32_t seq;
  uint32_t atSec;   // millis()/1000 of the most recent occurrence
  uint16_t count;   // identical entries in a row are merged
  uint8_t kind;
  int16_t code;
  int8_t rssi;
  uint8_t channel;
  uint8_t bssid[6];
};
const int LINK_LOG_SIZE = 32;
LinkLogEntry linkLog[LINK_LOG_SIZE];
int linkLogCount = 0;      // entries held (oldest dropped when full)
uint32_t linkLogNextSeq = 1;
uint32_t linkLogSentSeq = 0;  // everything up to here has been published
uint32_t linkLogDropped = 0;  // unsent entries pushed out by newer ones
portMUX_TYPE linkLogMux = portMUX_INITIALIZER_UNLOCKED;

// Safe from the Wi-Fi event task as well as the network task.
void linkLogAdd(uint8_t kind, int code, int rssi, uint8_t channel, const uint8_t* bssid) {
  uint32_t nowSec = uptimeSeconds();
  uint8_t b[6] = {0};
  if (bssid) memcpy(b, bssid, 6);
  portENTER_CRITICAL(&linkLogMux);
  LinkLogEntry* last = linkLogCount ? &linkLog[linkLogCount - 1] : nullptr;
  // A reconnect loop raises the same failure every few seconds. Fold it into
  // one entry (count + time of the latest) unless that entry was sent already.
  if (last && last->kind == kind && last->code == code && memcmp(last->bssid, b, 6) == 0 &&
      last->seq > linkLogSentSeq && nowSec - last->atSec < 600 && last->count < 65535) {
    last->count++;
    last->atSec = nowSec;
    if (rssi) last->rssi = (int8_t)rssi;
  } else {
    if (linkLogCount == LINK_LOG_SIZE) {
      if (linkLog[0].seq > linkLogSentSeq) linkLogDropped++;
      memmove(&linkLog[0], &linkLog[1], sizeof(LinkLogEntry) * (LINK_LOG_SIZE - 1));
      linkLogCount--;
    }
    LinkLogEntry& e = linkLog[linkLogCount++];
    e.seq = linkLogNextSeq++;
    e.atSec = nowSec;
    e.count = 1;
    e.kind = kind;
    e.code = (int16_t)code;
    e.rssi = (int8_t)rssi;
    e.channel = channel;
    memcpy(e.bssid, b, 6);
  }
  portEXIT_CRITICAL(&linkLogMux);
}

void onWifiEvent(arduino_event_id_t event, arduino_event_info_t info) {
  if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
    linkLogAdd(LL_WIFI_LOST, info.wifi_sta_disconnected.reason, info.wifi_sta_disconnected.rssi, 0,
               info.wifi_sta_disconnected.bssid);
  } else if (event == ARDUINO_EVENT_WIFI_STA_CONNECTED) {
    linkLogAdd(LL_WIFI_JOINED, 0, 0, info.wifi_sta_connected.channel, info.wifi_sta_connected.bssid);
  }
}

void bssidHex(const uint8_t* b, char* out) {
  snprintf(out, 13, "%02x%02x%02x%02x%02x%02x", b[0], b[1], b[2], b[3], b[4], b[5]);
}

// ---- Trouble counter ---------------------------------------------------------
// A drop of the broker session, a failed broker connect, a lost Wi-Fi
// association or a heartbeat that couldn't be written. Several separate ones
// close together mean this AP isn't working for us even if its signal looks
// fine. See link_trouble.h for what counts as separate.
LinkTrouble linkTrouble;

void noteTrouble() { linkTrouble.note(millis()); }

// ---- Scanning and roaming --------------------------------------------------------
// An ESP32 stays on the access point it joined for as long as that AP answers
// at all, however weak. Three things start a background scan for our SSID
// (the connection stays up while it runs):
// - a survey, two minutes after the first broker connect and then hourly,
//   only to report what the board hears (doors/<slug>/diag);
// - a weak signal for a while: move if another AP is clearly stronger;
// - repeated drops (LinkTrouble): the AP may not hear us even though we
//   hear it well. Move to another AP that is not much weaker, and stay off
//   this one for a while.
// A move joins the chosen AP by BSSID; if it stops answering, restartWifiRadio()
// joins any AP again.
const int ROAM_WEAK_RSSI_DBM = -72;                         // at or below this counts as poor
const unsigned long ROAM_WEAK_FOR_MS = 3UL * 60UL * 1000UL;  // poor for this long before scanning
const unsigned long ROAM_MIN_GAP_MS = 15UL * 60UL * 1000UL;  // at most one weak-signal scan per this long
const int ROAM_MIN_GAIN_DB = 10;                            // weak signal: candidate must beat the current AP by this
const unsigned long ROAM_TROUBLE_GAP_MS = 20UL * 60UL * 1000UL; // at most one trouble scan per this long
const int ROAM_TROUBLE_MAX_LOSS_DB = 10;                    // trouble: candidate may be this much weaker
const int ROAM_TROUBLE_FLOOR_DBM = -80;                     // ...but no weaker than this
const unsigned long ROAM_AVOID_MS = 2UL * 60UL * 60UL * 1000UL; // an AP left for trouble is skipped this long
const unsigned long SURVEY_FIRST_MS = 2UL * 60UL * 1000UL;
const unsigned long SURVEY_INTERVAL_MS = 60UL * 60UL * 1000UL;
const int SCAN_REPORT_MAX = 6;

enum ScanPurpose : uint8_t { SCAN_SURVEY = 0, SCAN_WEAK = 1, SCAN_TROUBLE = 2 };
unsigned long roamWeakSinceMs = 0;
unsigned long roamLastScanMs = 0;
unsigned long roamLastTroubleScanMs = 0;
unsigned long surveyDueMs = 0;   // 0 = not scheduled yet (set on the first broker connect)
bool roamScanRunning = false;
uint8_t roamScanPurpose = SCAN_SURVEY;
uint8_t roamAvoidBssid[6] = {0};
unsigned long roamAvoidUntilMs = 0;

struct ScanHit { uint8_t bssid[6]; int8_t rssi; uint8_t channel; };
ScanHit scanReport[SCAN_REPORT_MAX];
int scanReportCount = 0;
uint8_t scanReportPurpose = SCAN_SURVEY;
uint8_t scanReportCurrent[6] = {0};
int8_t scanReportCurrentRssi = 0;
uint32_t scanReportAtSec = 0;
bool scanReportPending = false;

bool roamAvoiding(const uint8_t* b) {
  return roamAvoidUntilMs != 0 && (long)(roamAvoidUntilMs - millis()) > 0 && memcmp(b, roamAvoidBssid, 6) == 0;
}

void startScan(uint8_t purpose) {
  // async, no hidden networks, active scan, 120 ms per channel, all channels, this SSID only
  if (WiFi.scanNetworks(true, false, false, 120, 0, WIFI_SSID) == WIFI_SCAN_RUNNING) {
    roamScanRunning = true;
    roamScanPurpose = purpose;
    Serial.printf("Wi-Fi scan started (%s)\n",
                  purpose == SCAN_TROUBLE ? "repeated drops" : purpose == SCAN_WEAK ? "weak signal" : "survey");
  }
}

void roamTo(const uint8_t* bssid, int channel, int rssi, uint8_t why) {
  // The sockets die with the association. Close them here so nothing
  // blocks on them; the broker's will marks this door offline until the
  // new session is up.
  linkLogAdd(LL_ROAM, why, rssi, channel, bssid);
  mqttUp = false; // a deliberate move is not a lost session
  closeRestConnection();
  mqttWifiClient.stop();
  WiFi.disconnect();
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD, channel, bssid);
  lastWifiReconnectAttemptMs = millis();
  roamWeakSinceMs = 0;
}

void finishScan() {
  int16_t found = WiFi.scanComplete();
  if (found == WIFI_SCAN_RUNNING) return;
  roamScanRunning = false;
  uint8_t current[6] = {0};
  uint8_t* cur = WiFi.BSSID();
  if (cur) memcpy(current, cur, 6);
  int currentRssi = WiFi.RSSI();

  // Strongest first, our SSID only (the scan filter should already do that).
  scanReportCount = 0;
  int bestIdx = -1, bestRssi = -127;
  for (int16_t i = 0; i < found; i++) {
    if (WiFi.SSID((uint8_t)i) != WIFI_SSID) continue;
    uint8_t* b = WiFi.BSSID((uint8_t)i);
    if (!b) continue;
    int rssi = WiFi.RSSI((uint8_t)i);
    ScanHit hit;
    memcpy(hit.bssid, b, 6);
    hit.rssi = (int8_t)rssi;
    hit.channel = (uint8_t)WiFi.channel((uint8_t)i);
    int pos = scanReportCount;
    while (pos > 0 && scanReport[pos - 1].rssi < hit.rssi) pos--;
    if (pos < SCAN_REPORT_MAX) {
      int last = scanReportCount < SCAN_REPORT_MAX ? scanReportCount : SCAN_REPORT_MAX - 1;
      for (int j = last; j > pos; j--) scanReport[j] = scanReport[j - 1];
      scanReport[pos] = hit;
      if (scanReportCount < SCAN_REPORT_MAX) scanReportCount++;
    }
    if (memcmp(b, current, 6) == 0 || roamAvoiding(b)) continue;
    if (rssi > bestRssi) { bestRssi = rssi; bestIdx = i; }
  }
  uint8_t bestBssid[6] = {0};
  int bestChannel = 0;
  if (bestIdx >= 0) {
    memcpy(bestBssid, WiFi.BSSID((uint8_t)bestIdx), 6);
    bestChannel = WiFi.channel((uint8_t)bestIdx);
  }
  WiFi.scanDelete();
  memcpy(scanReportCurrent, current, 6);
  scanReportCurrentRssi = (int8_t)currentRssi;
  scanReportPurpose = roamScanPurpose;
  scanReportAtSec = uptimeSeconds();
  scanReportPending = true;
  if (found < 0 || WiFi.status() != WL_CONNECTED || currentRssi == 0 || bestIdx < 0) return;

  if (roamScanPurpose == SCAN_WEAK && bestRssi >= currentRssi + ROAM_MIN_GAIN_DB) {
    Serial.printf("Roam: moving to a stronger AP (%d dBm, was %d dBm)\n", bestRssi, currentRssi);
    roamTo(bestBssid, bestChannel, bestRssi, 0);
  } else if (roamScanPurpose == SCAN_TROUBLE && bestRssi >= currentRssi - ROAM_TROUBLE_MAX_LOSS_DB &&
             bestRssi >= ROAM_TROUBLE_FLOOR_DBM) {
    Serial.printf("Roam: repeated drops on this AP - trying another (%d dBm, current %d dBm)\n", bestRssi,
                  currentRssi);
    memcpy(roamAvoidBssid, current, 6);
    roamAvoidUntilMs = millis() + ROAM_AVOID_MS;
    if (roamAvoidUntilMs == 0) roamAvoidUntilMs = 1;
    roamTo(bestBssid, bestChannel, bestRssi, 1);
  } else {
    Serial.printf("Roam check: staying (current %d dBm, best other %d dBm)\n", currentRssi, bestRssi);
  }
}

void serviceRoaming() {
  unsigned long now = millis();
  if (roamScanRunning) { finishScan(); return; }
  if (WiFi.status() != WL_CONNECTED) {
    roamWeakSinceMs = 0;
    return;
  }
  if (unlockPulseEndMs != 0) return; // not while a door is being held open by a pulse

  if (linkTrouble.repeated(now) && (roamLastTroubleScanMs == 0 || now - roamLastTroubleScanMs > ROAM_TROUBLE_GAP_MS)) {
    roamLastTroubleScanMs = now == 0 ? 1 : now;
    startScan(SCAN_TROUBLE);
    return;
  }

  int rssi = WiFi.RSSI();
  if (rssi == 0 || rssi > ROAM_WEAK_RSSI_DBM) {
    roamWeakSinceMs = 0;
  } else if (roamWeakSinceMs == 0) {
    roamWeakSinceMs = now == 0 ? 1 : now;
  } else if (now - roamWeakSinceMs >= ROAM_WEAK_FOR_MS &&
             (roamLastScanMs == 0 || now - roamLastScanMs >= ROAM_MIN_GAP_MS)) {
    roamLastScanMs = now == 0 ? 1 : now;
    startScan(SCAN_WEAK);
    return;
  }

  if (surveyDueMs != 0 && (long)(now - surveyDueMs) >= 0) {
    surveyDueMs = now + SURVEY_INTERVAL_MS;
    if (surveyDueMs == 0) surveyDueMs = 1;
    startScan(SCAN_SURVEY);
  }
}

// ---- Crash reports ------------------------------------------------------------
// After a crash ESP-IDF saves a core dump to the coredump partition, which
// survives reboots and updates. At boot its summary is sent on
// doors/<slug>/diag; the backend turns the addresses into function names
// (firmware-builder /symbolize). The dump is erased once the report has been
// published, so each crash is reported once. "crash_ver" in NVS records which
// version was running.
struct CrashReport {
  bool pending = false;
  char task[17] = {0};
  uint32_t pc = 0;
  uint32_t bt[16] = {0};
  uint32_t depth = 0;
  bool corrupted = false;
  char elfSha[65] = {0};
  uint32_t cause = 0;
  uint32_t vaddr = 0;
  char version[24] = {0};
};
CrashReport crashReport;
Preferences crashPrefs;

void loadCrashReport() {
  if (esp_core_dump_image_check() != ESP_OK) return;
  esp_core_dump_summary_t* sum = (esp_core_dump_summary_t*)calloc(1, sizeof(esp_core_dump_summary_t));
  if (!sum) return;
  esp_reset_reason_t why = esp_reset_reason();
  crashPrefs.begin("crash", false);
  String ver = crashPrefs.getString("ver", "");
  if (ver.length() == 0 && (why == ESP_RST_PANIC || why == ESP_RST_TASK_WDT || why == ESP_RST_INT_WDT)) {
    ver = FIRMWARE_VERSION;  // this boot follows the crash directly
    crashPrefs.putString("ver", ver);
  }
  crashPrefs.end();
  if (esp_core_dump_get_summary(sum) == ESP_OK) {
    strlcpy(crashReport.task, sum->exc_task, sizeof(crashReport.task));
    crashReport.pc = sum->exc_pc;
    crashReport.depth = sum->exc_bt_info.depth > 16 ? 16 : sum->exc_bt_info.depth;
    for (uint32_t i = 0; i < crashReport.depth; i++) crashReport.bt[i] = sum->exc_bt_info.bt[i];
    crashReport.corrupted = sum->exc_bt_info.corrupted;
    strlcpy(crashReport.elfSha, (const char*)sum->app_elf_sha256, sizeof(crashReport.elfSha));
    crashReport.cause = sum->ex_info.exc_cause;
    crashReport.vaddr = sum->ex_info.exc_vaddr;
    strlcpy(crashReport.version, ver.c_str(), sizeof(crashReport.version));
    crashReport.pending = true;
    Serial.printf("Saved crash found: task %s, PC 0x%08lx, build %s - will report it\n", crashReport.task,
                  (unsigned long)crashReport.pc, crashReport.elfSha);
  } else {
    // A dump we can't summarise is no use to anyone; clear it so the next
    // crash can be saved.
    esp_core_dump_image_erase();
  }
  free(sum);
}

// After the report is published. Network task only.
void clearCrashReport() {
  crashReport.pending = false;
  feedWatchdog();
  esp_core_dump_image_erase();  // 64 KB flash erase
  feedWatchdog();
  crashPrefs.begin("crash", false);
  crashPrefs.remove("ver");
  crashPrefs.end();
}

// Sends one waiting diagnostics message per call: a crash report, the latest
// scan, or up to eight log entries. Network task only, broker connected.
unsigned long lastDiagSendMs = 0;
void sendDiagnostics() {
  if (!mqttClient.connected()) return;
  unsigned long now = millis();
  if (lastDiagSendMs != 0 && now - lastDiagSendMs < 2000UL) return;
  uint32_t nowSec = now / 1000UL;
  char hex[13];
  JsonDocument doc;
  if (crashReport.pending) {
    JsonObject crash = doc["crash"].to<JsonObject>();
    crash["task"] = crashReport.task;
    crash["pc"] = crashReport.pc;
    crash["cause"] = crashReport.cause;
    crash["vaddr"] = crashReport.vaddr;
    crash["sha"] = crashReport.elfSha;
    if (crashReport.version[0]) crash["ver"] = crashReport.version;
    if (crashReport.corrupted) crash["bt_corrupt"] = true;
    JsonArray bt = crash["bt"].to<JsonArray>();
    for (uint32_t i = 0; i < crashReport.depth; i++) bt.add(crashReport.bt[i]);
    String body;
    serializeJson(doc, body);
    lastDiagSendMs = now == 0 ? 1 : now;
    if (mqttClient.publish(diagTopic().c_str(), body.c_str(), false)) clearCrashReport();
    return;
  }
  if (scanReportPending) {
    JsonObject scan = doc["scan"].to<JsonObject>();
    scan["ago"] = nowSec - scanReportAtSec;
    scan["why"] = scanReportPurpose == SCAN_TROUBLE ? "trouble" : scanReportPurpose == SCAN_WEAK ? "weak" : "survey";
    bssidHex(scanReportCurrent, hex);
    scan["cur"] = hex;
    scan["cur_rssi"] = scanReportCurrentRssi;
    JsonArray aps = scan["aps"].to<JsonArray>();
    for (int i = 0; i < scanReportCount; i++) {
      JsonObject ap = aps.add<JsonObject>();
      bssidHex(scanReport[i].bssid, hex);
      ap["b"] = hex;
      ap["r"] = scanReport[i].rssi;
      ap["ch"] = scanReport[i].channel;
    }
  } else {
    LinkLogEntry batch[8];
    int n = 0;
    uint32_t dropped;
    portENTER_CRITICAL(&linkLogMux);
    for (int i = 0; i < linkLogCount && n < 8; i++) {
      if (linkLog[i].seq > linkLogSentSeq) batch[n++] = linkLog[i];
    }
    dropped = linkLogDropped;
    portEXIT_CRITICAL(&linkLogMux);
    if (n == 0) return;
    if (dropped) doc["dropped"] = dropped;
    JsonArray log = doc["log"].to<JsonArray>();
    for (int i = 0; i < n; i++) {
      JsonObject e = log.add<JsonObject>();
      e["k"] = batch[i].kind;
      e["c"] = batch[i].code;
      e["n"] = batch[i].count;
      e["ago"] = nowSec - batch[i].atSec;
      if (batch[i].rssi) e["r"] = batch[i].rssi;
      if (batch[i].channel) e["ch"] = batch[i].channel;
      static const uint8_t zero[6] = {0};
      if (memcmp(batch[i].bssid, zero, 6) != 0) {
        bssidHex(batch[i].bssid, hex);
        e["b"] = hex;
      }
    }
    String body;
    serializeJson(doc, body);
    lastDiagSendMs = now == 0 ? 1 : now;
    if (mqttClient.publish(diagTopic().c_str(), body.c_str(), false)) {
      portENTER_CRITICAL(&linkLogMux);
      linkLogSentSeq = batch[n - 1].seq;
      linkLogDropped -= dropped;
      portEXIT_CRITICAL(&linkLogMux);
    }
    return;
  }
  String body;
  serializeJson(doc, body);
  lastDiagSendMs = now == 0 ? 1 : now;
  if (mqttClient.publish(diagTopic().c_str(), body.c_str(), false)) scanReportPending = false;
}

// One small publish a minute over the connection that is already open.
// If the write fails the socket is dead in a way the library hasn't noticed
// yet, so drop it (without a clean DISCONNECT, so the broker still fires the
// "offline" will) and let mqttReconnect() start again.
void sendHeartbeat() {
  if (!mqttClient.connected()) return;
  unsigned long now = millis();
  if (lastHeartbeatMs != 0 && now - lastHeartbeatMs < HEARTBEAT_INTERVAL_MS) return;
  lastHeartbeatMs = now == 0 ? 1 : now;
  size_t queued = 0;
  if (LittleFS.exists(QUEUE_FILE)) {
    File q = LittleFS.open(QUEUE_FILE, "r");
    if (q) { queued = q.size(); q.close(); }
  }
  char body[200];
  char bssid[13] = "";
  uint8_t* cur = WiFi.BSSID();
  if (cur) bssidHex(cur, bssid);
  // "tx" is the transmit power the driver reports, in quarter-dBm; "bssid"
  // and "ch" are the AP the board is joined to, as the board sees it.
  snprintf(body, sizeof(body),
           "{\"rssi\":%d,\"up\":%lu,\"heap\":%u,\"blk\":%u,\"q\":%u,\"tx\":%d,\"bssid\":\"%s\",\"ch\":%d}",
           (int)WiFi.RSSI(), (unsigned long)uptimeSeconds(), (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap(),
           (unsigned)queued, (int)WiFi.getTxPower(), bssid, (int)WiFi.channel());
  if (!mqttClient.publish(heartbeatTopic().c_str(), body, false)) {
    Serial.println("Heartbeat could not be written - dropping the MQTT connection to reconnect");
    linkLogAdd(LL_HEARTBEAT_FAILED, 0, WiFi.RSSI(), 0, cur); // netLoopOnce() counts the lost session
    mqttWifiClient.stop();
  }
}

void mqttReconnect() {
  if (mqttClient.connected()) return;
  // At most one attempt per interval (the first after a drop is immediate);
  // see mqttRetryDelayMs.
  unsigned long now = millis();
  if (lastMqttAttemptMs != 0 && now - lastMqttAttemptMs < mqttRetryDelayMs) return;
  lastMqttAttemptMs = now;
  if (cfgMqttUser.length() == 0 && !fetchMqttCredentials()) {
    lastMqttAttemptMs = max(millis(), 1UL);
    return; // retried at the next interval
  }
  // Its own ID per board: with a shared one, two boards set to the same door
  // would disconnect each other for ever.
  String clientId = "door-" + cfgDoorSlug + "-" + macSuffix();
  String willTopic = statusTopic();
  bool ok = mqttClient.connect(
      clientId.c_str(), cfgMqttUser.c_str(), cfgMqttPass.c_str(), willTopic.c_str(), 1, true, "offline");
  if (ok) {
    lastMqttAttemptMs = 0;
    mqttRetryDelayMs = MQTT_RETRY_INTERVAL_MS;
    lastHeartbeatMs = 0; // send one straight away
    mqttAuthFailures = 0;
    if (surveyDueMs == 0) {
      surveyDueMs = millis() + SURVEY_FIRST_MS;
      if (surveyDueMs == 0) surveyDueMs = 1;
    }
    confirmOtaHealthy();
    mqttClient.publish(willTopic.c_str(), "online", true);
    // Current truth on every connect, sent directly: this is the network task.
    // A door already reported propped stays "propped" here. Sending "open"
    // made the backend log (and email) a propped-door alert as cleared on
    // every reconnect, and the alert was never raised again.
    mqttClient.publish(positionStateTopic().c_str(), doorPositionText(), true);
    mqttClient.publish(holdStateTopic().c_str(), holdOpenActive ? "ON" : "OFF", true);
    mqttClient.publish(lockdownStateTopic().c_str(), lockdownActive ? "ON" : "OFF", true);
    mqttClient.subscribe(allowlistTopic().c_str(), 1);
    mqttClient.subscribe(unlockSetTopic().c_str(), 1);
    mqttClient.subscribe(holdSetTopic().c_str(), 1);
    mqttClient.subscribe(lockdownSetTopic().c_str(), 1);
    mqttClient.subscribe(restartSetTopic().c_str(), 1);
    mqttClient.subscribe(statusTopic().c_str(), 1);
    publishHaDiscovery();
    Serial.println("MQTT connected and subscribed");
  } else {
    int state = mqttClient.state();
    lastMqttAttemptMs = max(millis(), 1UL); // wait from the end of a slow attempt, not its start
    mqttRetryDelayMs = min(mqttRetryDelayMs * 2UL, MQTT_RETRY_MAX_MS);
    Serial.printf("MQTT connect failed, state=%d - next try in %lus\n", state, mqttRetryDelayMs / 1000UL);
    linkLogAdd(LL_MQTT_FAILED, state, WiFi.RSSI(), 0, WiFi.BSSID());
    // A rejected login is not the AP's fault; anything else may be.
    if (state != 4 && state != 5) noteTrouble();
    logTlsError("mqtt", mqttWifiClient);
    // 4 = bad credentials, 5 = not authorized: the broker doesn't accept
    // what we have. Could be a rotated password (re-claim, server secret
    // change) or just the broker not having reloaded a brand-new login
    // yet - so only after two in a row throw the cached login away and
    // fetch a fresh one on the next attempt, rather than hammering the
    // backend for it every 10 seconds.
    if (state == 4 || state == 5) {
      if (++mqttAuthFailures >= 2) {
        Serial.println("MQTT login rejected twice - discarding cached credentials, will fetch new ones");
        forgetMqttCredentials();
        mqttAuthFailures = 0;
      }
    } else {
      mqttAuthFailures = 0;
    }
  }
}

// ---- REST poll fallback -----------------------------------------------------

// A key the backend no longer accepts (controller deleted, or re-claimed
// while running) must not leave the board silent forever. After this many
// rejected polls it keeps serving badges from its cache but looks in the
// background for a re-claim.
const int REAUTH_AFTER_REJECTED_POLLS = 3;
const unsigned long RECLAIM_CHECK_INTERVAL_MS = 60UL * 1000UL;
int consecutiveRejectedPolls = 0;
bool awaitingReclaim = false;
unsigned long lastReclaimCheckMs = 0;

// Setting the country resets the transmit-power ceiling to that country's
// limit, so call this before setTxPower(). The second argument is false so the
// configured country applies, not whatever an access point advertises.
void applyWifiCountry() {
#ifdef WIFI_COUNTRY
  esp_err_t cerr = esp_wifi_set_country_code(WIFI_COUNTRY, false);
  if (cerr != ESP_OK) {
    Serial.printf("Wi-Fi country %s refused (%s) - keeping the default\n", WIFI_COUNTRY, esp_err_to_name(cerr));
  }
#endif
}

// ---- Wi-Fi transmit power ------------------------------------------------
// Set per controller from the server ("wifi_tx_power" in the poll response)
// and kept in NVS so it applies from boot: "max", a fixed level in dBm, or
// "auto". Network task only (plus setup(), before that task exists).
// How auto decides is in tx_auto.h.
const wifi_power_t TX_LEVELS[] = {WIFI_POWER_21dBm, WIFI_POWER_17dBm, WIFI_POWER_15dBm,
                                  WIFI_POWER_13dBm, WIFI_POWER_11dBm, WIFI_POWER_8_5dBm};
const int TX_LEVEL_COUNT = sizeof(TX_LEVELS) / sizeof(TX_LEVELS[0]);
static_assert(TX_LEVEL_COUNT == txauto::LEVEL_COUNT, "TX_LEVELS must match txauto::LEVEL_DBM");
const float* const TX_LEVEL_DBM = txauto::LEVEL_DBM;

// Used until the server sends a setting; auto starts at 15 dBm. Same default
// as the server's (models.Controller.wifi_tx_power_setting).
const char* const TX_DEFAULT_MODE = "auto";
// An unclaimed board gets no polls, so serviceTxPower()'s rescue can't help
// it: if it can't join Wi-Fi at the default within this long, use maximum.
const unsigned long TX_UNCLAIMED_RESCUE_MS = 2UL * 60UL * 1000UL;

Preferences radioPrefs;
String cfgTxPowerMode = TX_DEFAULT_MODE;
int txLevelIdx = 0;                 // level currently applied
txauto::Auto txAuto;
unsigned long txLastChangeMs = 0;
unsigned long lastServerReplyMs = 0; // last HTTP answer of any kind (0 = none yet)
unsigned long linkSteadySinceMs = 0; // 0 = MQTT not connected
const unsigned long TX_FIXED_RESCUE_MS = 45UL * 60UL * 1000UL;
// Shorter than WIFI_DOWN_RESTART_MS: the restart would otherwise come first
// every time and maximum would never be tried.
const unsigned long TX_FIXED_WIFI_RESCUE_MS = 5UL * 60UL * 1000UL;
unsigned long lastPollOkMs = 0;

// How strongly the AP hears this board, from Mist via the server
// ("ap_rssi" / "ap_rssi_age_s" in the poll). Used by auto, see tx_auto.h.
const unsigned long AP_SIGNAL_STALE_MS = 45UL * 60UL * 1000UL;
bool apSignalKnown = false;
int apSignalRssi = 0;
unsigned long apSignalReceivedMs = 0;
unsigned long apSignalMeasuredMs = 0;
bool apSignalMeasuredValid = false; // false when it predates this boot

void noteApSignal(JsonDocument& doc) {
  if (!doc["ap_rssi"].is<int>() || !doc["ap_rssi_age_s"].is<long>()) {
    apSignalKnown = false;
    return;
  }
  int rssi = doc["ap_rssi"].as<int>();
  long ageS = doc["ap_rssi_age_s"].as<long>();
  if (rssi < -127 || rssi >= 0 || ageS < 0 || ageS > 3600) {
    apSignalKnown = false;
    return;
  }
  unsigned long now = millis();
  apSignalKnown = true;
  apSignalRssi = rssi;
  apSignalReceivedMs = now;
  unsigned long ageMs = (unsigned long)ageS * 1000UL;
  apSignalMeasuredValid = ageMs <= now;
  apSignalMeasuredMs = apSignalMeasuredValid ? now - ageMs : 0;
}

void applyTxLevel(int idx) {
  if (idx < 0) idx = 0;
  if (idx >= TX_LEVEL_COUNT) idx = TX_LEVEL_COUNT - 1;
  if (!WiFi.setTxPower(TX_LEVELS[idx])) {
    Serial.println("setTxPower() failed - radio not started yet?");
    return;
  }
  if (idx != txLevelIdx) Serial.printf("Wi-Fi transmit power -> %.1f dBm\n", TX_LEVEL_DBM[idx]);
  txLevelIdx = idx;
  txLastChangeMs = millis();
}

// The fixed level nearest to a "17" / "8.5" style setting; -1 if not a number.
int txLevelForFixed(const String& mode) {
  float want = mode.toFloat();
  if (want < 1.0f) return -1;
  int best = 0;
  for (int i = 1; i < TX_LEVEL_COUNT; i++) {
    if (fabsf(TX_LEVEL_DBM[i] - want) < fabsf(TX_LEVEL_DBM[best] - want)) best = i;
  }
  return best;
}

// Applies a mode. Anything unrecognised means maximum.
void applyTxPowerMode(const String& mode) {
  cfgTxPowerMode = mode;
  if (mode == "auto") {
    txAuto.reset(millis());
    applyTxLevel(txAuto.level);
    return;
  }
  int fixed = mode == "max" ? -1 : txLevelForFixed(mode);
  applyTxLevel(fixed < 0 ? 0 : fixed);
}

void loadTxPowerMode() {
  radioPrefs.begin("radio", true);
  String mode = radioPrefs.getString("tx_mode", TX_DEFAULT_MODE);
  radioPrefs.end();
  applyTxPowerMode(mode);
}

// From a successful poll: adopt a changed setting and remember it.
void noteServerTxPowerMode(const char* mode) {
  if (!mode || !*mode || strlen(mode) > 8 || cfgTxPowerMode == mode) return;
  Serial.printf("Wi-Fi transmit power setting: %s -> %s\n", cfgTxPowerMode.c_str(), mode);
  radioPrefs.begin("radio", false);
  radioPrefs.putString("tx_mode", mode);
  radioPrefs.end();
  applyTxPowerMode(String(mode));
}

// The broker session just ended.
void noteLinkTrouble() {
  if (cfgTxPowerMode == "auto") txAuto.onDrop(millis()); // serviceTxPower() applies it
}

void serviceTxPower() {
  unsigned long now = millis();
  if (otaPendingVerify && txLevelIdx != 0 && now - otaPendingSinceMs > OTA_TX_RESCUE_MS) {
    Serial.println("New firmware hasn't reached the server yet - using maximum transmit power");
    applyTxLevel(0);
    if (cfgTxPowerMode == "auto") txAuto.forceMax(now);
    return;
  }
  if (cfgTxPowerMode != "auto") {
    // A fixed low level that turns out too weak would leave the board unable
    // to hear that the setting was changed back. With no good poll, or no
    // Wi-Fi, for this long, use maximum until a poll gets through
    // (notePollResult() then returns to the fixed level).
    bool noWifi = wifiDownSinceMs != 0 && now - wifiDownSinceMs > TX_FIXED_WIFI_RESCUE_MS;
    if (txLevelIdx != 0 && (noWifi || now - lastPollOkMs > TX_FIXED_RESCUE_MS)) {
      Serial.println("Server out of reach at the fixed transmit power - using maximum until a poll gets through");
      applyTxLevel(0);
    }
    return;
  }
  txauto::Inputs in;
  in.wifiUp = WiFi.status() == WL_CONNECTED;
  in.serverUp = mqttUp || (lastServerReplyMs != 0 && now - lastServerReplyMs < txauto::MINUTE);
  in.rssi = in.wifiUp ? WiFi.RSSI() : 0;
  in.steadyForMs = linkSteadySinceMs == 0 ? 0 : now - linkSteadySinceMs;
  in.apKnown = apSignalKnown && now - apSignalReceivedMs < AP_SIGNAL_STALE_MS;
  in.apAtThisLevel = apSignalMeasuredValid && (long)(apSignalMeasuredMs - txLastChangeMs) >= 0;
  in.apRssi = apSignalRssi;
  int level = txAuto.tick(now, in);
  if (level != txLevelIdx) applyTxLevel(level);
}

// Wi-Fi has been down for a while and reconnecting isn't working: shut the
// driver down completely and start it again, then join whichever AP is best.
// Reconnecting alone leaves a wedged driver as it is.
// Settings kept by the Arduino objects survive this (host name, scan and sort
// method, no auto-reconnect, no modem sleep); the country and the transmit
// power live in the driver and must be set again, in that order.
void restartWifiRadio() {
  Serial.println("Wi-Fi still down - restarting the radio");
  closeRestConnection();
  mqttWifiClient.stop();
  feedWatchdog();
  WiFi.scanDelete();
  roamScanRunning = false; // its "done" event will never arrive
  bool off = WiFi.mode(WIFI_OFF);
  delay(200);
  feedWatchdog();
  // STA.begin() waits for the interface to start, which setTxPower() needs.
  bool on = WiFi.STA.begin();
  if (on) {
    applyWifiCountry();
    int level = txLevelIdx;
    txLevelIdx = 0; // the driver starts at maximum; correct if the next call fails
    applyTxLevel(level);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  }
  linkLogAdd(LL_RADIO_RESTART, off && on ? 0 : 1, 0, 0, nullptr);
  lastWifiReconnectAttemptMs = millis();
  feedWatchdog();
}

// Called at the end of every poll attempt: when the next one is due.
void notePollResult(bool ok) {
  if (ok) {
    lastPollOkMs = millis();
    if (cfgTxPowerMode != "auto" && cfgTxPowerMode != "max") {
      int fixed = txLevelForFixed(cfgTxPowerMode);
      if (fixed >= 0 && fixed != txLevelIdx) applyTxLevel(fixed);
    }
    consecutivePollFailures = 0;
    nextPollDelayMs = POLL_INTERVAL_MS;
  } else {
    unsigned long delayMs = POLL_RETRY_FIRST_MS << min(consecutivePollFailures, 3);
    if (consecutivePollFailures < 100) consecutivePollFailures++;
    nextPollDelayMs = min(delayMs, POLL_INTERVAL_MS);
  }
}

void pollAllowlist() {
  lastPollMs = millis();
  if (WiFi.status() != WL_CONNECTED) { notePollResult(false); return; }

  int code = restSend("GET", "/api/controller/allowlist", "", false, true);
  if (code > 0) {
    lastServerReplyMs = millis(); // any answer, even a refusal, means the link works
    if (lastServerReplyMs == 0) lastServerReplyMs = 1;
  }
  if (code == 401) {
    consecutiveRejectedPolls++;
    if (consecutiveRejectedPolls >= REAUTH_AFTER_REJECTED_POLLS && !awaitingReclaim) {
      awaitingReclaim = true;
      Serial.println("API key rejected repeatedly - serving the cached list and waiting for a re-claim");
    }
  }
  if (code == 200) {
    consecutiveRejectedPolls = 0;
    awaitingReclaim = false;
    // A reachable backend that accepts this device's key is the same health
    // signal an MQTT connect is. Without it, a broker outage during a fleet
    // OTA rolls back a good build.
    confirmOtaHealthy();
    int len = restHttp.getSize();
    // getSize() returns -1 when Content-Length is missing; treat as unbounded
    // to prevent getString() from allocating arbitrary heap memory.
    if (len < 0 || len > MAX_ALLOWLIST_RESPONSE_BYTES) {
      Serial.printf("Poll response too large or size unknown (%d bytes) - ignoring\n", len);
    } else {
      String body = restHttp.getString();
      // Reuse cachedAllowlistDoc for the OTA check to avoid parsing the body
      // twice. If saveAllowlist fails, skip the OTA check to avoid using
      // stale data from a previous successful poll.
      if (saveAllowlist(body)) {
        noteServerTxPowerMode(cachedAllowlistDoc["wifi_tx_power"] | "");
        noteApSignal(cachedAllowlistDoc);
        checkForOtaUpdate(cachedAllowlistDoc);
      }
    }
  } else {
    Serial.printf("Poll fallback failed, HTTP %d\n", code);
    logTlsError("poll", httpsClient);
  }
  notePollResult(code == 200);
  restHttp.end();
}

// ---- Time sync -------------------------------------------------------------
// There is no clock battery, so every boot starts at 0. The time is needed to
// stamp events and to check certificate dates: a board at 1970 can't connect
// at all. SNTP needs internet access, which a school network may block, so:
// * boot waits a bounded time for SNTP, never forever;
// * without it the clock is raised to this build's own stamp
//   (FIRMWARE_VERSION), always later than the certificates' issue date, so
//   TLS works. ntpSynced stays false and events are sent as "time unknown";
// * SNTP keeps retrying, and ntpSynced flips true when it lands.
const unsigned long NTP_SYNC_TIMEOUT_MS = 10000;

void onNtpSynced(struct timeval* tv) {
  ntpSynced = true;
}

// SNTP is given IP addresses, never host names. Arduino's hostByName() calls
// dns_clear_cache() without lwIP's core lock when an interface gains or loses
// its IP; if an SNTP lookup is in flight, its callback then starts another
// one without the lock and the board aborts. The names are resolved here with
// lwip_getaddrinfo, which doesn't clear the cache, and again every
// NTP_RESOLVE_INTERVAL_MS.
const unsigned long NTP_RESOLVE_INTERVAL_MS = 12UL * 60UL * 60UL * 1000UL;
unsigned long lastNtpResolveMs = 0;

bool resolveIPv4(const char* name, ip_addr_t* out) {
  struct addrinfo hints;
  memset(&hints, 0, sizeof(hints));
  hints.ai_family = AF_INET;
  struct addrinfo* res = nullptr;
  if (lwip_getaddrinfo(name, nullptr, &hints, &res) != 0 || res == nullptr) return false;
  struct sockaddr_in* sin = (struct sockaddr_in*)res->ai_addr;
  ip_addr_set_ip4_u32(out, sin->sin_addr.s_addr);
  lwip_freeaddrinfo(res);
  return true;
}

void startNtp() {
  // UTC - matches the backend's naive-UTC convention throughout. A locally
  // configured server (config.h NTP_SERVER) goes first, for networks that
  // block outbound NTP; the public pool stays as a fallback.
#ifdef NTP_SERVER
  const char* names[] = {NTP_SERVER, "pool.ntp.org", "time.nist.gov"};
#else
  const char* names[] = {"pool.ntp.org", "time.nist.gov"};
#endif
  const int count = sizeof(names) / sizeof(names[0]);
  ip_addr_t addrs[3];
  int found = 0;
  for (int i = 0; i < count && found < 3; i++) {
    feedWatchdog();
    if (resolveIPv4(names[i], &addrs[found])) found++;
  }
  lastNtpResolveMs = millis();
  if (lastNtpResolveMs == 0) lastNtpResolveMs = 1;
  if (found == 0) {
    Serial.println("NTP: could not resolve any time server - will retry");
    return;
  }
  setenv("TZ", "UTC0", 1);
  tzset();
  if (esp_sntp_enabled()) esp_sntp_stop();
  esp_sntp_setoperatingmode(ESP_SNTP_OPMODE_POLL);
  for (int i = 0; i < 3; i++) esp_sntp_setservername(i, nullptr);
  for (int i = 0; i < found; i++) esp_sntp_setserver(i, &addrs[i]);
  sntp_set_time_sync_notification_cb(onNtpSynced);
  esp_sntp_init();
}

// Seconds since epoch for FIRMWARE_VERSION when it's the GUI builder's
// "YYYYMMDDHHMMSS" UTC stamp; 0 for anything else.
// Uses int64_t throughout, not `long` - `long` is 32-bit on this Xtensa
// toolchain. A build stamp far in the future would silently overflow
// days*86400 in 32-bit arithmetic.
time_t buildStampEpoch() {
  const char* v = FIRMWARE_VERSION;
  if (strlen(v) != 14) return 0;
  for (int i = 0; i < 14; i++) if (v[i] < '0' || v[i] > '9') return 0;
  auto num = [&](int at, int len) { int n = 0; for (int i = 0; i < len; i++) n = n * 10 + (v[at + i] - '0'); return n; };
  int64_t y = num(0, 4), mo = num(4, 2), d = num(6, 2), h = num(8, 2), mi = num(10, 2), se = num(12, 2);
  if (y < 2020 || mo < 1 || mo > 12 || d < 1 || d > 31) return 0;
  // Days since 1970-01-01 (Howard Hinnant's days_from_civil).
  y -= mo <= 2;
  int64_t era = (y >= 0 ? y : y - 399) / 400;
  int64_t yoe = y - era * 400;
  int64_t doy = (153 * (mo + (mo > 2 ? -3 : 9)) + 2) / 5 + d - 1;
  int64_t doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  int64_t days = era * 146097 + doe - 719468;
  return (time_t)(days * 86400 + h * 3600 + mi * 60 + se);
}

bool syncTimeViaNtp() {
  startNtp();
  Serial.print("Syncing time via NTP");
  unsigned long start = millis();
  while (!ntpSynced && millis() - start < NTP_SYNC_TIMEOUT_MS) {
    delay(250);
    Serial.print(".");
  }
  if (ntpSynced) {
    Serial.println(" synced");
    return true;
  }
  time_t floorEpoch = buildStampEpoch();
  if (floorEpoch != 0 && time(nullptr) < floorEpoch) {
    struct timeval tv = {floorEpoch, 0};
    settimeofday(&tv, nullptr);
    Serial.println(" no NTP reply - clock set to this firmware's build time so TLS can still validate certificates; events will be sent as time-unknown until NTP syncs");
  } else {
    Serial.println(" no NTP reply - retrying in the background");
  }
  return false;
}

// ---- Setup / loop -------------------------------------------------------------

// Bounded WiFi wait at boot for an ALREADY-CLAIMED device only (see
// setup()) - long enough for a normal AP to come up, short enough that a
// controller with a real job to do (serving cached badges) doesn't sit
// silently unresponsive for minutes after a power outage just because
// the AP happens to still be down. loop()'s own WiFi-reconnect logic
// takes over once setup() returns either way.
const unsigned long WIFI_BOOT_TIMEOUT_MS = 15UL * 1000UL;

bool netBootNeedsNetwork = false;
const uint32_t NET_TASK_STACK_BYTES = 16384; // TLS handshakes and the OTA verify run on this stack
void netTask(void*);

void setup() {
  Serial.begin(115200);
  // Set the idle level BEFORE pinMode(OUTPUT), so the relay doesn't glitch.
  // This needs gpio_set_level(): on Arduino core 3.x digitalWrite() does
  // nothing on a pin that hasn't had pinMode() called yet.
  gpio_set_level((gpio_num_t)RELAY_PIN, RELAY_ACTIVE_HIGH ? 0 : 1);
  pinMode(RELAY_PIN, OUTPUT);
  pinMode(0, INPUT_PULLUP); // BOOT button, polled from loop() — see checkBootHoldReset()
  // PWM, not plain digitalWrite - this pin needs smoothly varying
  // brightness for updateStatusLed()'s breathing effect, not just on/off.
  ledcAttach(LED_PIN, STATUS_LED_PWM_FREQ_HZ, STATUS_LED_PWM_RESOLUTION_BITS);
  writeStatusLedDuty(0);
  pinMode(READER_LED_RED_PIN, OUTPUT);
  pinMode(READER_LED_GREEN_PIN, OUTPUT);
  readerLedIdle();
  pinMode(DOOR_SENSOR_PIN, INPUT_PULLUP);
  doorSensorOpen = digitalRead(DOOR_SENSOR_PIN) == HIGH; // initial reading, unpublished until first MQTT connect
  if (doorSensorOpen) doorOpenSinceMs = millis();
  // Shared between the two tasks - see "Two tasks" near the top.
  allowlistMutex = xSemaphoreCreateMutex();
  queueMutex = xSemaphoreCreateMutex();
  mqttOutbox = xQueueCreate(12, sizeof(OutMsg));
  esp_timer_create_args_t unlockTimerArgs = {};
  unlockTimerArgs.callback = &unlockTimerFired;
  unlockTimerArgs.dispatch_method = ESP_TIMER_TASK;
  unlockTimerArgs.name = "unlock";
  esp_timer_create(&unlockTimerArgs, &unlockTimer);

  checkForRollback(); // before anything else — pure local NVS/partition state
  startWatchdog(); // from here on a hang in setup() or loop() resets the board
  loadCrashReport(); // sent once the broker is connected - see sendDiagnostics()

  if (!LittleFS.begin(true)) {
    Serial.println("LittleFS mount failed");
  }
  loadAllowlistFromFlash(); // into RAM - see isCardAllowed()'s comment

  // Whether this device already has a job to do locally, independent of the
  // network, decides how long we're willing to block below.
  bool claimed = loadClaim();
  if (claimed) {
    // Start serving cached badges now, before Wi-Fi: a board rebooting with
    // its access point down must not deny badges while it waits.
    restoreLockdown();
    selectCardReader();
    reader->begin();
  }

  WiFi.mode(WIFI_STA);
  // This app's own paced retry (the network task's WIFI_RECONNECT_RETRY_MS
  // timer) is the only reconnect path; the framework's would race it.
  WiFi.setAutoReconnect(false);
  // Modem sleep (the default) parks the radio between beacons. It saves
  // power this mains-fed board doesn't need to save, and costs dropped and
  // late packets on a marginal link.
  WiFi.setSleep(false);
  // The default connects to the FIRST access point it finds with this
  // SSID. Scan every channel and take the strongest instead - in a
  // building with several APs the first one heard is often not the nearest.
  WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);
  WiFi.onEvent(onWifiEvent);
  WiFi.setSortMethod(WIFI_CONNECT_AP_BY_SIGNAL);
  applyWifiCountry(); // before the transmit power, see there
  // Transmit power is per controller (max, fixed or auto), from the server
  // and saved in NVS; with nothing saved it is TX_DEFAULT_MODE. What the
  // radio really uses is reported in X-Wifi-Tx-Power-Dbm.
  loadTxPowerMode();
  if (claimed) {
    String wifiHostname = buildWifiHostname();
    WiFi.setHostname(wifiHostname.c_str());
    Serial.print("WiFi hostname set to: ");
    Serial.println(wifiHostname);
  }
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  mqttWifiClient.setCACert(ROOT_CA_PEM);
  httpsClient.setCACert(ROOT_CA_PEM);
  // Default is 120 s. Ten is enough for a working link and bounds how long
  // one attempt against an unreachable server holds the network task.
  httpsClient.setHandshakeTimeout(10);
  mqttWifiClient.setHandshakeTimeout(10);

  mqttClient.setServer(MQTT_HOST, MQTT_PORT);
  mqttClient.setCallback(mqttCallback);
  // Default PubSubClient buffer (256 bytes) is too small for HA discovery
  // payloads.
  mqttClient.setBufferSize(2048);
  mqttClient.setKeepAlive(MQTT_KEEPALIVE_S);
  // How long connect() waits for the broker's reply once TLS is up.
  mqttClient.setSocketTimeout(10);

  if (!claimed) {
    // Unclaimed: no cached list and no door to run, so there is nothing to
    // do without the network. Wait for it here, as before.
    Serial.print("Connecting to WiFi");
    unsigned long wifiWaitStart = millis();
    while (WiFi.status() != WL_CONNECTED) {
      if (txLevelIdx != 0 && millis() - wifiWaitStart > TX_UNCLAIMED_RESCUE_MS) {
        Serial.println("\nNo Wi-Fi at the default transmit power - using maximum");
        applyTxLevel(0);
        txAuto.forceMax(millis());
      }
      keepWifiRetrying();
      feedWatchdog();
      delay(500);
      Serial.print(".");
    }
    Serial.println(" connected");
    Serial.print("MAC address: ");
    Serial.println(WiFi.macAddress());
    // TLS checks certificate dates against this clock, so set it before
    // the first request (waitForClaim()'s announce).
    syncTimeViaNtp();
    waitForClaim(); // blocks until an admin claims this MAC in the web GUI
    restoreLockdown(); // before loop() can evaluate any badge
    selectCardReader(); // cfgReaderType was just populated by waitForClaim()'s saveClaim()
    reader->begin();
  }

  // A claimed board does not wait for Wi-Fi at all: the reader is already
  // running from the cached list, and the network task below brings the
  // link up in the background.
  netBootNeedsNetwork = claimed;
  xTaskCreatePinnedToCore(netTask, "net", NET_TASK_STACK_BYTES, nullptr, 1, nullptr, 0);
}

// ---- Network task --------------------------------------------------------------

void drainMqttOutbox() {
  OutMsg msg;
  while (xQueueReceive(mqttOutbox, &msg, 0) == pdTRUE) {
    // Not connected: drop it. State topics are re-sent on the next connect.
    if (mqttClient.connected()) mqttClient.publish(msg.topic, msg.payload, msg.retain);
  }
}

// For a board already claimed at boot: the Wi-Fi wait, the clock and the
// first poll.
void netBootstrap() {
  if (netBootNeedsNetwork) {
    Serial.println("Network task: waiting for WiFi");
    unsigned long wifiStart = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - wifiStart < WIFI_BOOT_TIMEOUT_MS) {
      feedWatchdog();
      delay(250);
    }
    if (WiFi.status() == WL_CONNECTED) {
      Serial.print("WiFi connected, MAC address: ");
      Serial.println(WiFi.macAddress());
      syncTimeViaNtp();
    } else {
      Serial.println("WiFi not connected yet - will keep retrying");
      // No network even to try NTP: raise the clock to this build's own
      // stamp so TLS validates the moment Wi-Fi does come up.
      time_t floorEpoch = buildStampEpoch();
      if (floorEpoch != 0 && time(nullptr) < floorEpoch) {
        struct timeval tv = {floorEpoch, 0};
        settimeofday(&tv, nullptr);
      }
    }
  }
  feedWatchdog();
  loadMqttCredentials();
  pollAllowlist();
}

// The broker session ended without us closing it. Must be called before
// reconnecting, or a drop repaired within the same pass is never counted.
void noteSessionLost() {
  linkSteadySinceMs = 0;
  linkLogAdd(LL_MQTT_LOST, mqttClient.state(), WiFi.RSSI(), 0, WiFi.BSSID());
  noteTrouble();
  noteLinkTrouble();
}

void netLoopOnce() {
  unsigned long now = millis();
  bool mqttWasUp = mqttUp;

  if (awaitingReclaim && WiFi.status() == WL_CONNECTED && now - lastReclaimCheckMs > RECLAIM_CHECK_INTERVAL_MS) {
    lastReclaimCheckMs = now;
    if (tryAnnounce()) {
      Serial.println("Re-claimed while running - restarting to pick up the new key");
      restartWhenDoorIdle();
    }
    feedWatchdog();
  }

  if (WiFi.status() == WL_CONNECTED) {
    wifiDownSinceMs = 0;
    if (!mqttClient.connected()) {
      if (mqttUp) noteSessionLost();
      mqttReconnect();
      mqttUp = mqttClient.connected();
      feedWatchdog();
    }
    mqttClient.loop();
    if (reqRestart) {
      // Acted on here, not inline in mqttCallback() - see reqRestart's
      // own comment. mqttClient.loop() has fully returned by this point,
      // so flushEventQueue()'s blocking HTTP call and
      // restartWhenDoorIdle()'s up-to-130s wait are safely off
      // PubSubClient's own call stack.
      reqRestart = false;
      // A clean disconnect suppresses the broker's will, so say "offline"
      // ourselves; the next connect republishes "online".
      mqttClient.publish(statusTopic().c_str(), "offline", true);
      flushEventQueue();
      restartWhenDoorIdle();
    }
    if (reqSayOnline) {
      reqSayOnline = false;
      mqttClient.publish(statusTopic().c_str(), "online", true);
    }
    if (reqPoll) {
      reqPoll = false;
      pollAllowlist(); // sets lastPollMs and nextPollDelayMs itself
      feedWatchdog();
    }
    bool stillUp = mqttClient.connected();
    if (mqttUp && !stillUp) noteSessionLost(); // an update clears mqttUp itself
    mqttUp = stillUp;
    if (mqttUp && linkSteadySinceMs == 0) {
      linkSteadySinceMs = millis();
      if (linkSteadySinceMs == 0) linkSteadySinceMs = 1;
    }
    if (!mqttUp) linkSteadySinceMs = 0;
    drainMqttOutbox();
    sendHeartbeat();
    sendDiagnostics();
    // If the boot-time NTP sync timed out the clock is still at its
    // build-stamp floor. SNTP retries on its own; re-kick it now and then.
    // Either way the server names are re-resolved every 12 hours, since
    // SNTP itself only knows their addresses (see startNtp()).
    if (lastNtpResolveMs == 0 || // Wi-Fi came up too late for the attempt at boot
        (!ntpSynced && millis() - lastNtpRetryMs > NTP_RETRY_INTERVAL_MS) ||
        (lastNtpResolveMs != 0 && millis() - lastNtpResolveMs > NTP_RESOLVE_INTERVAL_MS)) {
      lastNtpRetryMs = millis();
      startNtp();
    }
  } else {
    mqttUp = false;
    linkSteadySinceMs = 0;
    if (mqttWasUp) noteLinkTrouble();
    if (wifiDownSinceMs == 0) {
      noteTrouble();  // the reason code comes from onWifiEvent()
      wifiDownSinceMs = millis();
      if (wifiDownSinceMs == 0) wifiDownSinceMs = 1;
      wifiRadioRestartDueMs = millis() + WIFI_RADIO_RESTART_FIRST_MS;
    }
    if ((long)(millis() - wifiRadioRestartDueMs) >= 0) {
      wifiRadioRestartDueMs = millis() + WIFI_RADIO_RESTART_AGAIN_MS;
      restartWifiRadio();
    }
    if (millis() - lastWifiReconnectAttemptMs > WIFI_RECONNECT_RETRY_MS) {
      lastWifiReconnectAttemptMs = millis();
      Serial.println("WiFi disconnected - attempting reconnect");
      WiFi.reconnect();
    }
    if (millis() - wifiDownSinceMs > WIFI_DOWN_RESTART_MS) {
      Serial.println("WiFi has been down for 10+ minutes with no successful reconnect - restarting to clear a possibly wedged WiFi stack");
      restartWhenDoorIdle();
    }
  }

  // Cleared once past, or it would look like the future again after ~25 days.
  if (roamAvoidUntilMs != 0 && (long)(millis() - roamAvoidUntilMs) >= 0) roamAvoidUntilMs = 0;
  serviceRoaming();
  serviceTxPower();
  closeIdleRestConnection();

  if (millis() - lastPollMs > nextPollDelayMs) {
    pollAllowlist(); // sets lastPollMs and nextPollDelayMs itself
    feedWatchdog();
  }
  // Upload events as soon as the door task queues one, and on a timer for
  // anything left over. flushEventQueue() does its own back-off after a
  // failure.
  if (flushRequested || millis() - lastFlushCheckMs > FLUSH_RETRY_MS) {
    flushRequested = false;
    lastFlushCheckMs = millis();
    flushEventQueue();
    feedWatchdog();
  }
}

void netTask(void*) {
  esp_task_wdt_add(NULL);
  netBootstrap();
  for (;;) {
    feedWatchdog();
    netLoopOnce();
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

// ---- Door task (Arduino loop) ----------------------------------------------------
// Nothing in here may wait on the network.

// Shared by badge read and keypad PIN entry. Facility code 99 is reserved for
// PINs, matching the webgui's auto-fill convention. No separate PIN path
// exists below this point: the same lockdown check, event queue/publish, and
// relay trigger are used.
bool handleCredentialRead(uint32_t facilityCode, uint64_t cardNumber) {
  // Sized for a 64-bit card number (20 digits) plus the facility code.
  char cardStr[32];
  snprintf(cardStr, sizeof(cardStr), "%lu-%llu", (unsigned long)facilityCode,
           (unsigned long long)cardNumber);
  // During a lockdown only the emergency services list is consulted; the
  // normal list is never even evaluated. The event carries why.
  bool emergencyEntry = lockdownActive && isCardAllowed(facilityCode, cardNumber, "lockdown_override");
  bool allowed = lockdownActive ? emergencyEntry : isCardAllowed(facilityCode, cardNumber);

  const char* detail = emergencyEntry ? "lockdown_override" : (lockdownActive ? "lockdown" : "");
  Serial.printf("Card read: %s -> %s%s\n", cardStr, allowed ? "GRANTED" : "DENIED",
                emergencyEntry ? " (emergency services, through lockdown)" : (lockdownActive ? " (lockdown active)" : ""));
  if (allowed) triggerMomentaryUnlock(emergencyEntry); else readerLedDenied();

  queueEvent(String(cardStr), allowed, detail);
  publishLastEvent(String(cardStr), allowed, "card", detail);
  flushRequested = true; // the network task uploads it
  // Returned so a keypad PIN entry can count consecutive wrong guesses
  // (see notePinResult()) - a badge read ignores this, nothing else needs it.
  return allowed;
}

// PIN entry state - a standard Wiegand keypad (see card_reader.h's
// lastKeypadKey()) sends one keystroke per frame, never buffered by the
// reader itself (that needs factory configuration HID has to enable), so
// accumulating keystrokes into a PIN is this firmware's job.
#define PIN_FACILITY_CODE 99
// Auto-submits after this many digits, no "#" needed. "#" still submits early
// and "*" clears.
#define PIN_EXPECTED_DIGITS 5
#define PIN_MAX_DIGITS 10
// Matches the reader's own documented inter-key window (5355A-900 section
// 5.3: "five (5) seconds between key entries... all keys entered are
// cleared"), applied here as the idle-reset for this firmware's own
// accumulation since the reader's internal length-buffer option (which
// would otherwise do this) isn't enabled.
#define PIN_ENTRY_TIMEOUT_MS 5000UL
char pinBuffer[PIN_MAX_DIGITS + 1] = {0};
uint8_t pinLen = 0;
unsigned long lastPinKeyMs = 0;

// 5 wrong PINs in a row locks keypad entry for 5 minutes. Badge swipes are
// unaffected.
#define PIN_LOCKOUT_THRESHOLD 5
#define PIN_LOCKOUT_MS (5UL * 60UL * 1000UL)
uint8_t pinFailureCount = 0;
unsigned long pinLockedUntilMs = 0; // 0 = not locked

// Called with the outcome of every completed PIN submission (never a badge
// read - see handleCredentialRead()'s own comment). A correct PIN clears
// the count; the 5th wrong one in a row starts the lockout.
void notePinResult(bool allowed) {
  if (allowed) {
    pinFailureCount = 0;
    return;
  }
  if (lockdownActive) return; // refused by the lockdown, not a wrong PIN
  pinFailureCount++;
  if (pinFailureCount >= PIN_LOCKOUT_THRESHOLD) {
    unsigned long until = millis() + PIN_LOCKOUT_MS;
    pinLockedUntilMs = until == 0 ? 1 : until; // 0 is reserved for "not locked"
    Serial.println("PIN lockout engaged - 5 wrong entries in a row");
  }
}

// Call every loop() iteration (door task - holdOpenActive/setRelay are
// door-task state). Releases a hold-open that's been engaged past its
// safety cap with nothing else ever telling it to stop - see
// setHoldOpen()'s own comment (above, near HOLD_OPEN_MAX_MS) for exactly
// which gap this closes. Queues/publishes its own event (source "local",
// distinct from "remote") so this shows up on the Events tab as what it
// is: the controller releasing itself, not a backend or HA command.
void enforceHoldOpenSafetyCap() {
  if (!holdOpenActive || holdOpenDeadlineMs == 0) return;
  if ((long)(millis() - holdOpenDeadlineMs) < 0) return; // wrap-safe comparison
  Serial.println("Hold-open has been engaged past its safety cap with nothing releasing it - releasing it locally");
  setHoldOpen(false);
  queueEvent("hold-open-timeout", true);
  publishLastEvent("hold-open-timeout", true, "local");
  flushRequested = true;
}

// A read that didn't decode is queued as a denied event with the reason, so a
// reader with D0/D1 swapped shows on the Events tab instead of looking dead.
// Never grants, even though a swapped read can be decoded: fix the wiring.
// Rate-limited so a noisy line can't flood the queue: one every 2 s, at most
// 30 an hour.
#define READER_PROBLEM_MIN_GAP_MS 2000UL
#define READER_PROBLEM_MAX_PER_HOUR 30
unsigned long lastReaderProblemMs = 0;
unsigned long readerProblemWindowMs = 0;
uint8_t readerProblemsInWindow = 0;

void reportReaderProblem(const char* problem) {
  unsigned long now = millis();
  // Line noise can be constant, and would keep the LED blinking.
  if (strncmp(problem, "reader_noise", 12) != 0) readerLedDenied();
  if (lastReaderProblemMs != 0 && now - lastReaderProblemMs < READER_PROBLEM_MIN_GAP_MS) return;
  if (readerProblemWindowMs == 0 || now - readerProblemWindowMs > 3600000UL) {
    readerProblemWindowMs = now;
    readerProblemsInWindow = 0;
  }
  if (readerProblemsInWindow >= READER_PROBLEM_MAX_PER_HOUR) return;
  readerProblemsInWindow++;
  lastReaderProblemMs = now;
  String card = reader->lastProblemCard();
  if (card.length() == 0) card = "unreadable " + reader->lastReadDiagnostic();
  if (card.length() > 60) card = card.substring(0, 60);
  queueEvent(card, false, problem);
  flushRequested = true;
}

void loop() {
  feedWatchdog();
  checkBootHoldReset();
  serviceUnlockPulse();
  serviceDeniedBlink();
  enforceOtaSafetyTimeout();
  enforceHoldOpenSafetyCap();
  updateStatusLed();
  serviceRemoteRequests();
  // Checked every pass, not only on a key press: left alone for ~25 days, an
  // expired lockout would look active again when millis() wraps.
  if (pinLockedUntilMs != 0 && (long)(millis() - pinLockedUntilMs) >= 0) {
    pinLockedUntilMs = 0;
    pinFailureCount = 0;
  }

  if (reader->available()) {
    if (reader->lastDecodeOk()) {
      handleCredentialRead(reader->facilityCode(), reader->cardNumber());
    } else if (char key = reader->lastKeypadKey()) {
      unsigned long now = millis();
      if (pinLockedUntilMs != 0) {
        // Every keystroke is ignored outright while locked out - not
        // accumulated, not evaluated, no event queued (so mashing keys
        // for the full 5 minutes can't flood the event queue either).
        // Denied-blink only, for feedback that the keypad isn't just dead.
        readerLedDenied();
      } else {
        if (pinLen > 0 && now - lastPinKeyMs > PIN_ENTRY_TIMEOUT_MS) {
          pinLen = 0; // stale entry (idle too long) - start fresh
        }
        lastPinKeyMs = now;
        if (key == '*') {
          pinLen = 0; // clear, same convention as a phone keypad's "clear"
        } else if (key == '#') {
          if (pinLen > 0) {
            pinBuffer[pinLen] = 0;
            notePinResult(handleCredentialRead(PIN_FACILITY_CODE, strtoull(pinBuffer, nullptr, 10)));
          }
          pinLen = 0;
        } else if (pinLen < PIN_MAX_DIGITS) {
          pinBuffer[pinLen++] = key;
          if (pinLen == PIN_EXPECTED_DIGITS) {
            pinBuffer[pinLen] = 0;
            notePinResult(handleCredentialRead(PIN_FACILITY_CODE, strtoull(pinBuffer, nullptr, 10)));
            pinLen = 0;
          }
        }
      }
    } else {
      // Not a frame this reader type understands, or a parity error (bad
      // read / electrical noise / tampering). Never evaluated for access.
      Serial.printf("Unrecognized reader frame (%s) - not evaluated for access\n", reader->lastReadDiagnostic().c_str());
      if (const char* problem = reader->lastReadProblem()) reportReaderProblem(problem);
    }
  }

  checkDoorSensor();

  unsigned long now = millis();
  // Not while an emergency entry holds the door open: its green LED stays on.
  if (lockdownActive && !deniedBlinking && unlockPulseEndMs == 0 &&
      now - lastLockdownBlinkMs > LOCKDOWN_BLINK_INTERVAL_MS) {
    lastLockdownBlinkMs = now;
    lockdownBlinkOn = !lockdownBlinkOn;
    setReaderLed(lockdownBlinkOn, false);
  }
  delay(1);
}
