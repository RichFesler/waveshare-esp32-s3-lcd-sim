// SPDX-License-Identifier: MIT
//! Integration tests for Waveshare ESP32-S3-LCD-1.47 display, PWM backlight,
//! WS2812B RGB LED, RMT routing, BOOT/RESET strap sampling, and power-cycle behavior.
use esp32s3::board::waveshare_lcd147::{
    WaveshareLcd147, BOOT, KEY, LCD_BL, LCD_COL_OFFSET, LCD_CS, LCD_DC, LCD_HEIGHT, LCD_MOSI,
    LCD_RST, LCD_ROW_OFFSET, LCD_SCLK, LCD_WIDTH, RGB_DATA,
};
use esp_soc::board::{BoardModel, SpiPins};
use esp_soc::devices::Ws2812Chain;
use esp_soc::SocBus as _;
use emu_core::bus::Bus;

const GPIO_OUT1_W1TS: u32 = 0x6000_4014;
const GPIO_OUT1_W1TC: u32 = 0x6000_4018;
const GPIO_ENABLE1_W1TS: u32 = 0x6000_4030;
const GPIO_FUNC_OUT_SEL_BASE: u32 = 0x6000_4554;
const IO_MUX_BASE: u32 = 0x6000_9004;
const SPI2_BASE: u32 = 0x6002_4000;
const SPI3_BASE: u32 = 0x6002_5000;
const LEDC_BASE: u32 = 0x6001_9000;
const SYSTEM_PERIP_CLK_EN0: u32 = 0x600c_0018;
const FIRST_DESC: u32 = 0x3fc9_0100;
const DMA_DATA: u32 = 0x3fc9_0200;

fn display_pins() -> SpiPins {
    SpiPins { sclk: 1 << LCD_SCLK, mosi: 1 << LCD_MOSI, miso: None, cs: 1 << LCD_CS }
}

fn send_cmd(b: &mut dyn BoardModel, host: u8, cmd: u8, params: &[u8]) {
    let pins = display_pins();
    b.gpio_changes(&[(LCD_DC, false)]);
    b.spi_transfer_pins(host, pins, &[cmd], 0);
    if !params.is_empty() {
        b.gpio_changes(&[(LCD_DC, true)]);
        b.spi_transfer_pins(host, pins, params, 0);
    }
}

fn write_window(b: &mut dyn BoardModel, host: u8, x0: u16, y0: u16, x1: u16, y1: u16, bytes: &[u8]) {
    send_cmd(b, host, 0x2a, &[x0.to_be_bytes()[0], x0.to_be_bytes()[1], x1.to_be_bytes()[0], x1.to_be_bytes()[1]]);
    send_cmd(b, host, 0x2b, &[y0.to_be_bytes()[0], y0.to_be_bytes()[1], y1.to_be_bytes()[0], y1.to_be_bytes()[1]]);
    send_cmd(b, host, 0x2c, bytes);
}

fn init_panel(b: &mut dyn BoardModel, host: u8, madctl: u8) {
    send_cmd(b, host, 0x11, &[]);
    send_cmd(b, host, 0x3a, &[0x05]);
    send_cmd(b, host, 0x36, &[madctl]);
    send_cmd(b, host, 0x21, &[]);
    send_cmd(b, host, 0x29, &[]);
    b.gpio_changes(&[(LCD_BL, true)]);
}

fn px(frame: &[u16], x: usize, y: usize) -> u16 {
    frame[y * LCD_WIDTH + x]
}

fn bitbang_byte(b: &mut dyn BoardModel, byte: u8) {
    b.gpio_changes(&[(LCD_CS, false)]);
    for i in 0..8 {
        let bit = byte & (0x80 >> i) != 0;
        b.gpio_changes(&[(LCD_MOSI, bit), (LCD_SCLK, true), (LCD_SCLK, false)]);
    }
    b.gpio_changes(&[(LCD_CS, true)]);
}

fn bus_write_gpio_out1(bus: &mut esp32s3::bus::SocBus, pin: u8, high: bool) {
    let reg = if high { GPIO_OUT1_W1TS } else { GPIO_OUT1_W1TC };
    bus.write32(reg, 1 << (pin - 32)).unwrap();
}

fn bus_route_out(bus: &mut esp32s3::bus::SocBus, pin: u8, signal: u32) {
    bus.write32(IO_MUX_BASE + u32::from(pin) * 4, 1 << 12).unwrap(); // MCU_SEL = GPIO
    bus.write32(GPIO_ENABLE1_W1TS, 1 << (pin - 32)).unwrap();
    bus.write32(GPIO_FUNC_OUT_SEL_BASE + u32::from(pin) * 4, signal).unwrap();
}

fn bus_gpspi_tx(bus: &mut esp32s3::bus::SocBus, base: u32, dc: bool, bytes: &[u8]) {
    bus_write_gpio_out1(bus, LCD_DC, dc);
    for chunk in bytes.chunks(64) {
        let mut w = [0u32; 16];
        for (i, &byte) in chunk.iter().enumerate() {
            w[i / 4] |= u32::from(byte) << ((i % 4) * 8);
        }
        for (i, &word) in w.iter().take(chunk.len().div_ceil(4)).enumerate() {
            bus.write32(base + 0x98 + (i as u32) * 4, word).unwrap();
        }
        bus.write32(base + 0x10, 1 << 27).unwrap(); // USR_MOSI
        bus.write32(base + 0x1c, (chunk.len() as u32) * 8 - 1).unwrap();
        bus.write32(base, 1 << 24).unwrap(); // USR
        assert_eq!(bus.read32(base).unwrap() & (1 << 24), 0);
    }
}

#[test]
fn defaults_and_power_on_blank_state() {
    let b = WaveshareLcd147::new();
    assert_eq!(b.name(), KEY);
    assert!(b.uses_gpio_edges());
    assert!(b.uses_spi_pins());
    assert_eq!((LCD_WIDTH, LCD_HEIGHT, LCD_COL_OFFSET, LCD_ROW_OFFSET), (172, 320, 34, 0));
    assert_eq!(b.light(), 0);
    let (w, h, frame, ver) = b.display().unwrap();
    assert_eq!((w, h, ver), (172, 320, 0));
    assert!(frame.iter().all(|&p| p == 0));
    assert_eq!(b.gram().unwrap().1, 240);
    assert_eq!(b.gram().unwrap().2, 320);
}

#[test]
fn all_four_rotations_place_asymmetric_corners_accurately() {
    // Vendor ESP-IDF LVGL rotation table: (madctl, logical_w, logical_h, map (lx,ly) -> (gx,gy)).
    const RED: u16 = 0xf800;
    const GREEN: u16 = 0x07e0;
    const BLUE: u16 = 0x001f;
    const YELLOW: u16 = 0xffe0;
    const CYAN: u16 = 0x07ff;

    let cases: [(u8, u16, u16, fn(usize, usize) -> (usize, usize)); 4] = [
        (0x48, 172, 320, |x, y| (x, y)),
        (0xe8, 320, 172, |x, y| (y, 319 - x)),
        (0x88, 172, 320, |x, y| (171 - x, 319 - y)),
        (0x28, 320, 172, |x, y| (171 - y, x)),
    ];

    for (madctl, lw, lh, map) in cases {
        let mut b = WaveshareLcd147::new();
        init_panel(&mut b, 3, madctl);
        let (xoff, yoff) = if madctl & 0x20 == 0 { (34u16, 0u16) } else { (0u16, 34u16) };
        let corners = [
            (0usize, 0usize, RED),
            (lw as usize - 1, 0, GREEN),
            (0, lh as usize - 1, BLUE),
            (lw as usize - 1, lh as usize - 1, YELLOW),
            (3, 1, CYAN), // asymmetric interior marker
        ];
        for (lx, ly, color) in corners {
            let x = lx as u16 + xoff;
            let y = ly as u16 + yoff;
            write_window(&mut b, 3, x, y, x, y, &color.to_be_bytes());
        }
        let (_, _, frame, _) = b.display().unwrap();
        let non_black = frame.iter().filter(|&&p| p != 0).count();
        assert_eq!(non_black, corners.len(), "madctl={madctl:#04x}");
        for (lx, ly, color) in corners {
            let (gx, gy) = map(lx, ly);
            assert_eq!(px(&frame, gx, gy), color, "madctl={madctl:#04x} ({lx},{ly})->({gx},{gy})");
        }
    }
}

#[test]
fn offset_clipping_bgr_ramctrl_and_inversion() {
    let mut b = WaveshareLcd147::new();
    init_panel(&mut b, 3, 0x48); // MX | BGR

    // Write a 3-pixel row spanning col 33 (clipped), 34 (visible), 35 (visible).
    // With MX, firmware col 34 -> GRAM col 205 -> glass x=0, col 35 -> glass x=1.
    let red = 0xf800u16.to_be_bytes();
    let green = 0x07e0u16.to_be_bytes();
    let blue = 0x001fu16.to_be_bytes();
    write_window(&mut b, 3, 33, 0, 35, 0, &[red[0], red[1], green[0], green[1], blue[0], blue[1]]);
    let (_, _, frame, _) = b.display().unwrap();
    assert_eq!(px(&frame, 0, 0), 0x07e0, "col 34 maps to left edge under MX");
    assert_eq!(px(&frame, 1, 0), 0x001f);
    assert_eq!(frame.iter().filter(|&&p| p != 0).count(), 2, "col 33 is outside 34..206");

    // Clear BGR bit (RGB mode): R and B swap on the glass.
    send_cmd(&mut b, 3, 0x36, &[0x40]);
    let (_, _, frame_rgb, _) = b.display().unwrap();
    assert_eq!(px(&frame_rgb, 1, 0), 0xf800, "blue in GRAM swaps to red when BGR=0");
    assert_eq!(px(&frame_rgb, 0, 0), 0x07e0, "green is unchanged");

    // Restore BGR and enable ST7789 RAMCTRL little-endian pixel order (0xB0: 0x00, 0xE8).
    send_cmd(&mut b, 3, 0x36, &[0x48]);
    send_cmd(&mut b, 3, 0xb0, &[0x00, 0xe8]);
    write_window(&mut b, 3, 34, 1, 34, 1, &0xf800u16.to_le_bytes());
    let (_, _, frame_le, _) = b.display().unwrap();
    assert_eq!(px(&frame_le, 0, 1), 0xf800);

    // INVOFF (0x20) inverts the panel; INVON (0x21) restores true colors.
    let v_before = b.display_version();
    send_cmd(&mut b, 3, 0x20, &[]);
    assert!(b.display_version() > v_before);
    let (_, _, frame_inv, _) = b.display().unwrap();
    assert_eq!(px(&frame_inv, 0, 1), !0xf800);
    assert_eq!(px(&frame_inv, 171, 0), 0xffff);
    send_cmd(&mut b, 3, 0x21, &[]);
    assert_eq!(px(&b.display().unwrap().2, 0, 1), 0xf800);
}

#[test]
fn sleep_display_off_and_reset_retain_gram() {
    let mut b = WaveshareLcd147::new();
    init_panel(&mut b, 3, 0x48);
    write_window(&mut b, 3, 34, 0, 34, 0, &0xf800u16.to_be_bytes());
    assert_eq!(px(&b.display().unwrap().2, 0, 0), 0xf800);

    // Sleep blanks output and bumps version.
    let v = b.display_version();
    send_cmd(&mut b, 3, 0x10, &[]);
    assert!(b.display_version() > v);
    assert!(b.display().unwrap().2.iter().all(|&p| p == 0));
    send_cmd(&mut b, 3, 0x11, &[]);
    assert_eq!(px(&b.display().unwrap().2, 0, 0), 0xf800);

    // DISPOFF blanks output and DISPON restores it.
    let v = b.display_version();
    send_cmd(&mut b, 3, 0x28, &[]);
    assert!(b.display_version() > v);
    assert!(b.display().unwrap().2.iter().all(|&p| p == 0));
    send_cmd(&mut b, 3, 0x29, &[]);
    assert_eq!(px(&b.display().unwrap().2, 0, 0), 0xf800);

    // Hardware reset via LCD_RST (GPIO 39 active low) resets regs, ignores SPI, retains GRAM.
    let v = b.display_version();
    b.gpio_changes(&[(LCD_RST, false)]);
    assert!(b.display_version() > v);
    assert!(b.display().unwrap().2.iter().all(|&p| p == 0));
    assert_eq!(b.panel.resets, 1);
    let px_before = b.panel.pixels_written;
    write_window(&mut b, 3, 35, 0, 35, 0, &0x07e0u16.to_be_bytes());
    assert_eq!(b.panel.pixels_written, px_before, "commands ignored while RST is low");
    b.gpio_changes(&[(LCD_RST, true)]);
    assert_eq!(b.panel.gram[205], 0xf800, "GRAM retained across hardware reset");
    // Re-enable panel after reset and verify retained pixel shows up.
    init_panel(&mut b, 3, 0x48);
    assert_eq!(px(&b.display().unwrap().2, 0, 0), 0xf800);
}

#[test]
fn active_high_gpio_and_pwm_backlight() {
    let mut b = WaveshareLcd147::new();
    init_panel(&mut b, 3, 0x48);
    write_window(&mut b, 3, 34, 0, 34, 0, &0xffffu16.to_be_bytes());
    assert_eq!(px(&b.display().unwrap().2, 0, 0), 0xffff);

    // Active-high GPIO off -> black.
    b.gpio_changes(&[(LCD_BL, false)]);
    assert_eq!(b.light(), 0);
    assert_eq!(px(&b.display().unwrap().2, 0, 0), 0x0000);

    // PWM overrides GPIO even while GPIO latch is low.
    b.advance_inputs_with_clock(100, &|pin| (pin == LCD_BL).then_some((5000.0, 0)));
    assert_eq!(b.light(), 0);
    b.advance_inputs_with_clock(200, &|pin| (pin == LCD_BL).then_some((5000.0, 16384)));
    assert_eq!(b.light(), 16384);
    assert_eq!(px(&b.display().unwrap().2, 0, 0), (8 << 11) | (16 << 5) | 8);
    b.advance_inputs_with_clock(300, &|pin| (pin == LCD_BL).then_some((5000.0, 32768)));
    assert_eq!(b.light(), 32768);
    assert_eq!(px(&b.display().unwrap().2, 0, 0), (16 << 11) | (32 << 5) | 16);
    b.advance_inputs_with_clock(400, &|pin| (pin == LCD_BL).then_some((5000.0, 65535)));
    assert_eq!(px(&b.display().unwrap().2, 0, 0), 0xffff);

    // Detaching PWM falls back to GPIO level (still low -> off, then high -> full).
    b.advance_inputs_with_clock(500, &|_| None);
    assert_eq!(b.light(), 0);
    b.gpio_changes(&[(LCD_BL, true)]);
    assert_eq!(px(&b.display().unwrap().2, 0, 0), 0xffff);
}

#[test]
fn unrelated_spi_routes_and_bitbang_are_handled() {
    let mut b = WaveshareLcd147::new();
    init_panel(&mut b, 2, 0x48);
    let before = b.panel.pixels_written;
    let wrong_cs = SpiPins { sclk: 1 << LCD_SCLK, mosi: 1 << LCD_MOSI, miso: None, cs: 1 << 10 };
    b.gpio_changes(&[(LCD_DC, true)]);
    b.spi_transfer_pins(3, wrong_cs, &[0xaa, 0xbb, 0xcc, 0xdd], 0);
    b.spi_transfer_pins(2, SpiPins { sclk: 1 << 12, ..display_pins() }, &[0xaa, 0xbb], 0);
    assert_eq!(b.panel.pixels_written, before);

    // Software bit-banged pixel write on GPIOs 45/40/42/41.
    b.gpio_changes(&[(LCD_DC, false)]);
    bitbang_byte(&mut b, 0x2a);
    b.gpio_changes(&[(LCD_DC, true)]);
    for byte in [0, 34, 0, 34] { bitbang_byte(&mut b, byte); }
    b.gpio_changes(&[(LCD_DC, false)]);
    bitbang_byte(&mut b, 0x2b);
    b.gpio_changes(&[(LCD_DC, true)]);
    for byte in [0, 5, 0, 5] { bitbang_byte(&mut b, byte); }
    b.gpio_changes(&[(LCD_DC, false)]);
    bitbang_byte(&mut b, 0x2c);
    b.gpio_changes(&[(LCD_DC, true)]);
    bitbang_byte(&mut b, 0x07);
    bitbang_byte(&mut b, 0xe0);
    assert_eq!(px(&b.display().unwrap().2, 0, 5), 0x07e0);
}

#[test]
fn bus_spi3_dma_spi2_bitbang_and_ledc_pwm_end_to_end() {
    let mut m = esp32s3::machine([0; 6]);
    m.bus.board = Box::new(WaveshareLcd147::new());
    m.bus.attach_board_devices();
    let b = &mut m.bus;

    // Route control pins as outputs and backlight high.
    for pin in [LCD_DC, LCD_RST, LCD_BL] {
        b.write32(GPIO_ENABLE1_W1TS, 1 << (pin - 32)).unwrap();
    }
    bus_write_gpio_out1(b, LCD_RST, true);
    bus_write_gpio_out1(b, LCD_BL, true);

    // 1. Hardware SPI3 (host 3) init via matrix signals: CLK=66, D=68, CS0=71.
    bus_route_out(b, LCD_SCLK, 66);
    bus_route_out(b, LCD_MOSI, 68);
    bus_route_out(b, LCD_CS, 71);
    b.write32(SPI3_BASE + 0x20, 0x3e).unwrap(); // CS0 enabled
    bus_gpspi_tx(b, SPI3_BASE, false, &[0x11]);
    bus_gpspi_tx(b, SPI3_BASE, false, &[0x3a]);
    bus_gpspi_tx(b, SPI3_BASE, true, &[0x05]);
    bus_gpspi_tx(b, SPI3_BASE, false, &[0x36]);
    bus_gpspi_tx(b, SPI3_BASE, true, &[0x48]);
    bus_gpspi_tx(b, SPI3_BASE, false, &[0x21]);
    bus_gpspi_tx(b, SPI3_BASE, false, &[0x29]);
    bus_gpspi_tx(b, SPI3_BASE, false, &[0x2a]);
    bus_gpspi_tx(b, SPI3_BASE, true, &[0, 34, 0, 35]);
    bus_gpspi_tx(b, SPI3_BASE, false, &[0x2b]);
    bus_gpspi_tx(b, SPI3_BASE, true, &[0, 0, 0, 0]);
    bus_gpspi_tx(b, SPI3_BASE, false, &[0x2c]);

    // 2. SPI3 GDMA OUT (trigger 1) streams 2 pixels: red, white.
    bus_write_gpio_out1(b, LCD_DC, true);
    b.write32(DMA_DATA, u32::from_le_bytes([0xf8, 0x00, 0xff, 0xff])).unwrap();
    b.write32(FIRST_DESC, 4 | (4 << 12) | (1 << 30) | (1 << 31)).unwrap();
    b.write32(FIRST_DESC + 4, DMA_DATA).unwrap();
    b.write32(FIRST_DESC + 8, 0).unwrap();
    b.periph.gdma.out[0].peri_sel = 0;
    b.periph.gdma.out[1].peri_sel = 1;
    b.periph.gdma.out[1].desc = FIRST_DESC;
    b.periph.gdma.out[1].running = true;
    b.write32(SPI3_BASE + 0x30, 1 << 28).unwrap(); // DMA_TX_ENA
    b.write32(SPI3_BASE + 0x10, 1 << 27).unwrap(); // USR_MOSI
    b.write32(SPI3_BASE + 0x1c, 31).unwrap();
    b.write32(SPI3_BASE, 1 << 24).unwrap();
    assert_eq!(b.spi3_dma_fault, None);
    let (_, _, frame, _) = b.board.display().unwrap();
    assert_eq!(px(&frame, 0, 0), 0xf800);
    assert_eq!(px(&frame, 1, 0), 0xffff);

    // 3. Hardware SPI2 (host 2) routed to the same pins: CLK=101, D=103, CS0=110.
    bus_route_out(b, LCD_SCLK, 101);
    bus_route_out(b, LCD_MOSI, 103);
    bus_route_out(b, LCD_CS, 110);
    b.write32(SPI2_BASE + 0x20, 0x3e).unwrap();
    bus_gpspi_tx(b, SPI2_BASE, false, &[0x2a]);
    bus_gpspi_tx(b, SPI2_BASE, true, &[0, 36, 0, 36]);
    bus_gpspi_tx(b, SPI2_BASE, false, &[0x2c]);
    bus_gpspi_tx(b, SPI2_BASE, true, &[0x00, 0x1f]);
    assert_eq!(px(&b.board.display().unwrap().2, 2, 0), 0x001f);

    // 4. Software SPI via single-write GPIO_OUT1 (MOSI=45 + SCLK=40 rising together).
    for pin in [LCD_SCLK, LCD_MOSI, LCD_CS] {
        bus_route_out(b, pin, 256); // plain GPIO output
    }
    bus_write_gpio_out1(b, LCD_CS, false);
    bus_write_gpio_out1(b, LCD_SCLK, false);
    let bb = |b: &mut esp32s3::bus::SocBus, dc: bool, bytes: &[u8]| {
        bus_write_gpio_out1(b, LCD_DC, dc);
        for &byte in bytes {
            for i in 0..8 {
                let mosi = byte & (0x80 >> i) != 0;
                bus_write_gpio_out1(b, LCD_SCLK, false);
                let mut set = 1u32 << (LCD_SCLK - 32);
                let mut clr = 0u32;
                if mosi { set |= 1 << (LCD_MOSI - 32); } else { clr |= 1 << (LCD_MOSI - 32); }
                if clr != 0 { b.write32(GPIO_OUT1_W1TC, clr).unwrap(); }
                // Simultaneous MOSI + SCLK high in a single register write.
                b.write32(GPIO_OUT1_W1TS, set).unwrap();
            }
        }
    };
    bb(b, false, &[0x2a]);
    bb(b, true, &[0, 37, 0, 37]);
    bb(b, false, &[0x2c]);
    bb(b, true, &[0x07, 0xe0]);
    bus_write_gpio_out1(b, LCD_CS, true);
    assert_eq!(px(&b.board.display().unwrap().2, 3, 0), 0x07e0);

    // 5. Real LEDC channel 0 routed to GPIO 48 (signal 73) drives active-high PWM brightness.
    b.periph.write32(SYSTEM_PERIP_CLK_EN0, 1 << 11);
    b.periph.write32(LEDC_BASE + 0xd0, 3); // APB clock
    b.periph.write32(LEDC_BASE + 0xa0, 8 | (256 << 4) | (1 << 25)); // timer 0: 8-bit
    b.periph.write32(LEDC_BASE + 0x08, 128 << 4); // ~50% duty (128/256)
    b.periph.write32(LEDC_BASE + 0x0c, 1 << 31); // PARA_UP
    b.periph.write32(LEDC_BASE, 4 | (1 << 4)); // SIG_OUT_EN | DUTY_START
    bus_route_out(b, LCD_BL, 73);
    // Advance past the timer wrap so LEDC loads the pending duty, then let the bus observe it.
    b.tick(20_000);
    b.flush_ticks();
    b.tick(20_000);
    b.flush_ticks();
    assert_eq!(px(&b.board.display().unwrap().2, 1, 0), (16 << 11) | (32 << 5) | 16);
    assert!(b.board.report().contains("waveshare-s3-lcd147:"));
}

fn grb_bits(rgb: [u8; 3]) -> Vec<bool> {
    let bytes = [rgb[1], rgb[0], rgb[2]]; // GRB on the wire, MSB first
    bytes.iter().flat_map(|&v| (0..8).map(move |i| v & (0x80 >> i) != 0)).collect()
}

#[test]
fn ws2812_grb_colors_brightness_filtering_and_latch_timing() {
    let mut b = WaveshareLcd147::new();
    assert_eq!(b.leds(), Some((&[[0, 0, 0]][..], 0)));
    assert_eq!(RGB_DATA, 38);

    let mut expected_updates = 0u64;
    for rgb in [
        [255, 0, 0],   // red
        [0, 255, 0],   // green
        [0, 0, 255],   // blue
        [0, 255, 255], // cyan
        [255, 0, 255], // magenta
        [255, 255, 0], // yellow
        [255, 255, 255],
        [1, 0, 0],
        [16, 32, 64],
        [128, 64, 32],
        [0, 0, 0],
    ] {
        let mut frame = grb_bits(rgb);
        frame.push(false); // trailing RMT reset low symbol ignored by 24-bit grouping
        b.rmt_frame(RGB_DATA, &frame);
        expected_updates += 1;
        assert_eq!(b.leds(), Some((&[rgb][..], expected_updates)));
    }

    // Wrong pin, incomplete frame, and extra LED bits past LED 0.
    b.rmt_frame(RGB_DATA - 1, &grb_bits([11, 22, 33]));
    assert_eq!(b.leds(), Some((&[[0, 0, 0]][..], expected_updates)));
    b.rmt_frame(RGB_DATA, &grb_bits([44, 55, 66])[..23]);
    assert_eq!(b.leds(), Some((&[[0, 0, 0]][..], expected_updates)));
    let mut two_leds = grb_bits([10, 20, 30]);
    two_leds.extend(grb_bits([90, 80, 70]));
    b.rmt_frame(RGB_DATA, &two_leds);
    expected_updates += 1;
    assert_eq!(b.leds(), Some((&[[10, 20, 30]][..], expected_updates)));

    // Latch timing via upstream Ws2812Chain GPIO decoder at S3 CPU clock (240 MHz).
    let hz = esp32s3::periph::CPU_HZ as u32;
    let mut chain = Ws2812Chain::new(1).with_gpio_clock(hz);
    let cyc = |ns: u64| ns * u64::from(hz) / 1_000_000_000;
    let mut t = 0u64;
    for bit in grb_bits([0xaa, 0x55, 0x0f]) {
        chain.gpio_drive(t, true, true);
        t += cyc(if bit { 900 } else { 300 });
        chain.gpio_drive(t, true, false);
        t += cyc(if bit { 300 } else { 900 });
    }
    let latch = chain.gpio_deadline().unwrap();
    chain.advance_gpio(latch - 1);
    assert_eq!(chain.updates, 0, "must not latch before 50 us reset low");
    chain.advance_gpio(latch);
    assert_eq!((chain.leds[0], chain.updates), ([0xaa, 0x55, 0x0f], 1));

    // LCD_RST (GPIO 39) resets only the ST7789 panel, not the WS2812 LED.
    b.gpio_changes(&[(LCD_RST, false), (LCD_RST, true)]);
    assert_eq!(b.leds(), Some((&[[10, 20, 30]][..], expected_updates)));
}

#[test]
fn bus_rmt_drives_gpio38_and_filters_other_pins() {
    const RMT_BASE: u32 = 0x6001_6000;
    const SYSTEM_PERIP_CLK_EN0: u32 = 0x600c_0018;
    let mut m = esp32s3::machine([0; 6]);
    m.bus.board = Box::new(WaveshareLcd147::new());
    m.bus.attach_board_devices();
    let b = &mut m.bus;
    b.periph.write32(SYSTEM_PERIP_CLK_EN0, 1 << 9); // RMT clock gate

    let write_frame = |b: &mut esp32s3::bus::SocBus, ch: u32, pin: u8, rgb: [u8; 3]| {
        b.write32(IO_MUX_BASE + u32::from(pin) * 4, 1 << 12).unwrap();
        b.write32(GPIO_ENABLE1_W1TS, 1 << (pin - 32)).unwrap();
        b.write32(GPIO_FUNC_OUT_SEL_BASE + u32::from(pin) * 4, esp32s3::bus::RMT_SIG_OUT0 + ch).unwrap();
        let mem = RMT_BASE + 0x800 + ch * 48 * 4;
        for (i, bit) in grb_bits(rgb).into_iter().enumerate() {
            // 10 MHz (APB 80 MHz / 8): 1 = 0.9us H / 0.3us L, 0 = 0.3us H / 0.9us L.
            let sym = if bit { 0x8000 | 9 | (3 << 16) } else { 0x8000 | 3 | (9 << 16) };
            b.write32(mem + (i as u32) * 4, sym).unwrap();
        }
        b.write32(mem + 24 * 4, 500).unwrap(); // 50 us low reset + end marker (d1 = 0)
        b.write32(RMT_BASE + 0x20 + ch * 4, (1 << 16) | (8 << 8) | 1).unwrap(); // 1 block, div=8, TX_START
        for _ in 0..20 {
            b.tick(10_000);
            b.flush_ticks();
        }
    };

    // Wrong pin (GPIO 37 on CH1) does not affect LED 0.
    write_frame(b, 1, 37, [200, 100, 50]);
    assert_eq!(b.board.leds(), Some((&[[0, 0, 0]][..], 0)));

    // GPIO 38 on CH0 delivers GRB MSB-first to LED 0.
    write_frame(b, 0, RGB_DATA, [0x12, 0xab, 0xef]);
    assert_eq!(b.board.leds(), Some((&[[0x12, 0xab, 0xef]][..], 1)));
    assert!(b.board.report().contains("led [18, 171, 239] (1 updates)"), "{}", b.board.report());
}

#[test]
fn boot_button_strap_sampling_reset_and_power_cycle() {
    // Existing boards keep default straps untouched.
    let mut other = esp32s3::machine([0; 6]);
    other.bus.attach_board_devices();
    assert_eq!(other.bus.periph.gpio.strap, 0x0f);
    assert_eq!(other.bus.board.boot_button(), None);

    let mut m = esp32s3::machine([0; 6]);
    m.bus.board = Box::new(WaveshareLcd147::new());
    m.bus.attach_board_devices();
    assert_eq!(m.bus.board.named_pin("boot"), Some(BOOT));
    assert_eq!(m.bus.board.named_pin("btn"), Some(BOOT));
    assert_eq!(m.bus.board.named_pin("btn1"), Some(BOOT));
    assert_eq!(m.bus.board.boot_button(), Some((BOOT, false)));
    assert_eq!(m.bus.board.input_levels(), [(BOOT, true)]);
    assert_eq!(m.bus.periph.gpio.strap, 0x0b, "released BOOT=1, GPIO46=0 -> SPI_FAST_FLASH_BOOT");
    assert_ne!(m.bus.periph.gpio.input & (1 << BOOT), 0);

    // Draw a pixel, turn backlight on, and latch an LED color.
    let pins = display_pins();
    m.bus.board.gpio_changes(&[(LCD_BL, true)]);
    m.bus.board.gpio_changes(&[(LCD_DC, false)]);
    m.bus.board.spi_transfer_pins(3, pins, &[0x11], 0);
    m.bus.board.spi_transfer_pins(3, pins, &[0x29], 0);
    m.bus.board.spi_transfer_pins(3, pins, &[0x2a], 0);
    m.bus.board.gpio_changes(&[(LCD_DC, true)]);
    m.bus.board.spi_transfer_pins(3, pins, &[0, 34, 0, 34], 0);
    m.bus.board.gpio_changes(&[(LCD_DC, false)]);
    m.bus.board.spi_transfer_pins(3, pins, &[0x2c], 0);
    m.bus.board.gpio_changes(&[(LCD_DC, true)]);
    m.bus.board.spi_transfer_pins(3, pins, &[0xf8, 0x00], 0);
    m.bus.board.rmt_frame(RGB_DATA, &grb_bits([40, 80, 120]));

    // Runtime BOOT press changes GPIO0 immediately without altering latched straps.
    m.bus.tick(1000);
    m.bus.flush_ticks();
    m.bus.gpio_set_input(BOOT, false);
    assert_eq!(m.bus.board.boot_button(), Some((BOOT, true)));
    assert_eq!(m.bus.periph.gpio.input & (1 << BOOT), 0);
    assert_eq!(m.bus.periph.gpio.strap, 0x0b);

    // Software reset while BOOT is held preserves latched straps, GRAM, and WS2812 color,
    // while releasing MCU-driven backlight output.
    m.bus.request_reset(esp_periph::RST_SW_CPU);
    assert_eq!(m.reboot(), esp_periph::RST_SW_CPU);
    assert_eq!(m.bus.periph.gpio.strap, 0x0b, "SW reset must not resample BOOT");
    assert_eq!(m.bus.periph.gpio.input & (1 << BOOT), 0, "held BOOT stays low across reset");
    assert_eq!(m.bus.board.leds(), Some((&[[40, 80, 120]][..], 1)));
    assert_eq!(m.bus.board.gram().unwrap().0[34], 0xf800);
    assert!(m.bus.board.display().unwrap().2.iter().all(|&p| p == 0), "MCU released backlight");

    // Hardware EN reset latches held BOOT at reset edge, even if released before reboot completes.
    m.bus.request_reset(esp_periph::RST_POWERON);
    assert_eq!(m.bus.periph.gpio.strap, 0x03, "held BOOT=0, GPIO46=0 -> DOWNLOAD(USB/UART0)");
    m.bus.gpio_release_input(BOOT);
    assert_eq!(m.bus.board.boot_button(), Some((BOOT, false)));
    assert_eq!(m.reboot(), esp_periph::RST_POWERON);
    assert_eq!(m.bus.periph.gpio.strap, 0x03, "edge-latched strap kept across reset completion");
    assert_ne!(m.bus.periph.gpio.input & (1 << BOOT), 0, "released BOOT reads high");
    assert_eq!(m.bus.board.leds(), Some((&[[40, 80, 120]][..], 1)), "powered EN reset retains LED");

    // Hardware EN reset with BOOT released returns to SPI_FAST_FLASH_BOOT.
    m.bus.request_reset(esp_periph::RST_POWERON);
    assert_eq!(m.reboot(), esp_periph::RST_POWERON);
    assert_eq!(m.bus.periph.gpio.strap, 0x0b);

    // Explicit strap override wins until host drives BOOT again.
    m.bus.set_strap(0x0f);
    m.bus.request_reset(esp_periph::RST_POWERON);
    assert_eq!(m.reboot(), esp_periph::RST_POWERON);
    assert_eq!(m.bus.periph.gpio.strap, 0x0f);
    m.bus.gpio_set_input(BOOT, false);
    m.bus.request_reset(esp_periph::RST_POWERON);
    assert_eq!(m.bus.periph.gpio.strap, 0x03);

    // Complete power cycle constructs fresh board state: LED off, GRAM zero, BOOT released.
    let mut cold = esp32s3::machine([0; 6]);
    cold.bus.board = Box::new(WaveshareLcd147::new());
    cold.bus.attach_board_devices();
    assert_eq!(cold.bus.board.leds(), Some((&[[0, 0, 0]][..], 0)));
    assert_eq!(cold.bus.board.gram().unwrap().0[34], 0);
    assert_eq!(cold.bus.board.boot_button(), Some((BOOT, false)));
    assert_eq!(cold.bus.periph.gpio.strap, 0x0b);
}
