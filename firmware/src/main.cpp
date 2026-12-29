// Wren room monitor firmware.
//
// What it does, in order:
//   1. First power-up: advertises over Bluetooth as "WREN_xxxxxx". The Wren
//      iPhone app sends it your WiFi name and password (encrypted). Nothing
//      about your network is compiled into this firmware.
//   2. Joins WiFi and finds the hub by itself (mDNS service _crymonitor._tcp).
//   3. Streams 16 kHz microphone audio to the hub over UDP, with a heartbeat
//      every 5 s so the hub knows it is alive.
//   4. Checks the hub for newer firmware and updates itself over the air.
//
// To move it to a different WiFi: hold the BOOT button for 5 seconds.

#include <Preferences.h>
#include <Arduino.h>
#include <AsyncUDP.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <HTTPUpdate.h>
#include <WiFi.h>
#include <WiFiProv.h>
#include <driver/gpio.h>
#include <driver/i2s.h>
#include <esp_system.h>
#include <esp_wifi.h>
#include <wifi_provisioning/manager.h>

#ifndef FW_VERSION
#define FW_VERSION "dev"
#endif

// ---------- hardware ----------
static const int I2S_WS_PIN = 5;    // INMP441 WS
static const int I2S_SCK_PIN = 4;   // INMP441 SCK
static const int I2S_SD_PIN = 2;    // INMP441 SD
static const int BOOT_BUTTON_PIN = 0;

// ---------- audio / protocol (must match hub/crymonitor/protocol.py) ----------
static const int SAMPLE_RATE = 16000;
static const int CHUNK_MS = 30;                      // 480 samples -> 984-byte packet, one WiFi frame
static const int kSamplesPerChunk = SAMPLE_RATE * CHUNK_MS / 1000;
static const uint32_t AUDIO_MAGIC = 0x43524D32;      // "CRM2"
static const uint32_t HEARTBEAT_MAGIC = AUDIO_MAGIC ^ 0x80000000;
static const uint32_t ACK_MAGIC = AUDIO_MAGIC ^ 0x40000000;       // the hub's answer to a check-in
// A room must never go unheard without the monitor noticing. The hub answers
// every check-in; when the answers stop, reconnect and look for the hub again.
static const uint32_t ACK_LOST_MS = 20000;           // 4 missed answers
static const uint32_t ACK_FIRST_MS = 60000;          // found a hub that has never answered
static const int ACK_TRIES_BEFORE_RESTART = 3;
static const uint32_t HEARTBEAT_MS = 5000;
static const uint32_t I2S_WATCHDOG_MS = 30000;
static const uint32_t HUB_RECHECK_MS = 10UL * 60UL * 1000UL;
static const uint32_t OTA_FIRST_CHECK_MS = 45UL * 1000UL;
static const uint32_t OTA_CHECK_MS = 60UL * 60UL * 1000UL;
static const char* PROV_POP = "wren-setup";          // proof-of-possession used by the app

struct __attribute__((packed)) AudioHeader {
  uint32_t magic;
  uint32_t seq;
  uint64_t timestamp_ms;
  uint32_t samples;
  uint32_t node_hash;
};

struct __attribute__((packed)) HeartbeatPacket {
  uint32_t magic;
  uint32_t node_hash;
  char node_id[32];
  int32_t rssi;
  uint32_t uptime_s;
  char fw[16];
  uint8_t mics_ok;          // microphones delivering sound now
  uint8_t mics_fitted;      // microphones this monitor has ever heard from
  uint8_t restart_reason;   // why it last started (RestartReason)
  uint8_t spare;
};

// Must match RESTART_REASONS in hub/crymonitor/protocol.py.
enum RestartReason : uint8_t {
  WHY_UNKNOWN = 0, WHY_POWER = 1, WHY_UPDATE = 2, WHY_UNHEARD = 3, WHY_NO_WIFI = 4,
  WHY_MIC_STALLED = 5, WHY_CRASH = 6, WHY_HUNG = 7, WHY_LOW_POWER = 8, WHY_SETUP = 9
};

static char g_node_id[32];
static uint32_t g_node_hash = 0;
static AsyncUDP g_udp;
static IPAddress g_hub_ip;
static uint16_t g_hub_api_port = 8000;
static uint16_t g_hub_udp_port = 5005;
static bool g_hub_found = false;
static volatile bool g_wifi_up = false;
static uint32_t g_seq = 0;
static uint32_t g_last_read_ms = 0, g_last_heartbeat_ms = 0, g_last_hub_check_ms = 0;
static uint32_t g_last_ota_ms = 0;
static bool g_ota_checked_once = false;
static uint32_t g_button_down_ms = 0;
static volatile uint32_t g_last_ack_ms = 0;      // when the hub last answered
static volatile bool g_acked = false;            // the hub has answered since we last found it
static volatile bool g_ever_acked = false;       // ... or at any time since power-up
static volatile uint32_t g_ack_from = 0;         // address the answer came from
static uint32_t g_hub_found_ms = 0;
static int g_ack_tries = 0;
static uint32_t g_wifi_down_since = 0;
static uint32_t g_saved_hub = 0;                 // last address the hub answered from (kept across power cuts)
static int g_find_fails = 0;
// Survives a restart (not a power cut): how many times in a row this monitor
// has restarted itself because nobody answered. Stops it restarting for ever
// when the hub really is switched off.
RTC_NOINIT_ATTR static uint32_t rtc_magic;
RTC_NOINIT_ATTR static uint32_t rtc_unheard_restarts;
RTC_NOINIT_ATTR static uint32_t rtc_why;         // set just before this program restarts itself
static uint8_t g_restart_reason = WHY_UNKNOWN;

static void restart_because(RestartReason why) {
  rtc_why = why;
  delay(100);
  ESP.restart();
}

static void restart_unheard(RestartReason why) {
  rtc_unheard_restarts++;
  restart_because(why);
}

static uint8_t find_restart_reason() {
  switch (esp_reset_reason()) {
    case ESP_RST_POWERON: return WHY_POWER;
    case ESP_RST_SW: return rtc_why <= WHY_SETUP ? (uint8_t)rtc_why : (uint8_t)WHY_UNKNOWN;
    case ESP_RST_PANIC: return WHY_CRASH;
    case ESP_RST_INT_WDT:
    case ESP_RST_TASK_WDT:
    case ESP_RST_WDT: return WHY_HUNG;
    case ESP_RST_BROWNOUT: return WHY_LOW_POWER;
    default: return WHY_UNKNOWN;
  }
}

static uint32_t fnv1a(const char* s) {
  uint32_t h = 0x811c9dc5;
  while (*s) { h ^= (uint8_t)(*s++); h *= 0x01000193; }
  return h;
}

// ---------- microphones ----------
//
// One or two INMP441s share the same three wires. Each talks in its own half
// of every frame, chosen by its L/R pad (GND or 3V3), and leaves the wire alone
// in the other half. Both halves are always read, so the same program serves
// monitors with one microphone and with two:
//   - a half with no live microphone reads as (nearly) nothing and is ignored;
//   - with two live microphones their average is sent;
//   - if one of two stops, the other carries on alone and the hub is told.

struct Mic {
  bool ok = false;           // delivering sound now
  bool fitted = false;       // has delivered sound steadily at some time (remembered)
  uint32_t ok_blocks = 0, bad_blocks = 0;
  int64_t sum = 0, sum_sq = 0;
};
static Mic g_mic[2];
static uint32_t g_mic_n = 0;                             // samples in the block being judged
static const uint32_t MIC_BLOCK = SAMPLE_RATE / 2;       // judge each half second
static const uint32_t MIC_FITTED_BLOCKS = 20;            // 10 s of steady sound = really fitted
static const uint32_t MIC_BAD_BLOCKS = 4;                // 2 s of nothing = stopped

// A live INMP441 always hisses, even in silence, by some hundreds of its
// smallest steps. An empty half reads a constant.
static const double MIC_LIVE_RMS = 40.0;                 // in 24-bit steps

static void remember_fitted_mics() {
  Preferences prefs;
  if (prefs.begin("wren", false)) {
    prefs.putUChar("mics", (g_mic[0].fitted ? 1 : 0) | (g_mic[1].fitted ? 2 : 0));
    prefs.end();
  }
}

static void judge_mics() {
  double var[2];
  for (int i = 0; i < 2; ++i) {
    double mean = (double)g_mic[i].sum / g_mic_n;
    var[i] = (double)g_mic[i].sum_sq / g_mic_n - mean * mean;
  }
  for (int i = 0; i < 2; ++i) {
    Mic& m = g_mic[i];
    // Over 30 dB fainter than the other half is a ghost of it, not a microphone.
    bool live = var[i] > MIC_LIVE_RMS * MIC_LIVE_RMS && var[i] > var[1 - i] * 0.001;
    if (live) {
      m.bad_blocks = 0;
      m.ok = true;
      if (++m.ok_blocks == MIC_FITTED_BLOCKS && !m.fitted) {
        m.fitted = true;
        remember_fitted_mics();
        Serial.println("Microphone found.");
      }
    } else {
      m.ok_blocks = 0;
      if (++m.bad_blocks >= MIC_BAD_BLOCKS) m.ok = false;
    }
    m.sum = m.sum_sq = 0;
  }
  g_mic_n = 0;
}

static uint8_t mics_ok() { return (g_mic[0].ok ? 1 : 0) + (g_mic[1].ok ? 1 : 0); }
static uint8_t mics_fitted() {
  // Never report fewer fitted than are working.
  uint8_t n = (g_mic[0].fitted ? 1 : 0) + (g_mic[1].fitted ? 1 : 0);
  return n > mics_ok() ? n : mics_ok();
}

static void i2s_init() {
  i2s_config_t cfg = {};
  cfg.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX);
  cfg.sample_rate = SAMPLE_RATE;
  cfg.bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT;
  cfg.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;       // both halves of every frame
  cfg.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  cfg.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  cfg.dma_buf_count = 8;
  cfg.dma_buf_len = 256;
  i2s_pin_config_t pins = {};
  pins.mck_io_num = I2S_PIN_NO_CHANGE;
  pins.bck_io_num = I2S_SCK_PIN;
  pins.ws_io_num = I2S_WS_PIN;
  pins.data_out_num = I2S_PIN_NO_CHANGE;
  pins.data_in_num = I2S_SD_PIN;
  i2s_driver_install(I2S_NUM_0, &cfg, 0, nullptr);
  i2s_set_pin(I2S_NUM_0, &pins);
  // With nobody talking the wire would float and could pick up a ghost of the
  // other microphone. Hold it gently at zero.
  gpio_pulldown_en((gpio_num_t)I2S_SD_PIN);
  i2s_zero_dma_buffer(I2S_NUM_0);
}

// Reads `want` samples as int16. The INMP441 gives 24 bits in a 32-bit word;
// shifting right by 14 lands normal room levels in int16 without clipping.
static size_t i2s_read_int16(int16_t* out, size_t want) {
  static int32_t scratch[512];                 // pairs: one half of the frame, then the other
  size_t got = 0;
  while (got < want) {
    size_t bytes = 0;
    size_t n = min((size_t)256, want - got);
    if (i2s_read(I2S_NUM_0, scratch, n * 2 * sizeof(int32_t), &bytes, pdMS_TO_TICKS(200)) != ESP_OK) return got;
    size_t read = bytes / (2 * sizeof(int32_t));
    if (read == 0) return got;
    bool a = g_mic[0].ok, b = g_mic[1].ok;
    if (!a && !b) a = b = true;                // not judged yet, or both silent: pass on whatever there is
    for (size_t i = 0; i < read; ++i) {
      int32_t s0 = scratch[2 * i], s1 = scratch[2 * i + 1];
      int32_t v0 = s0 >> 8, v1 = s1 >> 8;
      g_mic[0].sum += v0; g_mic[0].sum_sq += (int64_t)v0 * v0;
      g_mic[1].sum += v1; g_mic[1].sum_sq += (int64_t)v1 * v1;
      int32_t s = a && b ? (s0 >> 15) + (s1 >> 15) : (a ? s0 : s1) >> 14;
      out[got + i] = (int16_t)constrain(s, -32768, 32767);
    }
    g_mic_n += read;
    if (g_mic_n >= MIC_BLOCK) judge_mics();
    got += read;
  }
  return got;
}

// ---------- WiFi setup over Bluetooth ----------

// WiFi and Bluetooth share one radio. While Bluetooth setup is running, WiFi
// must keep its power-save mode on or it cannot scan for networks (the app's
// network list came back empty). Power save is turned off only once setup has
// ended and Bluetooth is released.
static volatile bool g_prov_active = false;
static volatile bool g_want_radio_awake = false;

static void on_wifi_event(arduino_event_t* e) {
  switch (e->event_id) {
    case ARDUINO_EVENT_WIFI_STA_GOT_IP:
      g_wifi_up = true;
      if (!g_prov_active) g_want_radio_awake = true;
      Serial.printf("WiFi up: %s\n", WiFi.localIP().toString().c_str());
      break;
    case ARDUINO_EVENT_WIFI_STA_DISCONNECTED:
      g_wifi_up = false;
      break;
    case ARDUINO_EVENT_PROV_START:
      g_prov_active = true;
      Serial.println("Waiting for the Wren app to send WiFi details over Bluetooth...");
      break;
    case ARDUINO_EVENT_PROV_END:
      // Bluetooth is released now, so WiFi can have the radio to itself.
      g_prov_active = false;
      g_want_radio_awake = true;
      break;
    case ARDUINO_EVENT_PROV_CRED_FAIL:
      Serial.println("WiFi details were wrong; waiting for another try.");
      wifi_prov_mgr_reset_sm_state_on_failure();
      break;
    case ARDUINO_EVENT_PROV_CRED_SUCCESS:
      Serial.println("WiFi details accepted.");
      break;
    default:
      break;
  }
}

static void forget_wifi_and_restart() {
  Serial.println("Forgetting WiFi; restarting into setup mode.");
  wifi_prov_mgr_reset_provisioning();
  {
    Preferences prefs;                 // a new home means a new hub
    if (prefs.begin("wren", false)) { prefs.remove("hub"); prefs.remove("mics"); prefs.end(); }
  }
  delay(300);
  restart_because(WHY_SETUP);
}

// ---------- finding the hub ----------

static bool find_hub() {
  int n = MDNS.queryService("crymonitor", "tcp");
  if (n <= 0) return false;
  g_hub_ip = MDNS.IP(0);
  g_hub_api_port = MDNS.port(0);
  String udp = MDNS.txt(0, "udp");
  g_hub_udp_port = udp.length() ? (uint16_t)udp.toInt() : 5005;
  g_hub_found = true;
  g_hub_found_ms = millis();
  g_last_ack_ms = g_hub_found_ms;
  g_acked = false;
  Serial.printf("Hub at %s (api %u, audio %u)\n", g_hub_ip.toString().c_str(), g_hub_api_port, g_hub_udp_port);
  return true;
}

// ---------- over-the-air update ----------

// "2.0.13" is newer than "2.0.9". Only ever go forward: a monitor set up from
// the installer page can be newer than the copy the hub is holding, and must
// not be taken back to the older one.
static bool is_newer(const char* offered, const char* mine) {
  int a[3] = {0, 0, 0}, b[3] = {0, 0, 0};
  if (sscanf(offered, "%d.%d.%d", &a[0], &a[1], &a[2]) != 3) return false;
  if (sscanf(mine, "%d.%d.%d", &b[0], &b[1], &b[2]) != 3) return true;      // a development build
  for (int i = 0; i < 3; ++i) if (a[i] != b[i]) return a[i] > b[i];
  return false;
}

static void check_for_update() {
  if (!g_hub_found) return;
  String base = String("http://") + g_hub_ip.toString() + ":" + String(g_hub_api_port);
  WiFiClient client;
  HTTPClient http;
  http.setTimeout(4000);
  if (!http.begin(client, base + "/firmware/manifest")) return;
  if (http.GET() != 200) { http.end(); return; }
  String body = http.getString();
  http.end();
  // Body looks like {"version":"2.0.3","path":"/firmware/node.bin"} (version may be null).
  int k = body.indexOf("\"version\"");
  if (k < 0) return;
  int q1 = body.indexOf('"', body.indexOf(':', k));
  if (q1 < 0 || body.substring(body.indexOf(':', k) + 1, q1).indexOf("null") >= 0) return;
  int q2 = body.indexOf('"', q1 + 1);
  String latest = body.substring(q1 + 1, q2);
  if (!is_newer(latest.c_str(), FW_VERSION)) return;
  Serial.printf("Updating firmware %s -> %s\n", FW_VERSION, latest.c_str());
  i2s_driver_uninstall(I2S_NUM_0);
  httpUpdate.rebootOnUpdate(true);
  rtc_why = WHY_UPDATE;
  t_httpUpdate_return r = httpUpdate.update(client, base + "/firmware/node.bin");
  if (r != HTTP_UPDATE_OK) {
    Serial.printf("Update failed: %s\n", httpUpdate.getLastErrorString().c_str());
    rtc_why = WHY_UNKNOWN;
    i2s_init();
  }
  g_last_ack_ms = millis();
  g_last_read_ms = millis();
}

// ---------- packets ----------

static void send_heartbeat() {
  HeartbeatPacket hb = {};
  hb.magic = HEARTBEAT_MAGIC;
  hb.node_hash = g_node_hash;
  strncpy(hb.node_id, g_node_id, sizeof(hb.node_id) - 1);
  hb.rssi = WiFi.RSSI();
  hb.uptime_s = millis() / 1000;
  strncpy(hb.fw, FW_VERSION, sizeof(hb.fw) - 1);
  hb.mics_ok = mics_ok();
  hb.mics_fitted = mics_fitted();
  hb.restart_reason = g_restart_reason;
  g_udp.writeTo((uint8_t*)&hb, sizeof(hb), g_hub_ip, g_hub_udp_port);
}

static void send_audio(const int16_t* samples, size_t n) {
  static uint8_t packet[sizeof(AudioHeader) + 2 * kSamplesPerChunk];
  AudioHeader* h = (AudioHeader*)packet;
  h->magic = AUDIO_MAGIC;
  h->seq = g_seq++;
  h->timestamp_ms = (uint64_t)millis();
  h->samples = (uint32_t)n;
  h->node_hash = g_node_hash;
  memcpy(packet + sizeof(AudioHeader), samples, n * sizeof(int16_t));
  g_udp.writeTo(packet, sizeof(AudioHeader) + n * sizeof(int16_t), g_hub_ip, g_hub_udp_port);
}

// ---------- is the hub hearing us? ----------

static void on_hub_packet(AsyncUDPPacket& p) {
  uint32_t magic = 0;
  if (p.length() < sizeof(magic)) return;
  memcpy(&magic, p.data(), sizeof(magic));
  if (magic != ACK_MAGIC) return;
  g_ack_from = (uint32_t)p.remoteIP();
  g_last_ack_ms = millis();
  g_acked = true;
  g_ever_acked = true;
}

// Called from loop(). Returns true when it has just started a reconnect.
static bool check_hub_is_hearing(uint32_t now) {
  if (g_acked) {
    g_ack_tries = 0;
    rtc_unheard_restarts = 0;
    // The hub answers from the address it prefers (its cable). Use that one.
    uint32_t from = g_ack_from;
    if (from != 0 && from != (uint32_t)g_hub_ip) {
      g_hub_ip = IPAddress(from);
      Serial.printf("Hub answers from %s; using that address\n", g_hub_ip.toString().c_str());
    }
    if ((uint32_t)g_hub_ip != g_saved_hub) {       // remember it for when looking the hub up fails
      g_saved_hub = (uint32_t)g_hub_ip;
      Preferences prefs;
      if (prefs.begin("wren", false)) { prefs.putUInt("hub", g_saved_hub); prefs.end(); }
    }
    // Signed difference: an answer can land on another task after "now" was read.
    if ((int32_t)(now - g_last_ack_ms) < (int32_t)ACK_LOST_MS) return false;
  } else {
    // Never answered since we found it. Only act if this hub is known to
    // answer (it has before); an older hub that never answers is left alone.
    if (!g_ever_acked || (int32_t)(now - g_hub_found_ms) < (int32_t)ACK_FIRST_MS) return false;
  }
  g_ack_tries++;
  Serial.printf("The hub has stopped answering (try %d)\n", g_ack_tries);
  if (g_ack_tries > ACK_TRIES_BEFORE_RESTART) {
    Serial.println("Still unheard; restarting.");
    restart_unheard(WHY_UNHEARD);
  }
  // A WiFi link can go stale while still looking connected. Drop it and join
  // again, then look the hub up afresh.
  g_hub_found = false;
  g_acked = false;
  WiFi.reconnect();
  return true;
}

// ---------- main ----------

void setup() {
  Serial.begin(115200);
  delay(300);
  pinMode(BOOT_BUTTON_PIN, INPUT_PULLUP);

  // This runs in a bedroom at night. The board's multicolour light is on pin
  // 48 or 38 depending on the board revision and can power up showing a stray
  // colour; switch it off on both. (The small power light is wired straight to
  // the supply and cannot be switched from here.)
  neopixelWrite(48, 0, 0, 0);
  neopixelWrite(38, 0, 0, 0);

  uint8_t mac[6];
  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  snprintf(g_node_id, sizeof(g_node_id), "wren-%02x%02x%02x", mac[3], mac[4], mac[5]);
  g_node_hash = fnv1a(g_node_id);
  char ble_name[24];
  snprintf(ble_name, sizeof(ble_name), "WREN_%02X%02X%02X", mac[3], mac[4], mac[5]);
  Serial.printf("\nWren monitor %s, firmware %s\n", g_node_id, FW_VERSION);

  if (rtc_magic != 0x57524E31) rtc_why = WHY_UNKNOWN;
  g_restart_reason = find_restart_reason();
  rtc_why = WHY_UNKNOWN;
  if (rtc_magic != 0x57524E31) { rtc_magic = 0x57524E31; rtc_unheard_restarts = 0; }
  {
    Preferences prefs;
    if (prefs.begin("wren", true)) { g_saved_hub = prefs.getUInt("hub", 0);
      uint8_t mics = prefs.getUChar("mics", 0);
      g_mic[0].fitted = mics & 1;
      g_mic[1].fitted = mics & 2;
      prefs.end();
    }
  }
  // A hub that has answered before is expected to answer again, unless this
  // monitor has already restarted twice running without hearing from it.
  g_ever_acked = g_saved_hub != 0 && rtc_unheard_restarts < 2;
  g_udp.onPacket(on_hub_packet);
  WiFi.onEvent(on_wifi_event);
  // If WiFi details are already stored this simply connects; otherwise it
  // opens Bluetooth setup and waits for the app.
  WiFiProv.beginProvision(WIFI_PROV_SCHEME_BLE, WIFI_PROV_SCHEME_HANDLER_FREE_BTDM,
                          WIFI_PROV_SECURITY_1, PROV_POP, ble_name);
  i2s_init();
  g_last_read_ms = millis();
}

void loop() {
  uint32_t now = millis();

  // Hold BOOT for 5 s to forget WiFi.
  if (digitalRead(BOOT_BUTTON_PIN) == LOW) {
    if (g_button_down_ms == 0) g_button_down_ms = now;
    else if (now - g_button_down_ms > 5000) forget_wifi_and_restart();
  } else {
    g_button_down_ms = 0;
  }

  if (g_want_radio_awake && !g_prov_active) {
    g_want_radio_awake = false;
    WiFi.setSleep(false);      // always-on device; keep the radio awake for steady audio
  }

  if (!g_wifi_up) {            // not set up yet, or router is down: wait quietly
    // ...but a monitor that was working and has now been off WiFi for three
    // minutes starts afresh once, in case its radio is stuck.
    if (g_wifi_down_since == 0) g_wifi_down_since = now ? now : 1;
    if (g_ever_acked && !g_prov_active && now - g_wifi_down_since > 180000UL) restart_unheard(WHY_NO_WIFI);
    g_hub_found = false;
    delay(200);
    g_last_read_ms = millis();
    return;
  }

  g_wifi_down_since = 0;

  if (!g_hub_found) {
    static bool mdns_started = false;
    if (!mdns_started) mdns_started = MDNS.begin(g_node_id);
    if (find_hub()) {
      g_find_fails = 0;
    } else if (++g_find_fails >= 3 && g_saved_hub != 0) {
      // Looking the hub up is failing, but we know where it last answered from.
      g_find_fails = 0;
      g_hub_ip = IPAddress(g_saved_hub);
      g_hub_found = true;
      g_hub_found_ms = millis();
      g_last_ack_ms = g_hub_found_ms;
      g_acked = false;
      Serial.printf("Could not look the hub up; trying its last address %s\n", g_hub_ip.toString().c_str());
    } else {
      delay(2000); g_last_read_ms = millis(); return;
    }
    g_last_hub_check_ms = now;
    i2s_zero_dma_buffer(I2S_NUM_0);
  }

  static int16_t buf[kSamplesPerChunk];
  size_t got = i2s_read_int16(buf, kSamplesPerChunk);
  if (got > 0) {
    send_audio(buf, got);
    g_last_read_ms = now;
  }

  if (now - g_last_heartbeat_ms > HEARTBEAT_MS) {
    send_heartbeat();
    g_last_heartbeat_ms = now;
  }
  if (check_hub_is_hearing(millis())) { g_last_read_ms = millis(); return; }
  // Look the hub up again from time to time only while it has never answered
  // (an older hub). Once it answers, the answers themselves say where it is,
  // and swapping a working address for a looked-up one has cost rooms hours.
  if (!g_acked && now - g_last_hub_check_ms > HUB_RECHECK_MS) {
    find_hub();
    g_last_hub_check_ms = now;
  }
  if (now - g_last_ota_ms > (g_ota_checked_once ? OTA_CHECK_MS : OTA_FIRST_CHECK_MS)) {
    g_last_ota_ms = now;
    g_ota_checked_once = true;
    check_for_update();
  }
  if (now - g_last_read_ms > I2S_WATCHDOG_MS) {
    Serial.println("Microphone stalled for 30 s; restarting.");
    restart_because(WHY_MIC_STALLED);
  }
}
