//! Waveshare ESP32-S3-LCD-1.47, SKU 28317 (ESP32-S3R8, PCB revision unknown).
//! Wiring from https://docs.waveshare.com/ESP32-S3-LCD-1.47/Resources-And-Documents
//! and the vendor ESP-IDF example. Pin metadata only, no attached device models yet.
//! RESET goes to EN, not a GPIO. LCD_RST resets only the panel.
use super::BoardModel;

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

pub struct WaveshareLcd147;

impl BoardModel for WaveshareLcd147 {
    fn name(&self) -> &'static str { KEY }
    fn uses_gpio_edges(&self) -> bool { false }
}
