// celium cam node: Seeed Studio XIAO ESP32S3 Sense (OV2640 / OV3660).
// It takes JPEG pictures and sends them to celium (the PC) over one transport strategy (transport.h).
// It runs no model and calls nothing: celium analyses the pictures.
//
// Commands (one JSON object): {"cmd":"hello"} {"cmd":"start"} {"cmd":"stop"} {"cmd":"ping"}
//   {"cmd":"set","res":"VGA","q":12,"fps":5}     res: QQVGA QVGA CIF VGA SVGA XGA HD SXGA UXGA; q: 4..63 (lower = better)
// Heartbeat: with no command for 10 s the node stops sending pictures (the host is gone).
#include <Arduino.h>
#include "esp_camera.h"
#include "transport.h"

#define FW "celium-cam 0.1"
#define HOST_TIMEOUT_MS 10000

#ifdef CELIUM_TRANSPORT_USB
static UsbTransport strategy;
#else
static WifiTransport strategy;
#endif
static Transport &net = strategy;

static const char *RES_NAMES[] = {"QQVGA", "QVGA", "CIF", "VGA", "SVGA", "XGA", "HD", "SXGA", "UXGA"};
static const framesize_t RES_SIZES[] = {FRAMESIZE_QQVGA, FRAMESIZE_QVGA, FRAMESIZE_CIF, FRAMESIZE_VGA, FRAMESIZE_SVGA,
                                        FRAMESIZE_XGA, FRAMESIZE_HD, FRAMESIZE_SXGA, FRAMESIZE_UXGA};
static int res = 3, quality = 12;
static float fps = 5;
static bool running = false, camOk = false;
static uint32_t seq = 0, sent = 0, failed = 0, lastCmd = 0, lastShot = 0, lastState = 0, rateCount = 0, rateT = 0;
static float rate = 0;
static String nodeId, sensor = "none";

static bool initCamera() {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = 15; c.pin_d1 = 17; c.pin_d2 = 18; c.pin_d3 = 16;
  c.pin_d4 = 14; c.pin_d5 = 12; c.pin_d6 = 11; c.pin_d7 = 48;
  c.pin_xclk = 10; c.pin_pclk = 13; c.pin_vsync = 38; c.pin_href = 47;
  c.pin_sccb_sda = 40; c.pin_sccb_scl = 39; c.pin_pwdn = -1; c.pin_reset = -1;
  c.xclk_freq_hz = 20000000;
  c.pixel_format = PIXFORMAT_JPEG;
  c.frame_size = FRAMESIZE_UXGA;  // the buffers fit the largest size; the real size is set below
  c.jpeg_quality = quality;
  c.fb_count = 2;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.grab_mode = CAMERA_GRAB_LATEST;
  if (!psramFound()) {
    c.frame_size = FRAMESIZE_SVGA;
    c.fb_count = 1;
    c.fb_location = CAMERA_FB_IN_DRAM;
  }
  if (esp_camera_init(&c) != ESP_OK) return false;
  sensor_t *s = esp_camera_sensor_get();
  if (s->id.PID == OV2640_PID) sensor = "OV2640";
  else if (s->id.PID == OV3660_PID) { sensor = "OV3660"; s->set_vflip(s, 1); s->set_brightness(s, 1); s->set_saturation(s, -2); }
  else if (s->id.PID == OV5640_PID) sensor = "OV5640";
  else sensor = "PID 0x" + String(s->id.PID, HEX);
  s->set_framesize(s, RES_SIZES[res]);
  return true;
}

static String hello() {
  char mac[18];
  uint64_t m = ESP.getEfuseMac();
  snprintf(mac, sizeof mac, "%02x:%02x:%02x:%02x:%02x:%02x", (uint8_t)m, (uint8_t)(m >> 8), (uint8_t)(m >> 16),
           (uint8_t)(m >> 24), (uint8_t)(m >> 32), (uint8_t)(m >> 40));
  return String("{\"type\":\"hello\",\"node\":\"") + nodeId + "\",\"mac\":\"" + mac + "\",\"chip\":\"" + ESP.getChipModel() +
         "\",\"rev\":" + ESP.getChipRevision() + ",\"flash\":" + ESP.getFlashChipSize() + ",\"psram\":" + ESP.getPsramSize() +
         ",\"sensor\":\"" + sensor + "\",\"camera\":" + (camOk ? 1 : 0) + ",\"fw\":\"" FW "\",\"transport\":\"" + net.name() +
         "\",\"sdk\":\"" + ESP.getSdkVersion() + "\"}";
}

static String state() {
  return String("{\"type\":\"state\",\"node\":\"") + nodeId + "\",\"run\":" + (running ? 1 : 0) + ",\"res\":\"" + RES_NAMES[res] +
         "\",\"q\":" + quality + ",\"fps\":" + String(fps, 1) + ",\"rate\":" + String(rate, 1) + ",\"seq\":" + seq +
         ",\"sent\":" + sent + ",\"failed\":" + failed + ",\"heap\":" + ESP.getFreeHeap() + ",\"psram_free\":" +
         ESP.getFreePsram() + ",\"up_ms\":" + millis() + net.extra() + "}";
}

// Value of "key" in a flat JSON object, as text without quotes ("" when missing).
static String field(const String &js, const char *key) {
  int i = js.indexOf(String("\"") + key + "\"");
  if (i < 0) return "";
  i = js.indexOf(':', i);
  if (i < 0) return "";
  i++;
  while (i < (int)js.length() && js[i] == ' ') i++;
  bool quoted = js[i] == '"';
  if (quoted) i++;
  int e = i;
  while (e < (int)js.length() && (quoted ? js[e] != '"' : (js[e] != ',' && js[e] != '}'))) e++;
  return js.substring(i, e);
}

static void command(const String &js) {
  lastCmd = millis();
  String cmd = field(js, "cmd"), err = "";
  if (cmd == "hello") net.sendJson(hello());
  else if (cmd == "start") running = camOk;
  else if (cmd == "stop") running = false;
  else if (cmd == "set") {
    sensor_t *s = camOk ? esp_camera_sensor_get() : nullptr;
    String r = field(js, "res"), q = field(js, "q"), f = field(js, "fps");
    if (r.length()) {
      int k = -1;
      for (int i = 0; i < 9; i++) if (r.equalsIgnoreCase(RES_NAMES[i])) k = i;
      if (k < 0 || (!psramFound() && k > 4)) err = "res";
      else { res = k; if (s) s->set_framesize(s, RES_SIZES[res]); }
    }
    if (q.length()) {
      int v = q.toInt();
      if (v < 4 || v > 63) err = "q";
      else { quality = v; if (s) s->set_quality(s, quality); }
    }
    if (f.length()) {
      float v = f.toFloat();
      if (v < 0.1 || v > 30) err = "fps";
      else fps = v;
    }
  } else if (cmd != "ping") err = "cmd";
  if (cmd != "ping") net.sendJson(String("{\"type\":\"ack\",\"cmd\":\"") + cmd + "\",\"ok\":" + (err.length() ? "0,\"error\":\"" + err + "\"" : "1") + "}");
  if (cmd == "set" || cmd == "start" || cmd == "stop") net.sendJson(state());
}

void setup() {
  uint64_t m = ESP.getEfuseMac();
  char id[24];
  snprintf(id, sizeof id, "cam-%02x%02x%02x", (uint8_t)(m >> 24), (uint8_t)(m >> 32), (uint8_t)(m >> 40));
  nodeId = id;
  net.begin();
  camOk = initCamera();
  net.sendJson(hello());
}

void loop() {
  net.loop();
  String js;
  while (net.readCommand(js)) command(js);
  uint32_t now = millis();
  if (running && now - lastCmd > HOST_TIMEOUT_MS) running = false;  // the host is gone: stop
  if (running && net.ready() && now - lastShot >= 1000.0 / fps) {
    lastShot = now;
    camera_fb_t *fb = esp_camera_fb_get();
    if (fb) {
      seq++;
      net.sendFrame(fb->buf, fb->len, seq, now, fb->width, fb->height);
      esp_camera_fb_return(fb);
      sent++;
      rateCount++;
    } else {
      failed++;
    }
  }
  if (now - rateT >= 2000) {
    rate = rateCount * 1000.0 / (now - rateT);
    rateCount = 0;
    rateT = now;
  }
  if (now - lastState >= 1000) {
    lastState = now;
    net.sendJson(state());
  }
  delay(1);
}
