// SPDX-License-Identifier: MIT
//! Waveshare ESP32-S3-LCD-1.47, SKU 28317 (ESP32-S3R8, PCB revision unknown).
//! Wiring from https://docs.waveshare.com/ESP32-S3-LCD-1.47/Resources-And-Documents
//! and the vendor ESP-IDF example.
//! ST7789 172x320 IPS display (active-high LEDC/GPIO backlight on GPIO 48) reuses
//! `esp_soc::devices::DcsPanel` and `SpiBitBang`. Single WS2812B-0807 RGB LED on GPIO 38
//! reuses `esp_soc::devices::Ws2812Chain` via RMT. BOOT button grounds GPIO 0 (active low);
//! RESET goes to EN, not a GPIO. LCD_RST (GPIO 39) resets only the panel.
//! SDMMC pin constants are recorded below, but the card slot remains unattached.
use esp_soc::board::{BoardModel, SpiPins, VirtualCycle};
use esp_soc::devices::{DcsPanel, SpiBitBang, Ws2812Chain};

pub const KEY: &str = "waveshare-esp32-s3-lcd-1.47";
pub const FLASH_MIB: usize = 16;
pub const PSRAM_MIB: usize = 8;
pub const BOOT: u8 = 0;
pub const LCD_MOSI: u8 = 45;
pub const LCD_SCLK: u8 = 40;
pub const LCD_CS: u8 = 42;
pub const LCD_DC: u8 = 41;
pub const LCD_RST: u8 = 39;
pub const LCD_BL: u8 = 48;
pub const RGB_DATA: u8 = 38;
pub const SD_CMD: u8 = 15;
pub const SD_CLK: u8 = 14;
/// D0 through D3 in bus order.
pub const SD_DATA: [u8; 4] = [16, 18, 17, 21];

/// Visible 172x320 glass inside the ST7789's 240x320 GRAM: columns 34..206, rows 0..320.
pub const LCD_WIDTH: usize = 172;
pub const LCD_HEIGHT: usize = 320;
pub const LCD_COL_OFFSET: usize = 34;
pub const LCD_ROW_OFFSET: usize = 0;

/// Render the 172x320 glass from the ST7789's 240x320 GRAM.
///
/// Follows the Waveshare C6 1.47" geometry: columns `34..206` scanned in the mirrored
/// direction matching `MADCTL.MX` in the vendor ESP-IDF driver, rows `0..320`, and R/B
/// swapped unless `MADCTL.BGR` (bit 3) is set. Unlike the C6 model, `INVON` (0x21) is
/// applied: this IPS module needs inversion enabled for true RGB565 colors (both vendor
/// ESP-IDF and Arduino drivers send `0x21`), so `INVOFF`/`INVON` visibly invert the glass.
/// Active-high `light` scales each RGB565 channel linearly over `0..=65535`.
pub fn lcd_visible(p: &DcsPanel, reset: bool, light: u16) -> Vec<u16> {
    let mut out = vec![0u16; LCD_WIDTH * LCD_HEIGHT];
    let light = u32::from(light);
    if reset || !p.on || p.sleeping || light == 0 {
        return out;
    }
    let exchange = p.madctl & 0x08 == 0;
    let scale = |v: u16| ((u32::from(v) * light + 32767) / 65535) as u16;
    for r in 0..LCD_HEIGHT {
        let row_base = (LCD_ROW_OFFSET + r) * p.cols;
        for x in 0..LCD_WIDTH {
            let c = LCD_COL_OFFSET + LCD_WIDTH - 1 - x;
            let mut px = p.gram[row_base + c];
            if exchange {
                px = (px & 0x07e0) | ((px & 0xf800) >> 11) | ((px & 0x001f) << 11);
            }
            if !p.inverted {
                px = !px;
            }
            if light < u32::from(u16::MAX) {
                px = (scale(px >> 11) << 11) | (scale((px >> 5) & 63) << 5) | scale(px & 31);
            }
            out[r * LCD_WIDTH + x] = px;
        }
    }
    out
}

pub struct WaveshareLcd147 {
    /// ST7789 controller (240x320 GRAM); `lcd_visible` renders the 172x320 glass.
    pub panel: DcsPanel,
    /// Single WS2812B-0807 RGB LED on GPIO 38 (24-bit GRB, MSB first).
    pub led: Ws2812Chain,
    spi: SpiBitBang,
    reset: bool,
    boot_down: bool,
    /// Active-high GPIO backlight level (0 off/undriven, `u16::MAX` high).
    gpio_light: u16,
    /// Active-high LEDC PWM backlight duty (`0..=65535`) when a running channel drives `LCD_BL`.
    pwm_light: Option<u16>,
    version: u64,
    pub gpio_events: u64,
}

impl Default for WaveshareLcd147 {
    fn default() -> Self { Self::new() }
}

impl WaveshareLcd147 {
    pub fn new() -> Self {
        Self {
            panel: DcsPanel::st7789(),
            led: Ws2812Chain::new(1),
            spi: SpiBitBang::new(LCD_SCLK, LCD_MOSI, LCD_CS),
            reset: false,
            boot_down: false,
            gpio_light: 0,
            pwm_light: None,
            version: 0,
            gpio_events: 0,
        }
    }

    /// Effective active-high backlight brightness in `0..=65535`.
    pub fn light(&self) -> u16 {
        self.pwm_light.unwrap_or(self.gpio_light)
    }

    fn panel_byte(&mut self, byte: u8) {
        if self.reset {
            return;
        }
        let before = (self.panel.pixels_written, self.panel.state_changes);
        self.panel.byte(byte);
        if before != (self.panel.pixels_written, self.panel.state_changes) {
            self.version = self.version.wrapping_add(1);
        }
    }

    fn set_reset(&mut self, asserted: bool) {
        if asserted == self.reset {
            return;
        }
        self.reset = asserted;
        if asserted {
            self.panel.reset();
            self.spi.pin(LCD_CS, true);
        }
        self.version = self.version.wrapping_add(1);
    }

    fn set_gpio_light(&mut self, high: bool) {
        let level = if high { u16::MAX } else { 0 };
        if level == self.gpio_light {
            return;
        }
        let prev = self.light();
        self.gpio_light = level;
        if self.light() != prev {
            self.version = self.version.wrapping_add(1);
        }
    }
}

impl BoardModel for WaveshareLcd147 {
    fn name(&self) -> &'static str { KEY }
    fn uses_gpio_edges(&self) -> bool { true }
    fn uses_spi_pins(&self) -> bool { true }

    fn input_levels(&self) -> Vec<(u8, bool)> {
        vec![(BOOT, !self.boot_down)]
    }

    fn boot_button(&self) -> Option<(u8, bool)> {
        Some((BOOT, self.boot_down))
    }

    fn host_gpio_input(&mut self, pin: u8, high: bool) {
        if pin == BOOT {
            self.boot_down = !high;
        }
    }

    fn named_pin(&self, name: &str) -> Option<u8> {
        match name {
            "boot" | "btn" | "btn1" => Some(BOOT),
            _ => None,
        }
    }

    fn guest_reset(&mut self, _cycle: VirtualCycle, _cause: u32) {
        // MCU reset releases its own output drives (backlight, LCD_RST, CS), while the board
        // remains powered: ST7789 GRAM and the latched WS2812B color survive until overwritten.
        // A full power cycle calls `power_cycle()`.
        let prev_light = self.light();
        self.pwm_light = None;
        self.gpio_light = 0;
        self.set_reset(false);
        self.spi.pin(LCD_CS, true);
        if self.light() != prev_light {
            self.version = self.version.wrapping_add(1);
        }
    }

    fn power_cycle(&mut self) {
        // Complete power loss clears ST7789 GRAM, WS2812B latch, backlight, and BOOT state.
        let version = self.version.wrapping_add(1);
        let gpio_events = self.gpio_events;
        *self = Self::new();
        self.version = version;
        self.gpio_events = gpio_events;
    }

    fn rmt_frame(&mut self, pin: u8, bits: &[bool]) {
        if pin == RGB_DATA {
            self.led.from_bits(bits);
        }
    }

    fn leds(&self) -> Option<(&[[u8; 3]], u64)> {
        Some((&self.led.leds, self.led.updates))
    }

    fn gpio_changes(&mut self, changes: &[(u8, bool)]) {
        for &(pin, level) in changes {
            self.gpio_events += 1;
            match pin {
                LCD_DC => self.panel.dc = level,
                LCD_RST => self.set_reset(!level),
                LCD_BL => self.set_gpio_light(level),
                _ => {
                    if let Some(byte) = self.spi.pin(pin, level) {
                        self.panel_byte(byte);
                    }
                }
            }
        }
    }

    fn gpio_output_at(&mut self, _cycle: VirtualCycle, changes: &[(u8, bool)], enabled: u64, output: u64) {
        self.gpio_events += changes.len() as u64;
        let bit = |pin: u8| 1u64 << pin;
        // Enabling an already-driven pin emits no edge in `changes`. Handle control lines
        // and data/select before SCLK so a single register write updating MOSI/CS/D/C and
        // SCLK together samples the new levels.
        let reset_low = (enabled & !output) & bit(LCD_RST) != 0;
        self.set_reset(reset_low);
        let bl_high = (enabled & output) & bit(LCD_BL) != 0;
        self.set_gpio_light(bl_high);
        if enabled & bit(LCD_DC) != 0 {
            self.panel.dc = output & bit(LCD_DC) != 0;
        }
        let cs_high = self.reset || (enabled & !output) & bit(LCD_CS) == 0;
        self.spi.pin(LCD_CS, cs_high);
        if enabled & bit(LCD_MOSI) != 0 {
            self.spi.pin(LCD_MOSI, output & bit(LCD_MOSI) != 0);
        }
        for &(pin, level) in changes {
            if pin == LCD_SCLK {
                if let Some(byte) = self.spi.pin(LCD_SCLK, level) {
                    self.panel_byte(byte);
                }
            }
        }
    }

    fn advance_inputs_with_clock(&mut self, _cycle: VirtualCycle, clock: &dyn Fn(u8) -> Option<(f64, u32)>) {
        let prev = self.light();
        self.pwm_light = clock(LCD_BL).map(|(_, duty)| duty.min(u32::from(u16::MAX)) as u16);
        if self.light() != prev {
            self.version = self.version.wrapping_add(1);
        }
    }

    fn spi_transfer_pins(&mut self, host: u8, pins: SpiPins, tx: &[u8], rx_len: usize) -> Vec<u8> {
        if matches!(host, 2 | 3) && self.spi.wired_to(pins) {
            for &byte in tx {
                self.panel_byte(byte);
            }
        }
        vec![0xff; rx_len]
    }

    fn gpio_events(&self) -> u64 { self.gpio_events }

    fn display(&self) -> Option<(u32, u32, Vec<u16>, u64)> {
        Some((
            LCD_WIDTH as u32,
            LCD_HEIGHT as u32,
            lcd_visible(&self.panel, self.reset, self.light()),
            self.version,
        ))
    }

    fn display_version(&self) -> u64 { self.version }
    fn display_quiet_push(&self) -> bool { true }
    fn display_frames(&self) -> u64 { self.panel.frames }
    fn display_state(&self) -> Option<(bool, bool, u8)> {
        let brightness = ((u32::from(self.light()) * 255 + 32767) / 65535) as u8;
        Some((self.panel.on && !self.reset, self.panel.sleeping, brightness))
    }

    fn gram(&self) -> Option<(Vec<u16>, usize, usize)> {
        Some((self.panel.gram.clone(), self.panel.cols, self.panel.rows))
    }

    fn report(&self) -> String {
        let p = &self.panel;
        format!(
            "[emu] waveshare-s3-lcd147: {} RAMWR, {} pixels, madctl={:#04x} colmod={:#04x} le={} inverted={} on={} sleeping={} reset={} resets={} light={}/65535 bbox={:?}; led {:?} ({} updates); boot={}; gpio events {}",
            p.frames, p.pixels_written, p.madctl, p.colmod, p.little_endian, p.inverted,
            p.on, p.sleeping, self.reset, p.resets, self.light(), p.bbox(),
            self.led.leds[0], self.led.updates,
            if self.boot_down { "pressed" } else { "released" },
            self.gpio_events
        )
    }
}
