// SPDX-License-Identifier: MIT
// M6 persistent flash and NVS diagnostic firmware for Waveshare ESP32-S3-LCD-1.47.
//
// Exercises both:
//   - NVS (`type=data, subtype=nvs`) via Preferences: boot counter, string label, 32-byte blob.
//     These must persist across restarts/power cycles and be erased by `--factory-reset`.
//   - A separate non-NVS data partition (`keep`, subtype=spiffs) via raw esp_partition_* calls.
//     This must persist across restarts/power cycles AND survive `--factory-reset`.

#include <Arduino.h>
#include <Preferences.h>
#include <esp_flash.h>
#include <esp_partition.h>

static constexpr char NVS_NS[] = "ws_m6";
static constexpr char KEEP_MAGIC[] = "KEEP-M6-OK";
static constexpr size_t BLOB_LEN = 32;

static Preferences gPrefs;
static String gLine;

static void makeExpectedBlob(uint8_t out[BLOB_LEN]) {
  for (size_t i = 0; i < BLOB_LEN; i++) {
    out[i] = (uint8_t)(0xa5u ^ (i * 7u));
  }
}

static bool checkOrInitKeepPartition(const char *&status) {
  const esp_partition_t *part = esp_partition_find_first(
      ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_DATA_SPIFFS, "keep");
  if (!part) {
    status = "MISSING";
    return false;
  }
  char buf[sizeof(KEEP_MAGIC)] = {};
  if (esp_partition_read(part, 0, buf, sizeof(buf) - 1) != ESP_OK) {
    status = "READ_ERR";
    return false;
  }
  if (memcmp(buf, KEEP_MAGIC, sizeof(KEEP_MAGIC) - 1) == 0) {
    status = "PRESENT";
    return true;
  }
  // Erase one 4 KiB sector before programming the marker; SPI flash writes only clear bits.
  if (esp_partition_erase_range(part, 0, 4096) != ESP_OK ||
      esp_partition_write(part, 0, KEEP_MAGIC, sizeof(KEEP_MAGIC) - 1) != ESP_OK) {
    status = "WRITE_ERR";
    return false;
  }
  status = "INIT";
  return true;
}

static void handleLine(const String &line) {
  if (line.startsWith("LABEL ")) {
    String val = line.substring(6);
    val.trim();
    if (gPrefs.begin(NVS_NS, false)) {
      gPrefs.putString("label", val);
      gPrefs.end();
      Serial.printf("M6_LABEL_SET label=%s\n", val.c_str());
    } else {
      Serial.println("M6_LABEL_ERR");
    }
  }
}

void setup() {
  Serial.begin(115200);
  delay(80);

  uint32_t flashSize = 0;
  esp_flash_get_size(nullptr, &flashSize);

  uint32_t count = 0;
  String label = "default";
  bool blobOk = false;

  if (gPrefs.begin(NVS_NS, false)) {
    count = gPrefs.getUInt("boot_count", 0) + 1;
    gPrefs.putUInt("boot_count", count);
    label = gPrefs.getString("label", "default");

    uint8_t expected[BLOB_LEN];
    uint8_t actual[BLOB_LEN] = {};
    makeExpectedBlob(expected);
    size_t got = gPrefs.getBytesLength("blob");
    if (got == BLOB_LEN && gPrefs.getBytes("blob", actual, BLOB_LEN) == BLOB_LEN) {
      blobOk = (memcmp(actual, expected, BLOB_LEN) == 0);
    } else if (got == 0) {
      blobOk = (gPrefs.putBytes("blob", expected, BLOB_LEN) == BLOB_LEN);
    }
    gPrefs.end();
  }

  const char *keepStatus = "ERR";
  checkOrInitKeepPartition(keepStatus);

  Serial.printf("M6_BOOT rst=%d flash=%u boot_count=%u label=%s blob_ok=%d keep=%s\n",
                (int)esp_reset_reason(),
                (unsigned)flashSize,
                (unsigned)count,
                label.c_str(),
                blobOk ? 1 : 0,
                keepStatus);
  Serial.println("M6_READY");
}

void loop() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      handleLine(gLine);
      gLine = "";
    } else if (gLine.length() < 128) {
      gLine += c;
    }
  }
  delay(5);
}
