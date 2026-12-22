// SPDX-License-Identifier: MIT
// Standalone M2 display diagnostic for Waveshare ESP32-S3-LCD-1.47 (SKU 28317).
// Exercises ST7789 over hardware SPI3+DMA, hardware SPI2+DMA, and software bit-banged SPI,
// all four rotations, X=34/Y=0 offset, BGR vs RGB order, RAMCTRL little-endian pixels,
// INVOFF/INVON, SLPIN/DISPOFF, hardware reset GRAM retention, and active-high LEDC PWM.
#include <Arduino.h>
#include <driver/gpio.h>
#include <driver/spi_master.h>
#include <esp_heap_caps.h>
#include <cstring>

static constexpr int PIN_MOSI = 45;
static constexpr int PIN_SCLK = 40;
static constexpr int PIN_CS = 42;
static constexpr int PIN_DC = 41;
static constexpr int PIN_RST = 39;
static constexpr int PIN_BL = 48;

static constexpr int LCD_W = 172;
static constexpr int LCD_H = 320;
static constexpr size_t DMA_BUF_PIXELS = 320 * 16; // fits 16 rows in both portrait and landscape
static constexpr int OFFSET_PORTRAIT_X = 34;
static constexpr int OFFSET_PORTRAIT_Y = 0;

static constexpr int LEDC_CH = 0;
static constexpr uint32_t LEDC_FREQ_HZ = 5000;
static constexpr uint8_t LEDC_BITS = 12;
static constexpr uint32_t LEDC_FULL = 1u << LEDC_BITS; // 4096 (5 kHz / 12-bit valid on IDF 4.4 APB 80 MHz)

// Standard RGB565 colors.
static constexpr uint16_t C_BLACK = 0x0000;
static constexpr uint16_t C_RED = 0xF800;
static constexpr uint16_t C_GREEN = 0x07E0;
static constexpr uint16_t C_BLUE = 0x001F;
static constexpr uint16_t C_CYAN = 0x07FF;
static constexpr uint16_t C_MAGENTA = 0xF81F;
static constexpr uint16_t C_YELLOW = 0xFFE0;
static constexpr uint16_t C_WHITE = 0xFFFF;
static constexpr uint16_t C_ORANGE = 0xFC00;

static constexpr uint16_t BARS[7] = {
    C_RED, C_GREEN, C_BLUE, C_CYAN, C_MAGENTA, C_YELLOW, C_WHITE
};

static spi_device_handle_t s_spi = nullptr;
static spi_host_device_t s_host = SPI3_HOST;
static bool s_soft_spi = false;
static uint16_t *s_dma_buf = nullptr;

static void bl_set_duty(uint32_t duty) {
    ledcWrite(LEDC_CH, duty);
    delay(5); // allow multiple 5 kHz timer wraps so LEDC loads and simulator polls duty
}

static void hw_spi_begin(spi_host_device_t host) {
    s_soft_spi = false;
    s_host = host;
    gpio_reset_pin(gpio_num_t(PIN_MOSI));
    gpio_reset_pin(gpio_num_t(PIN_SCLK));
    gpio_reset_pin(gpio_num_t(PIN_CS));

    spi_bus_config_t buscfg = {};
    buscfg.mosi_io_num = PIN_MOSI;
    buscfg.miso_io_num = -1;
    buscfg.sclk_io_num = PIN_SCLK;
    buscfg.quadwp_io_num = -1;
    buscfg.quadhd_io_num = -1;
    buscfg.max_transfer_sz = LCD_W * LCD_H * sizeof(uint16_t);
    ESP_ERROR_CHECK(spi_bus_initialize(host, &buscfg, SPI_DMA_CH_AUTO));

    spi_device_interface_config_t devcfg = {};
    devcfg.clock_speed_hz = 12 * 1000 * 1000;
    devcfg.mode = 0;
    devcfg.spics_io_num = PIN_CS;
    devcfg.queue_size = 4;
    ESP_ERROR_CHECK(spi_bus_add_device(host, &devcfg, &s_spi));
}

static void hw_spi_end() {
    if (s_spi) {
        ESP_ERROR_CHECK(spi_bus_remove_device(s_spi));
        s_spi = nullptr;
        ESP_ERROR_CHECK(spi_bus_free(s_host));
    }
}

static void soft_spi_begin() {
    hw_spi_end();
    s_soft_spi = true;
    gpio_reset_pin(gpio_num_t(PIN_MOSI));
    gpio_reset_pin(gpio_num_t(PIN_SCLK));
    gpio_reset_pin(gpio_num_t(PIN_CS));
    pinMode(PIN_MOSI, OUTPUT);
    pinMode(PIN_SCLK, OUTPUT);
    pinMode(PIN_CS, OUTPUT);
    digitalWrite(PIN_CS, HIGH);
    digitalWrite(PIN_SCLK, LOW);
    digitalWrite(PIN_MOSI, LOW);
}

static void soft_spi_write_byte(uint8_t b) {
    for (int i = 7; i >= 0; --i) {
        digitalWrite(PIN_MOSI, (b >> i) & 1);
        digitalWrite(PIN_SCLK, HIGH);
        digitalWrite(PIN_SCLK, LOW);
    }
}

static void lcd_tx(bool dc, const uint8_t *data, size_t len) {
    digitalWrite(PIN_DC, dc ? HIGH : LOW);
    if (len == 0) return;
    if (s_soft_spi) {
        digitalWrite(PIN_CS, LOW);
        for (size_t i = 0; i < len; ++i) {
            soft_spi_write_byte(data[i]);
        }
        digitalWrite(PIN_CS, HIGH);
        return;
    }
    spi_transaction_t t = {};
    t.length = len * 8;
    t.tx_buffer = data;
    ESP_ERROR_CHECK(spi_device_polling_transmit(s_spi, &t));
}

static void lcd_cmd(uint8_t cmd, const uint8_t *params = nullptr, size_t len = 0) {
    lcd_tx(false, &cmd, 1);
    if (len > 0) lcd_tx(true, params, len);
}

static void lcd_cmd1(uint8_t cmd, uint8_t val) { lcd_cmd(cmd, &val, 1); }

static void lcd_reset() {
    digitalWrite(PIN_RST, LOW);
    delay(20);
    digitalWrite(PIN_RST, HIGH);
    delay(20);
}

static void lcd_set_window(uint16_t x0, uint16_t y0, uint16_t x1, uint16_t y1) {
    uint8_t ca[4] = { uint8_t(x0 >> 8), uint8_t(x0), uint8_t(x1 >> 8), uint8_t(x1) };
    uint8_t ra[4] = { uint8_t(y0 >> 8), uint8_t(y0), uint8_t(y1 >> 8), uint8_t(y1) };
    lcd_cmd(0x2A, ca, 4);
    lcd_cmd(0x2B, ra, 4);
}

static void lcd_init(uint8_t madctl) {
    lcd_cmd(0x11); // SLPOUT
    delay(10);
    lcd_cmd1(0x3A, 0x05); // COLMOD: 16-bit RGB565
    lcd_cmd1(0x36, madctl);
    const uint8_t ramctrl[2] = { 0x00, 0xE0 }; // big-endian 16-bit pixels
    lcd_cmd(0xB0, ramctrl, 2);
    lcd_cmd(0x21); // INVON (IPS module polarity)
    lcd_cmd(0x29); // DISPON
}

static void lcd_fill_rect(uint16_t x, uint16_t y, uint16_t w, uint16_t h, uint16_t color, bool le = false) {
    lcd_set_window(x, y, x + w - 1, y + h - 1);
    const uint16_t encoded = le ? color : uint16_t((color >> 8) | (color << 8));
    const size_t total = size_t(w) * size_t(h);
    const size_t cap = DMA_BUF_PIXELS;
    size_t sent = 0;
    bool first = true;
    while (sent < total) {
        size_t chunk = min(cap, total - sent);
        for (size_t i = 0; i < chunk; ++i) s_dma_buf[i] = encoded;
        if (first) {
            lcd_tx(false, (const uint8_t *)"\x2C", 1);
            first = false;
        }
        lcd_tx(true, reinterpret_cast<const uint8_t *>(s_dma_buf), chunk * 2);
        sent += chunk;
    }
}

// Compute the canonical asymmetric test pattern pixel for logical (lx, ly) in (lw x lh).
// Must match verify.py exactly.
static uint16_t pattern_pixel(int lx, int ly, int lw, int lh) {
    // 4 asymmetric corner markers with distinct sizes and colors.
    if (lx < 10 && ly < 6) return C_RED;            // TL: 10x6 red
    if (lx >= lw - 6 && ly < 10) return C_GREEN;    // TR: 6x10 green
    if (lx < 14 && ly >= lh - 4) return C_BLUE;     // BL: 14x4 blue
    if (lx >= lw - 4 && ly >= lh - 14) return C_YELLOW; // BR: 4x14 yellow
    // Asymmetric interior marker near top-left.
    if (lx >= 18 && lx < 30 && ly >= 14 && ly < 22) return C_ORANGE;
    // Middle band: 7 equal RGB565 vertical color bars.
    int y0 = lh / 4;
    int y1 = (lh * 3) / 4;
    if (ly >= y0 && ly < y1) {
        int bar = (lx * 7) / lw;
        return BARS[bar];
    }
    return C_BLACK;
}

static void draw_test_pattern(uint8_t madctl, int lw, int lh, bool le = false) {
    const uint16_t xoff = (madctl & 0x20) ? OFFSET_PORTRAIT_Y : OFFSET_PORTRAIT_X;
    const uint16_t yoff = (madctl & 0x20) ? OFFSET_PORTRAIT_X : OFFSET_PORTRAIT_Y;
    lcd_set_window(xoff, yoff, xoff + lw - 1, yoff + lh - 1);
    const int strip_rows = 16;
    bool first = true;
    for (int y = 0; y < lh; y += strip_rows) {
        int rows = min(strip_rows, lh - y);
        for (int r = 0; r < rows; ++r) {
            for (int x = 0; x < lw; ++x) {
                uint16_t c = pattern_pixel(x, y + r, lw, lh);
                s_dma_buf[r * lw + x] = le ? c : uint16_t((c >> 8) | (c << 8));
            }
        }
        if (first) {
            lcd_tx(false, (const uint8_t *)"\x2C", 1);
            first = false;
        }
        lcd_tx(true, reinterpret_cast<const uint8_t *>(s_dma_buf), size_t(rows) * size_t(lw) * 2);
    }
}

static void emit_stage(const char *name) {
    Serial.printf("M2 STAGE:%s\n", name);
    Serial.flush();
    delay(20); // hold stage state while --exit-on catches UART0 bytes
}

void setup() {
    Serial.begin(115200);
    s_dma_buf = static_cast<uint16_t *>(heap_caps_malloc(DMA_BUF_PIXELS * sizeof(uint16_t), MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL));
    if (!s_dma_buf) {
        Serial.println("M2 FAIL dma alloc");
        Serial.flush();
        for (;;) delay(1000);
    }

    pinMode(PIN_DC, OUTPUT);
    pinMode(PIN_RST, OUTPUT);
    digitalWrite(PIN_RST, HIGH);
    ledcSetup(LEDC_CH, LEDC_FREQ_HZ, LEDC_BITS);
    ledcAttachPin(PIN_BL, LEDC_CH);
    bl_set_duty(LEDC_FULL);

    hw_spi_begin(SPI3_HOST);
    lcd_reset();

    // 1. Portrait 0 deg (MX | BGR = 0x48, 172x320, X=34, Y=0) over SPI3+DMA.
    lcd_init(0x48);
    draw_test_pattern(0x48, 172, 320);
    emit_stage("spi3_rot0");

    // 2. Landscape 90 deg (MV | MX | MY | BGR = 0xE8, 320x172, X=0, Y=34).
    lcd_cmd1(0x36, 0xE8);
    draw_test_pattern(0xE8, 320, 172);
    emit_stage("spi3_rot90");

    // 3. Portrait 180 deg (MY | BGR = 0x88, 172x320, X=34, Y=0).
    lcd_cmd1(0x36, 0x88);
    draw_test_pattern(0x88, 172, 320);
    emit_stage("spi3_rot180");

    // 4. Landscape 270 deg (MV | BGR = 0x28, 320x172, X=0, Y=34).
    lcd_cmd1(0x36, 0x28);
    draw_test_pattern(0x28, 320, 172);
    emit_stage("spi3_rot270");

    // 5. RGB order (BGR bit cleared: MADCTL = 0x40) swaps red and blue on glass.
    lcd_cmd1(0x36, 0x40);
    draw_test_pattern(0x40, 172, 320);
    emit_stage("spi3_rgb_order");

    // 6. RAMCTRL little-endian (0xB0: 0x00, 0xE8) with BGR restored.
    lcd_cmd1(0x36, 0x48);
    const uint8_t ramctrl_le[2] = { 0x00, 0xE8 };
    lcd_cmd(0xB0, ramctrl_le, 2);
    draw_test_pattern(0x48, 172, 320, true);
    emit_stage("spi3_ramctrl_le");

    // 7. Partial address window patch (magenta 12x12 block at logical x=80..92, y=30..42).
    lcd_fill_rect(OFFSET_PORTRAIT_X + 80, 30, 12, 12, C_MAGENTA, true);
    emit_stage("spi3_partial_window");

    // 8. Inversion off (INVOFF 0x20) inverts the glass.
    lcd_cmd(0x20);
    emit_stage("spi3_invoff");
    lcd_cmd(0x21);

    // 9. Sleep in (SLPIN 0x10) blanks the glass.
    lcd_cmd(0x10);
    emit_stage("spi3_sleep");
    lcd_cmd(0x11);

    // 10. Display off (DISPOFF 0x28) blanks the glass.
    lcd_cmd(0x28);
    emit_stage("spi3_dispoff");
    lcd_cmd(0x29);

    // 11. Hardware reset retains GRAM (re-init without redrawing).
    lcd_reset();
    lcd_init(0x48);
    emit_stage("spi3_reset_retain");

    // 12. Active-high PWM backlight scaling: 50%, 25%, 0%.
    bl_set_duty(LEDC_FULL / 2);
    emit_stage("pwm_50");
    bl_set_duty(LEDC_FULL / 4);
    emit_stage("pwm_25");
    bl_set_duty(0);
    emit_stage("pwm_0");
    bl_set_duty(LEDC_FULL);

    // 13. Hardware SPI2 (FSPI) + DMA.
    hw_spi_end();
    hw_spi_begin(SPI2_HOST);
    lcd_fill_rect(OFFSET_PORTRAIT_X, 0, LCD_W, LCD_H, C_BLACK);
    lcd_fill_rect(OFFSET_PORTRAIT_X + 10, 10, 40, 20, C_CYAN);
    lcd_fill_rect(OFFSET_PORTRAIT_X + 120, 280, 32, 24, C_MAGENTA);
    emit_stage("spi2_pattern");

    // 14. Software bit-banged SPI on the exact same GPIOs.
    soft_spi_begin();
    lcd_fill_rect(OFFSET_PORTRAIT_X + 60, 120, 48, 48, C_GREEN);
    lcd_fill_rect(OFFSET_PORTRAIT_X + 70, 130, 28, 28, C_RED);
    emit_stage("soft_spi_pattern");

    Serial.println("M2 ALL DONE");
    Serial.flush();
}

void loop() { delay(1000); }
