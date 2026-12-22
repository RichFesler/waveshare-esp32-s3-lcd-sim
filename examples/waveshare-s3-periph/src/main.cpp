// SPDX-License-Identifier: MIT
// Standalone M3 peripheral diagnostic for Waveshare ESP32-S3-LCD-1.47 (SKU 28317).
// Tests RMT-driven WS2812B-0807 on GPIO38 (GRB, 24-bit MSB first), active-low BOOT on GPIO0,
// and software reset retention vs power-on boot.
#include <Arduino.h>

static constexpr uint8_t PIN_BOOT = 0;
static constexpr uint8_t PIN_RGB = 38;

struct ColorStep {
    const char *name;
    uint8_t r, g, b;
};

static const ColorStep STEPS[] = {
    { "red",     255,   0,   0 },
    { "green",     0, 255,   0 },
    { "blue",      0,   0, 255 },
    { "cyan",      0, 255, 255 },
    { "magenta", 255,   0, 255 },
    { "yellow",  255, 255,   0 },
    { "white",   255, 255, 255 },
    { "dim_red",  16,   0,   0 },
    { "mixed",    32,  96, 160 },
    { "min_nz",    1,   2,   3 },
    { "off",       0,   0,   0 },
    { "retain",   42,  84, 168 },
};

static int s_last_boot = -1;

static void emit(const char *msg) {
    Serial.println(msg);
    Serial.flush();
    delay(20); // hold state while --exit-on reads UART0
}

static void poll_boot() {
    int level = digitalRead(PIN_BOOT);
    if (level != s_last_boot) {
        s_last_boot = level;
        Serial.printf("M3 BOOT:%s\n", level == LOW ? "LOW" : "HIGH");
        Serial.flush();
    }
}

void setup() {
    Serial.begin(115200);
    pinMode(PIN_BOOT, INPUT_PULLUP);
    const int reason = int(esp_reset_reason());
    Serial.printf("M3 START reset=%d\n", reason);
    Serial.flush();

    if (reason == ESP_RST_SW) {
        // After software reset, do not rewrite the LED so the host can verify retention.
        emit("M3 REBOOT HOLD");
        return;
    }

    for (const auto &s : STEPS) {
        neopixelWrite(PIN_RGB, s.r, s.g, s.b);
        delay(5); // ensure RMT transmission and >=50 us latch complete
        Serial.printf("M3 LED:%s=%u,%u,%u\n", s.name, s.r, s.g, s.b);
        Serial.flush();
        delay(20);
    }

    // Monitor BOOT press/release window driven by script.
    const unsigned long start = millis();
    s_last_boot = digitalRead(PIN_BOOT);
    Serial.printf("M3 BOOT_INIT:%s\n", s_last_boot == LOW ? "LOW" : "HIGH");
    Serial.flush();
    while (millis() - start < 260) {
        poll_boot();
        delay(2);
    }

    // Trigger software reset while BOOT may be held low to prove straps are not resampled.
    emit("M3 SW_RESTART");
    ESP.restart();
}

void loop() {
    poll_boot();
    delay(2);
}
