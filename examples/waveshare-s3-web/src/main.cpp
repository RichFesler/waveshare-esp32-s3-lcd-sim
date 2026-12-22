// SPDX-License-Identifier: MIT
// Interactive M4 browser UI demo for Waveshare ESP32-S3-LCD-1.47 (SKU 28317).
// Drives ST7789 (SPI3+DMA, 172x320, X=34, Y=0, MADCTL=0x48), active-high LEDC PWM
// backlight on GPIO48, WS2812B-0807 on GPIO38, and active-low BOOT on GPIO0.
#include <Arduino.h>
#include <driver/spi_master.h>
#include <esp_heap_caps.h>

static constexpr int PIN_BOOT = 0;
static constexpr int PIN_RGB = 38;
static constexpr int PIN_RST = 39;
static constexpr int PIN_SCLK = 40;
static constexpr int PIN_DC = 41;
static constexpr int PIN_CS = 42;
static constexpr int PIN_MOSI = 45;
static constexpr int PIN_BL = 48;

static constexpr int LCD_W = 172;
static constexpr int LCD_H = 320;
static constexpr int OFFSET_X = 34;

static constexpr int LEDC_CH = 0;
static constexpr uint32_t LEDC_FREQ_HZ = 5000;
static constexpr uint8_t LEDC_BITS = 12;
static constexpr uint32_t LEDC_FULL = 1u << LEDC_BITS;

static constexpr uint16_t C_BG = 0x0842; // dark slate
static constexpr uint16_t C_RED = 0xF800;
static constexpr uint16_t C_GREEN = 0x07E0;
static constexpr uint16_t C_BLUE = 0x001F;
static constexpr uint16_t C_CYAN = 0x07FF;
static constexpr uint16_t C_MAGENTA = 0xF81F;
static constexpr uint16_t C_YELLOW = 0xFFE0;
static constexpr uint16_t C_WHITE = 0xFFFF;
static constexpr uint16_t BARS[7] = { C_RED, C_GREEN, C_BLUE, C_CYAN, C_MAGENTA, C_YELLOW, C_WHITE };

static spi_device_handle_t s_spi = nullptr;
static uint16_t *s_buf = nullptr;
static int s_last_boot = HIGH;
static int s_presses = 0;

static void lcd_tx(bool dc, const uint8_t *data, size_t len) {
    digitalWrite(PIN_DC, dc ? HIGH : LOW);
    if (!len) return;
    spi_transaction_t t = {};
    t.length = len * 8;
    t.tx_buffer = data;
    ESP_ERROR_CHECK(spi_device_polling_transmit(s_spi, &t));
}

static void lcd_cmd(uint8_t cmd, const uint8_t *params = nullptr, size_t len = 0) {
    lcd_tx(false, &cmd, 1);
    if (len) lcd_tx(true, params, len);
}

static uint16_t scene_pixel(int x, int y, bool pressed) {
    // 4 asymmetric corner markers to make orientation and clipping unmistakable.
    if (x < 10 && y < 6) return C_RED;
    if (x >= LCD_W - 6 && y < 10) return C_GREEN;
    if (x < 14 && y >= LCD_H - 4) return C_BLUE;
    if (x >= LCD_W - 4 && y >= LCD_H - 14) return C_YELLOW;
    // Upper status banner reflects live BOOT state.
    if (y >= 24 && y < 58 && x >= 16 && x < LCD_W - 16) {
        return pressed ? C_MAGENTA : C_CYAN;
    }
    // Middle RGBCMYW color bars.
    if (y >= 96 && y < 224) {
        return BARS[(x * 7) / LCD_W];
    }
    // Lower accent bar.
    if (y >= 256 && y < 276 && x >= 24 && x < LCD_W - 24) {
        return pressed ? C_YELLOW : C_GREEN;
    }
    return C_BG;
}

static void draw_scene(bool pressed) {
    uint8_t ca[4] = { 0, OFFSET_X, 0, OFFSET_X + LCD_W - 1 };
    uint8_t ra[4] = { 0, 0, (LCD_H - 1) >> 8, (LCD_H - 1) & 0xFF };
    lcd_cmd(0x2A, ca, 4);
    lcd_cmd(0x2B, ra, 4);
    const int strip = 16;
    bool first = true;
    for (int y = 0; y < LCD_H; y += strip) {
        int rows = min(strip, LCD_H - y);
        for (int r = 0; r < rows; ++r) {
            for (int x = 0; x < LCD_W; ++x) {
                uint16_t c = scene_pixel(x, y + r, pressed);
                s_buf[r * LCD_W + x] = uint16_t((c >> 8) | (c << 8));
            }
        }
        if (first) {
            lcd_tx(false, (const uint8_t *)"\x2C", 1);
            first = false;
        }
        lcd_tx(true, reinterpret_cast<const uint8_t *>(s_buf), size_t(rows) * LCD_W * 2);
    }
}

void setup() {
    Serial.begin(115200);
    pinMode(PIN_BOOT, INPUT_PULLUP);
    pinMode(PIN_DC, OUTPUT);
    pinMode(PIN_RST, OUTPUT);
    digitalWrite(PIN_RST, HIGH);

    ledcSetup(LEDC_CH, LEDC_FREQ_HZ, LEDC_BITS);
    ledcAttachPin(PIN_BL, LEDC_CH);
    ledcWrite(LEDC_CH, LEDC_FULL);

    s_buf = static_cast<uint16_t *>(heap_caps_malloc(LCD_W * 16 * sizeof(uint16_t), MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL));
    spi_bus_config_t buscfg = {};
    buscfg.mosi_io_num = PIN_MOSI;
    buscfg.miso_io_num = -1;
    buscfg.sclk_io_num = PIN_SCLK;
    buscfg.quadwp_io_num = -1;
    buscfg.quadhd_io_num = -1;
    buscfg.max_transfer_sz = LCD_W * LCD_H * 2;
    ESP_ERROR_CHECK(spi_bus_initialize(SPI3_HOST, &buscfg, SPI_DMA_CH_AUTO));

    spi_device_interface_config_t devcfg = {};
    devcfg.clock_speed_hz = 12 * 1000 * 1000;
    devcfg.mode = 0;
    devcfg.spics_io_num = PIN_CS;
    devcfg.queue_size = 4;
    ESP_ERROR_CHECK(spi_bus_add_device(SPI3_HOST, &devcfg, &s_spi));

    digitalWrite(PIN_RST, LOW);
    delay(15);
    digitalWrite(PIN_RST, HIGH);
    delay(15);

    const uint8_t colmod = 0x05;
    const uint8_t madctl = 0x48; // MX | BGR (ESP-IDF portrait 0 deg)
    const uint8_t ramctrl[2] = { 0x00, 0xE0 };
    lcd_cmd(0x11);
    delay(10);
    lcd_cmd(0x3A, &colmod, 1);
    lcd_cmd(0x36, &madctl, 1);
    lcd_cmd(0xB0, ramctrl, 2);
    lcd_cmd(0x21); // INVON
    lcd_cmd(0x29); // DISPON

    draw_scene(false);
    neopixelWrite(PIN_RGB, 0, 220, 255); // cyan idle indicator
    delay(5);

    Serial.printf("M4 READY reset=%d\n", int(esp_reset_reason()));
    Serial.flush();
}

void loop() {
    int level = digitalRead(PIN_BOOT);
    if (level != s_last_boot) {
        s_last_boot = level;
        if (level == LOW) {
            ++s_presses;
            ledcWrite(LEDC_CH, LEDC_FULL / 2); // 50% backlight while held
            neopixelWrite(PIN_RGB, 255, 0, 200); // magenta
            draw_scene(true);
            Serial.printf("M4 BOOT:LOW count=%d bl=50\n", s_presses);
        } else {
            ledcWrite(LEDC_CH, LEDC_FULL); // 100% backlight when released
            neopixelWrite(PIN_RGB, 0, 255, 80); // green
            draw_scene(false);
            Serial.printf("M4 BOOT:HIGH count=%d bl=100\n", s_presses);
        }
        Serial.flush();
    }
    delay(2);
}
