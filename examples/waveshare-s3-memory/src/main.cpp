// SPDX-License-Identifier: MIT
// Standalone ESP32-S3R8 ROM-boot diagnostic. UART0 only.
#include <Arduino.h>
#include <esp_flash.h>
#include <esp_heap_caps.h>
#include <soc/esp32s3/spiram.h>

constexpr size_t MiB = 1u << 20;

static void require_ok(bool ok, const char *stage) {
    if (ok) return;
    Serial.printf("M1 FAIL %s\n", stage);
    Serial.flush();
    for (;;) delay(1000);
}

void setup() {
    Serial.begin(115200);
    Serial.printf("M1 START reset=%d\n", int(esp_reset_reason()));
    uint32_t physical = 0, visible = 0;
    require_ok(esp_flash_get_physical_size(nullptr, &physical) == ESP_OK, "JEDEC");
    require_ok(esp_flash_get_size(nullptr, &visible) == ESP_OK, "flash size");
    Serial.printf("M1 flash physical=%u visible=%u\n", physical, visible);
    require_ok(physical == 16 * MiB && visible == physical, "flash capacity");

    // Fresh simulator image. Read the final word and ask the driver to reject
    // the first word beyond it. Never erase or write the flash.
    uint32_t word = 0;
    require_ok(esp_flash_read(nullptr, &word, visible - sizeof(word), sizeof(word)) == ESP_OK
               && word == UINT32_MAX, "flash tail");
    require_ok(esp_flash_read(nullptr, &word, visible, sizeof(word)) != ESP_OK, "flash limit");
    Serial.println("M1 flash tail=ffffffff limit=rejected");

    require_ok(psramFound(), "PSRAM initialization");
    const size_t size = esp_spiram_get_size();
    Serial.printf("M1 PSRAM detected=%u\n", unsigned(size));
    require_ok(size == 8 * MiB, "PSRAM capacity");
    constexpr size_t bytes = 7 * MiB;
    auto *buf = static_cast<uint8_t *>(heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    require_ok(buf != nullptr, "PSRAM allocation");
    volatile uint8_t *p = buf;
    // Write all endpoints before reading any back to catch aliased pages.
    constexpr size_t page = 65536;
    for (size_t i = 0; i < bytes / page; ++i) {
        p[i * page] = i;
        p[(i + 1) * page - 1] = 255 - i;
    }
    for (size_t i = 0; i < bytes / page; ++i) {
        require_ok(p[i * page] == i && p[(i + 1) * page - 1] == 255 - i, "PSRAM boundaries");
    }
    Serial.printf("M1 PSRAM allocated=%u endpoints=%u\n", unsigned(bytes), unsigned(2 * bytes / page));
    heap_caps_free(buf);
    Serial.println("M1 PASS");
    if (esp_reset_reason() == ESP_RST_SW) {
        Serial.println("M1 REBOOT PASS");
        return;
    }
    Serial.println("M1 RESTART");
    Serial.flush();
    ESP.restart();
}

void loop() { delay(1000); }
