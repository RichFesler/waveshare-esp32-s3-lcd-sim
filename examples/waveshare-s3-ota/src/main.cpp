// SPDX-License-Identifier: MIT
// M6.1 OTA update and rollback diagnostic for Waveshare ESP32-S3-LCD-1.47 (SKU 28317).
//
// Adapted from the LilyGO T-Dongle-S3 M6.2 methodology (`examples/dongle-ota`).
// verify.py builds all five revisions inside a temporary directory with an ephemeral CA
// and endpoint written to src/fixture.h so no keys, certs, or binaries touch Git.
//
// Revisions:
//   REV 1 (source)      : Firmware A on app0; pulls REV 2 over HTTP (HTTPClient + Update).
//   REV 2 (bridge)      : Firmware B on app1; pulls REV 3/4/5 over HTTPS (esp_https_ota).
//   REV 3 (good)        : Confirms pending trial image via esp_ota_mark_app_valid_cancel_rollback().
//   REV 4 (reject)      : Fails self-test and calls esp_ota_mark_app_invalid_rollback_and_reboot().
//   REV 5 (unconfirmed) : Reboots without confirming so the bootloader rolls back to app1.
//
// Never deploy REV 1 to hardware: it intentionally accepts plain HTTP on an isolated test AP.

#include <Arduino.h>
#include <Preferences.h>
#include <esp_ota_ops.h>
#include <sys/time.h>
#include "fixture.h"

#if REV <= 2
#include <WiFi.h>
#if REV == 1
#include <HTTPClient.h>
#include <Update.h>
#else
#include <esp_https_ota.h>
#endif
#endif

#ifndef CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE
#error This diagnostic requires CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE in bootloader and app.
#endif

// Defer Arduino-ESP32's automatic post-boot confirmation so setup() can verify NVS
// and either confirm, explicitly reject, or reboot unconfirmed to exercise rollback.
extern "C" bool verifyRollbackLater() { return true; }

// Seed the NVS sentinel only in REV 1; every later revision and rollback must read it back intact.
static bool checkNvsConfig() {
  Preferences prefs;
  if (!prefs.begin("ota-m61", REV != 1)) return false;
  constexpr uint32_t MARKER = 0x57533631u; // "WS61"
  if (REV == 1 && !prefs.isKey("config")) {
    prefs.putUInt("config", MARKER);
  }
  return prefs.getUInt("config", 0) == MARKER;
}

#if REV <= 2
static bool downloadOta() {
  WiFi.persistent(false);
  WiFi.begin("OtaLab", "otalab-pass");
  uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED) {
    if (millis() - start > 12000) return false;
    delay(50);
  }

#if REV == 1
  WiFiClient client;
  HTTPClient http;
  if (!http.begin(client, "http://" ENDPOINT "/update.bin") ||
      http.GET() != 200 || http.getSize() <= 0) {
    return false;
  }
  size_t size = (size_t)http.getSize();
  if (!Update.begin(size)) return false;
  if (Update.writeStream(http.getStream()) != size) {
    Update.abort();
    return false;
  }
  return Update.end();
#else
  // Seed guest wall clock from fixture.h so mbedTLS 2.28 checks X.509 validity windows
  // without relying on external NTP during deterministic local HTTPS tests.
  struct timeval tv = { .tv_sec = (time_t)FIXTURE_EPOCH, .tv_usec = 0 };
  settimeofday(&tv, nullptr);

  esp_http_client_config_t cfg = {};
  cfg.url = "https://" ENDPOINT "/update.bin";
  cfg.cert_pem = ROOT_CA;
  cfg.timeout_ms = 15000;
  esp_err_t res = esp_https_ota(&cfg);
  Serial.printf("HTTPS result=%s\n", esp_err_to_name(res));
  return res == ESP_OK;
#endif
}
#endif

void setup() {
  Serial.begin(115200);
  const esp_partition_t *running = esp_ota_get_running_partition();
  esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
  esp_ota_get_state_partition(running, &state);
  Serial.printf("BOOT rev=%d slot=%s state=%d\n", REV, running->label, (int)state);

  if (!checkNvsConfig()) {
    Serial.println("CONFIG FAILED");
    return;
  }

  if (state == ESP_OTA_IMG_PENDING_VERIFY) {
#if REV == 4
    Serial.println("SELFTEST FAILED");
    Serial.flush();
    esp_ota_mark_app_invalid_rollback_and_reboot();
    return;
#elif REV == 5
    Serial.println("RESET WITHOUT CONFIRM");
    Serial.flush();
    ESP.restart();
    return;
#else
    if (esp_ota_mark_app_valid_cancel_rollback() != ESP_OK) {
      Serial.println("CONFIRM FAILED");
      return;
    }
#endif
  }

  Serial.printf("READY rev=%d config=ok\n", REV);
#if REV <= 2
  delay(250);
  if (!downloadOta()) {
    Serial.println("UPDATE REJECTED");
    return;
  }
  const esp_partition_t *boot = esp_ota_get_boot_partition();
  Serial.printf("SELECT %s\n", boot->label);
  Serial.flush();
  ESP.restart();
#endif
}

void loop() { delay(100); }
