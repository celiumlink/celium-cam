// Transport strategies of the celium cam node. main.cpp talks only to the Transport interface.
//
// USB: packets on the USB serial (CDC) line. Packet = "CEL1" | type (1 byte) | length (u32 LE) | CRC-32 (u32 LE) | payload.
//      type 'J' = one JSON object (hello, state, ack). type 'F' = frame: seq u32, ms u32, width u16, height u16, then JPEG.
//      The PC sends one JSON command per line.
// Wi-Fi: an HTTP server on port 80. GET /hello, GET /state (JSON), GET /frame (latest JPEG; headers X-Seq, X-Ms),
//      GET /cmd?c=<JSON command>. The PC pulls; the node never opens a connection to anything.
#pragma once
#include <Arduino.h>
#include "esp_rom_crc.h"

struct Transport {
  virtual const char *name() = 0;
  virtual bool begin() = 0;
  virtual void loop() {}
  virtual void sendJson(const String &json) = 0;
  virtual void sendFrame(const uint8_t *jpg, size_t len, uint32_t seq, uint32_t ms, uint16_t w, uint16_t h) = 0;
  virtual bool readCommand(String &out) = 0;  // one JSON command, or false
  virtual bool ready() = 0;                   // a host can take data now
  virtual String extra() { return ""; }       // transport fields for the state JSON, starting with ','
  virtual ~Transport() {}
};

#ifdef CELIUM_TRANSPORT_USB
struct UsbTransport : Transport {
  String line;
  const char *name() override { return "usb"; }
  bool begin() override {
    Serial.setRxBufferSize(1024);
    Serial.setTxBufferSize(16384);
    Serial.begin(115200);       // native USB: the baud rate does not matter
    Serial.setTxTimeoutMs(200); // a host that stops reading does not block the node for long
    return true;
  }
  void packet(char type, const uint8_t *head, size_t hlen, const uint8_t *body, size_t blen) {
    uint32_t len = hlen + blen;
    uint32_t crc = esp_rom_crc32_le(0, head, hlen);
    crc = esp_rom_crc32_le(crc, body, blen);
    uint8_t h[13] = {'C', 'E', 'L', '1', (uint8_t)type};
    memcpy(h + 5, &len, 4);
    memcpy(h + 9, &crc, 4);
    Serial.write(h, 13);
    if (hlen) Serial.write(head, hlen);
    if (blen) Serial.write(body, blen);
  }
  void sendJson(const String &json) override {
    packet('J', nullptr, 0, (const uint8_t *)json.c_str(), json.length());
  }
  void sendFrame(const uint8_t *jpg, size_t len, uint32_t seq, uint32_t ms, uint16_t w, uint16_t h) override {
    uint8_t m[12];
    memcpy(m, &seq, 4);
    memcpy(m + 4, &ms, 4);
    memcpy(m + 8, &w, 2);
    memcpy(m + 10, &h, 2);
    packet('F', m, 12, jpg, len);
  }
  bool readCommand(String &out) override {
    while (Serial.available()) {
      char c = Serial.read();
      if (c == '\n') {
        out = line;
        line = "";
        if (out.length()) return true;
      } else if (c != '\r' && line.length() < 512) {
        line += c;
      }
    }
    return false;
  }
  bool ready() override { return (bool)Serial; }
};
#endif

#ifdef CELIUM_TRANSPORT_WIFI
#include <WiFi.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#if __has_include("wifi_config.h")
#include "wifi_config.h"
#else
#error "Copy include/wifi_config.example.h to include/wifi_config.h and fill it in"
#endif

struct WifiTransport : Transport {
  WebServer web{80};
  String hello = "{}", state = "{}", queued;
  uint8_t *frame = nullptr;
  size_t frameLen = 0, frameCap = 0;
  uint32_t frameSeq = 0, frameMs = 0;
  const char *name() override { return "wifi"; }
  bool begin() override {
    Serial.begin(115200);  // log only
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    WiFi.begin(CELIUM_WIFI_SSID, CELIUM_WIFI_PASS);
    for (int i = 0; i < 60 && WiFi.status() != WL_CONNECTED; i++) delay(250);
    String host = "celium-cam-" + WiFi.macAddress().substring(12);
    host.replace(":", "");
    host.toLowerCase();
    MDNS.begin(host.c_str());
    web.on("/hello", [this] { web.send(200, "application/json", hello); });
    web.on("/state", [this] { web.send(200, "application/json", state); });
    web.on("/cmd", [this] {
      queued = web.arg("c");
      web.send(200, "application/json", "{\"ok\":1}");
    });
    web.on("/frame", [this] {
      if (!frameLen) return web.send(503, "text/plain", "no frame");
      web.sendHeader("X-Seq", String(frameSeq));
      web.sendHeader("X-Ms", String(frameMs));
      web.sendHeader("Cache-Control", "no-store");
      web.setContentLength(frameLen);
      web.send(200, "image/jpeg", "");
      web.client().write(frame, frameLen);
    });
    web.begin();
    Serial.printf("celium cam: http://%s/ (%s.local)\n", WiFi.localIP().toString().c_str(), host.c_str());
    return WiFi.status() == WL_CONNECTED;
  }
  void loop() override {
    if (WiFi.status() != WL_CONNECTED) WiFi.reconnect();
    web.handleClient();
  }
  void sendJson(const String &json) override {
    if (json.indexOf("\"type\":\"hello\"") >= 0) hello = json;
    else state = json;
  }
  void sendFrame(const uint8_t *jpg, size_t len, uint32_t seq, uint32_t ms, uint16_t, uint16_t) override {
    if (len > frameCap) {
      free(frame);
      frameCap = len + 16384;
      frame = (uint8_t *)ps_malloc(frameCap);
      if (!frame) { frameCap = frameLen = 0; return; }
    }
    memcpy(frame, jpg, len);
    frameLen = len;
    frameSeq = seq;
    frameMs = ms;
  }
  bool readCommand(String &out) override {
    if (!queued.length()) return false;
    out = queued;
    queued = "";
    return true;
  }
  bool ready() override { return WiFi.status() == WL_CONNECTED; }
  String extra() override {
    return ",\"ip\":\"" + WiFi.localIP().toString() + "\",\"rssi\":" + String(WiFi.RSSI());
  }
};
#endif
