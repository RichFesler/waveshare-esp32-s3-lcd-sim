// SPDX-License-Identifier: MIT
//! Exclusive per-instance persistent flash snapshots and offline maintenance for ESP32-S3.
//!
//! Adapted from the LilyGO T-Dongle-S3 M6.2 store design (`cli/src/storage.rs`) and paired
//! with upstream `esp32sim`'s existing `interrupt` handler and `esp_soc::flash::guest_image`
//! helper so `--flash-file` and volatile runs remain unchanged.
//!
//! Snapshot format (`<store>/<instance>/flash.wsf`):
//!   - Bytes `0..8`: magic header `b"WS3F0001"` (distinct from LilyGO `LGS3F001` so images
//!     from different board families cannot be silently cross-loaded).
//!   - Bytes `8..12`: IEEE CRC-32 (little-endian) over the raw flash payload. Detects
//!     accidental truncation or bit flips, not deliberate tampering.
//!   - Bytes `12..`: exact raw flash image matching the configured flash size.
//!
//! Factory reset contract (`--factory-reset`, offline only):
//!   Validates the complete standard ESP partition table (`0x8000..0x8c00`) before erasing
//!   any bytes, then fills only data/NVS partitions (`type=1, subtype=2`) with `0xff`.
//!   Bootloader, partition table, application/OTA slots, `otadata`, `phy_init`, `nvs_keys`,
//!   and filesystem partitions survive.
//!
//! Crash recovery contract and limitations:
//!   - Guaranteed: snapshots are written to `flash.wsf.tmp` with mode `0600`, fsynced,
//!     atomically renamed over `flash.wsf`, and followed by a directory fsync on Unix. A crash
//!     mid-write leaves the prior complete `flash.wsf` intact; the next lock holder discards
//!     `flash.wsf.tmp`. The OS releases `flash.lock` automatically on exit or `SIGKILL`.
//!   - Limitation (abrupt termination): guest flash writes are held in memory during a run
//!     and flushed only on exit or handled `SIGINT`/`SIGTERM`. `SIGKILL` or host power loss
//!     loses writes made since the last saved snapshot.
//!   - Limitation (integrity): CRC-32 catches accidental corruption or truncation, not
//!     deliberate modification.

use super::Opts;
use esp_soc::flash::ERASED;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};

/// Magic prefix identifying Waveshare ESP32-S3 persistent flash snapshots (v1).
pub(super) const MAGIC: &[u8; 8] = b"WS3F0001";
const HEADER_LEN: usize = 12;

/// CLI flags configuring the per-instance persistent store.
#[derive(Default)]
pub struct Options {
    pub root: Option<PathBuf>,
    pub instance: Option<String>,
    pub factory_reset: bool,
    pub erase_flash: bool,
}

impl Options {
    pub fn enabled(&self) -> bool {
        self.root.is_some() || self.instance.is_some() || self.factory_reset || self.erase_flash
    }
}

fn invalid(reason: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason)
}

/// Holds an exclusive OS lock on `<store>/<instance>/flash.lock`.
///
/// Locking a separate stable inode keeps the lock valid across atomic renames that replace
/// `flash.wsf`, and lets the kernel release it cleanly on process exit or `SIGKILL`.
struct Store {
    dir: PathBuf,
    _lock: File,
}

// IEEE CRC-32 catches accidental corruption or torn writes; it is not a MAC.
fn crc32(bytes: &[u8]) -> u32 {
    let table: [u32; 256] = std::array::from_fn(|i| {
        let mut v = i as u32;
        for _ in 0..8 {
            v = (v >> 1) ^ if v & 1 == 0 { 0 } else { 0xedb88320 };
        }
        v
    });
    !bytes
        .iter()
        .fold(!0u32, |v, b| table[((v as u8) ^ b) as usize] ^ (v >> 8))
}

// RFC 1321 MD5 used solely to verify ESP-IDF partition-table integrity rows (`0xeb 0xeb`).
// Not used for cryptographic security.
fn md5(data: &[u8]) -> [u8; 16] {
    const SHIFTS: [u32; 64] = [
        7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
        5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
        4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
        6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
    ];
    let mut msg = data.to_vec();
    let bit_len = (data.len() as u64).wrapping_mul(8);
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_le_bytes());

    let (mut a0, mut b0, mut c0, mut d0): (u32, u32, u32, u32) =
        (0x6745_2301, 0xefcd_ab89, 0x98ba_dcfe, 0x1032_5476);
    for chunk in msg.chunks_exact(64) {
        let m: [u32; 16] = std::array::from_fn(|i| {
            u32::from_le_bytes(chunk[4 * i..4 * i + 4].try_into().unwrap())
        });
        let (mut a, mut b, mut c, mut d) = (a0, b0, c0, d0);
        for i in 0..64 {
            let (f, g) = match i {
                0..=15 => ((b & c) | (!b & d), i),
                16..=31 => ((d & b) | (!d & c), (5 * i + 1) % 16),
                32..=47 => (b ^ c ^ d, (3 * i + 5) % 16),
                _ => (c ^ (b | !d), (7 * i) % 16),
            };
            let k = (((i as f64) + 1.0).sin().abs() * 4_294_967_296.0) as u32;
            let f = f.wrapping_add(a).wrapping_add(k).wrapping_add(m[g]);
            a = d;
            d = c;
            c = b;
            b = b.wrapping_add(f.rotate_left(SHIFTS[i]));
        }
        a0 = a0.wrapping_add(a);
        b0 = b0.wrapping_add(b);
        c0 = c0.wrapping_add(c);
        d0 = d0.wrapping_add(d);
    }
    let mut out = [0u8; 16];
    out[0..4].copy_from_slice(&a0.to_le_bytes());
    out[4..8].copy_from_slice(&b0.to_le_bytes());
    out[8..12].copy_from_slice(&c0.to_le_bytes());
    out[12..16].copy_from_slice(&d0.to_le_bytes());
    out
}

fn open_private_new(path: &Path) -> io::Result<File> {
    let mut opts = OpenOptions::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    opts.write(true).create_new(true).open(path)
}

fn open_private_lock(path: &Path) -> io::Result<File> {
    let mut opts = OpenOptions::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    opts.write(true).create(true).truncate(false).open(path)
}

fn validate_instance_name(name: &str) -> io::Result<()> {
    if name.is_empty()
        || name.len() > 64
        || !name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_'))
    {
        return Err(invalid(
            "use 1-64 ASCII letters, digits, underscores or hyphens for --instance",
        ));
    }
    Ok(())
}

impl Store {
    fn open(root: &Path, name: &str) -> io::Result<Self> {
        validate_instance_name(name)?;
        // Refuse a symlinked store root so snapshots cannot be redirected outside the chosen path.
        if let Ok(meta) = root.symlink_metadata() {
            if !meta.is_dir() {
                return Err(invalid("--flash-store must be a real directory, not a symlink or file"));
            }
        }
        let dir = root.join(name);
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.recursive(true).create(&dir)?;
        let dir_meta = dir.symlink_metadata()?;
        if !dir_meta.is_dir() {
            return Err(invalid("instance path must be a real directory"));
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            if dir_meta.mode() & 0o077 != 0 {
                return Err(invalid("instance directory must be private (chmod 700)"));
            }
        }

        let lock_path = dir.join("flash.lock");
        if let Ok(meta) = lock_path.symlink_metadata() {
            if !meta.is_file() {
                return Err(invalid("lock path must be a regular file"));
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::MetadataExt;
                if meta.mode() & 0o077 != 0 || meta.nlink() != 1 {
                    return Err(invalid("lock file must be private (chmod 600) with one link"));
                }
            }
        }
        let lock = open_private_lock(&lock_path)?;
        lock.try_lock()
            .map_err(|e| io::Error::other(format!("instance '{name}' is already locked: {e}")))?;
        Ok(Self { dir, _lock: lock })
    }

    fn snapshot_path(&self) -> PathBuf {
        self.dir.join("flash.wsf")
    }

    fn tmp_path(&self) -> PathBuf {
        self.dir.join("flash.wsf.tmp")
    }

    /// Load a validated snapshot into `flash`. Returns `Ok(false)` when no snapshot exists yet.
    fn load(&self, flash: &mut [u8]) -> io::Result<bool> {
        let path = self.snapshot_path();
        let meta = match path.symlink_metadata() {
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(false),
            other => other?,
        };
        if !meta.is_file() || meta.len() != flash.len() as u64 + HEADER_LEN as u64 {
            return Err(invalid("invalid snapshot file or flash capacity mismatch"));
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            if meta.mode() & 0o077 != 0 || meta.nlink() != 1 {
                return Err(invalid("snapshot must be private (chmod 600) with one link"));
            }
        }
        let mut input = File::open(path)?;
        let mut header = [0u8; HEADER_LEN];
        input.read_exact(&mut header)?;
        input.read_exact(flash)?;
        if &header[..8] != MAGIC || header[8..] != crc32(flash).to_le_bytes() {
            return Err(invalid("snapshot version or checksum mismatch"));
        }
        Ok(true)
    }

    /// Atomically replace `flash.wsf` via `flash.wsf.tmp`, fsyncing file and directory.
    fn save(&self, flash: &[u8]) -> io::Result<()> {
        let tmp = self.tmp_path();
        // Only the lock holder may clear a stale staging file left by a crashed run.
        if let Err(e) = fs::remove_file(&tmp) {
            if e.kind() != io::ErrorKind::NotFound {
                return Err(e);
            }
        }
        let mut out = open_private_new(&tmp)?;
        out.write_all(MAGIC)?;
        out.write_all(&crc32(flash).to_le_bytes())?;
        out.write_all(flash)?;
        out.sync_all()?;
        drop(out);
        fs::rename(&tmp, self.snapshot_path())?;
        #[cfg(unix)]
        File::open(&self.dir)?.sync_all()?;
        Ok(())
    }
}

/// Validate the full ESP partition table (`0x8000..0x8c00`) and erase only NVS partitions
/// (type `1` = data, subtype `2` = NVS). All other partitions are left untouched.
fn factory_reset(flash: &mut [u8]) -> io::Result<()> {
    let table = flash
        .get(0x8000..0x8c00)
        .ok_or_else(|| invalid("missing partition table"))?;
    let mut partitions = Vec::new();
    let mut end_marker = false;
    for (idx, entry) in table.chunks_exact(32).enumerate() {
        if entry == [0xff; 32] {
            end_marker = true;
            break;
        }
        // ESP-IDF appends an MD5 record (`0xeb 0xeb` + 14 `0xff` bytes + 16-byte digest)
        // hashing all preceding entries in the partition table.
        if entry[..2] == [0xeb, 0xeb] {
            if entry[2..16] != [0xff; 14] {
                return Err(invalid("malformed partition table MD5 record"));
            }
            if md5(&table[..idx * 32]) != entry[16..32] {
                return Err(invalid("partition table MD5 mismatch"));
            }
            end_marker = true;
            break;
        }
        let start = u32::from_le_bytes(entry[4..8].try_into().unwrap()) as usize;
        let size = u32::from_le_bytes(entry[8..12].try_into().unwrap()) as usize;
        let end = start
            .checked_add(size)
            .ok_or_else(|| invalid("partition offset overflow"))?;
        if entry[..2] != [0xaa, 0x50]
            || start < 0x9000
            || size == 0
            || (start | size) & 4095 != 0
            || end > flash.len()
        {
            return Err(invalid("invalid partition entry"));
        }
        partitions.push((start, end, entry[2..4] == [1, 2]));
    }
    partitions.sort_unstable();
    if !end_marker
        || partitions.windows(2).any(|p| p[0].1 > p[1].0)
        || !partitions.iter().any(|p| p.2)
    {
        return Err(invalid(
            "unterminated, overlapping or missing NVS partition layout",
        ));
    }
    for (start, end, is_nvs) in partitions {
        if is_nvs {
            flash[start..end].fill(ERASED);
        }
    }
    Ok(())
}

/// Resolve `path` to an absolute canonical path even when trailing components do not exist yet.
///
/// Walks up to the deepest existing ancestor so symlinks (such as `/var -> /private/var` or
/// aliased web/store directories) and dangling symlinks are expanded before comparing path
/// prefixes. A recursion cap rejects symlink cycles cleanly.
fn canonicalize_lossy(path: &Path, depth: u8) -> io::Result<PathBuf> {
    if depth > 16 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("symlink loop while resolving {}", path.display()),
        ));
    }
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()?.join(path)
    };
    let mut existing = abs.as_path();
    let mut tail: Vec<std::path::Component<'_>> = Vec::new();
    let mut base = loop {
        match fs::canonicalize(existing) {
            Ok(c) => break c,
            Err(_) if existing.symlink_metadata().is_ok_and(|m| m.file_type().is_symlink()) => {
                // Dangling symlink: resolve its parent and follow the link target so a
                // not-yet-created file aliased into --web-dir is still rejected.
                let target = fs::read_link(existing)?;
                let parent = match existing.parent() {
                    Some(p) if !p.as_os_str().is_empty() => canonicalize_lossy(p, depth + 1)?,
                    _ => PathBuf::from("/"),
                };
                let next = if target.is_absolute() {
                    target
                } else {
                    parent.join(target)
                };
                let mut full = canonicalize_lossy(&next, depth + 1)?;
                for comp in tail.into_iter().rev() {
                    push_component(&mut full, comp);
                }
                return Ok(full);
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                let Some(comp) = existing.components().next_back() else {
                    return Err(e);
                };
                let Some(parent) = existing.parent() else {
                    return Err(e);
                };
                tail.push(comp);
                existing = if parent.as_os_str().is_empty() {
                    Path::new(".")
                } else {
                    parent
                };
            }
            Err(e) => return Err(e),
        }
    };
    for comp in tail.into_iter().rev() {
        push_component(&mut base, comp);
    }
    Ok(base)
}

fn push_component(base: &mut PathBuf, comp: std::path::Component<'_>) {
    match comp {
        std::path::Component::Normal(s) => base.push(s),
        std::path::Component::CurDir => {}
        std::path::Component::ParentDir => {
            base.pop();
        }
        std::path::Component::RootDir | std::path::Component::Prefix(_) => {
            *base = PathBuf::from(comp.as_os_str());
        }
    }
}

/// Reject configurations where an active `--flash-file` resides inside `--web-dir` or
/// `--flash-store` overlaps `--web-dir` in either direction.
///
/// Component-wise `Path::starts_with` avoids false positives on sibling names such as
/// `web/` and `web-store/`.
pub(super) fn check_web_isolation(
    web_dir: &Path,
    flash_file: Option<&Path>,
    flash_store: Option<&Path>,
) -> Result<(), String> {
    let web = canonicalize_lossy(web_dir, 0)
        .map_err(|e| format!("cannot resolve --web-dir {}: {e}", web_dir.display()))?;
    if let Some(file) = flash_file {
        let resolved = canonicalize_lossy(file, 0)
            .map_err(|e| format!("cannot resolve --flash-file {}: {e}", file.display()))?;
        if resolved.starts_with(&web) {
            return Err(format!(
                "--flash-file ({}) must not reside inside --web-dir ({})",
                file.display(),
                web_dir.display()
            ));
        }
    }
    if let Some(store) = flash_store {
        let resolved = canonicalize_lossy(store, 0)
            .map_err(|e| format!("cannot resolve --flash-store {}: {e}", store.display()))?;
        if resolved.starts_with(&web) || web.starts_with(&resolved) {
            return Err(format!(
                "--flash-store ({}) must not overlap --web-dir ({})",
                store.display(),
                web_dir.display()
            ));
        }
    }
    Ok(())
}

/// Entry point when any `--flash-store` / `--instance` / `--factory-reset` / `--erase-flash`
/// flag is supplied. Uses upstream `run_with_save()` so signal handling and reports are shared.
pub(super) fn run(mut o: Opts) {
    let result = run_inner(&mut o);
    if let Err(e) = result {
        super::usage_error(&format!("flash store: {e}"));
    }
}

fn run_inner(o: &mut Opts) -> io::Result<()> {
    let (Some(root), Some(name)) = (o.storage.root.clone(), o.storage.instance.clone()) else {
        return Err(invalid("supply both --flash-store DIR and --instance NAME"));
    };
    if o.flash_file.is_some() {
        return Err(invalid("do not combine --flash-store with --flash-file"));
    }
    if !matches!(o.chip.as_str(), "s3" | "esp32s3")
        || o.cooja
        || o.coproc.is_some()
    {
        return Err(invalid("persistent flash store currently supports a single ESP32-S3 profile"));
    }
    if !matches!(o.flash_mb, None | Some(1 | 2 | 4 | 8 | 16)) {
        return Err(invalid("supported persistent S3 capacities: 1, 2, 4, 8, or 16 MiB"));
    }
    let maintenance = o.storage.factory_reset || o.storage.erase_flash;
    let has_seeds = o.flash_image.is_some()
        || o.bootloader.is_some()
        || o.ptable.is_some()
        || o.app.is_some()
        || !o.flash_at.is_empty();
    if maintenance && (has_seeds || (o.storage.factory_reset && o.storage.erase_flash)) {
        return Err(invalid(
            "choose exactly one offline maintenance operation (--factory-reset or --erase-flash), without firmware inputs",
        ));
    }

    let store = Store::open(&root, &name)?;
    let mut m = super::setup_s3(o);
    let flash_len = m.flash_len();
    let mut image = vec![ERASED; flash_len];
    let exists = store.load(&mut image)?;

    if maintenance {
        if !exists {
            return Err(invalid("no saved snapshot for this instance"));
        }
        if o.storage.factory_reset {
            factory_reset(&mut image)?;
            store.save(&image)?;
            eprintln!("[flash] factory reset complete for instance '{name}' (NVS erased; firmware and other partitions preserved)");
        } else {
            image.fill(ERASED);
            store.save(&image)?;
            eprintln!("[flash] complete flash erase complete for instance '{name}' ({flash_len} bytes set to 0xff)");
        }
        return Ok(());
    }

    if exists && !image.iter().all(|&b| b == ERASED) {
        if let Err(e) = esp_soc::load::check_flash_image::<esp32s3::S3>(&image) {
            return Err(invalid(&e));
        }
        m.write_flash(0, &image)
            .map_err(|e| invalid(&format!("cannot load flash snapshot: {e}")))?;
        if has_seeds {
            eprintln!("[flash] resuming instance '{name}' ({flash_len} bytes), ignoring seed images");
        } else {
            eprintln!("[flash] resuming instance '{name}' ({flash_len} bytes)");
        }
        // Clear seed inputs so prepare() does not overwrite guest-modified firmware/NVS.
        o.flash_image = None;
        o.bootloader = None;
        o.ptable = None;
        o.app = None;
        o.flash_at.clear();
    } else if exists {
        eprintln!("[flash] instance '{name}' snapshot is blank (erased); seeding from CLI inputs");
    } else {
        eprintln!("[flash] creating new instance '{name}' ({flash_len} bytes)");
    }

    let save = |bytes: &[u8]| {
        store.save(bytes).map_err(|e| e.to_string())?;
        eprintln!("[flash] saved {} bytes to {}", bytes.len(), store.snapshot_path().display());
        Ok(())
    };
    super::run_with_save(m, o, Some(&save));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_root(tag: &str) -> PathBuf {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = std::env::temp_dir().join(format!("ws3-store-{tag}-{}-{nanos}", std::process::id()));
        fs::create_dir(&root).unwrap();
        root
    }

    #[test]
    fn reset_validates_before_erasing_only_nvs() {
        let mut data = vec![ERASED; 0x10000];
        data[0x9000..].fill(0x2a);
        // Bootloader + partition entries: NVS(2), nvs_keys(4), NVS(2), spiffs(0x82).
        for (i, kind) in [[1, 2], [1, 4], [1, 2], [1, 0x82]].iter().enumerate() {
            let off = 0x8000 + 32 * i;
            data[off..off + 2].copy_from_slice(&[0xaa, 0x50]);
            data[off + 2..off + 4].copy_from_slice(kind);
            data[off + 4..off + 8].copy_from_slice(&(0x9000 + 4096 * i as u32).to_le_bytes());
            data[off + 8..off + 12].copy_from_slice(&4096u32.to_le_bytes());
        }
        // Invalid offsets/overlaps/alignment must fail without modifying any bytes.
        for bad in [0, 0x8000, 0xb000, 0xc001, 0x10000, u32::MAX] {
            let mut broken = data.clone();
            broken[0x8064..0x8068].copy_from_slice(&bad.to_le_bytes());
            let before = broken.clone();
            assert!(factory_reset(&mut broken).is_err(), "bad offset {bad:#x}");
            assert_eq!(broken, before);
        }
        // Missing NVS partition must also fail without erasing anything.
        let mut no_nvs = data.clone();
        no_nvs[0x8003] = 0x82;
        no_nvs[0x8043] = 0x82;
        let before = no_nvs.clone();
        assert!(factory_reset(&mut no_nvs).is_err());
        assert_eq!(no_nvs, before);

        let mut expected = data.clone();
        expected[0x9000..0xa000].fill(ERASED);
        expected[0xb000..0xc000].fill(ERASED);
        factory_reset(&mut data).unwrap();
        assert_eq!(data, expected);
    }

    #[test]
    fn md5_matches_rfc1321_and_factory_reset_verifies_md5_record() {
        let hex = |b: [u8; 16]| b.iter().map(|x| format!("{x:02x}")).collect::<String>();
        assert_eq!(hex(md5(b"")), "d41d8cd98f00b204e9800998ecf8427e");
        assert_eq!(hex(md5(b"abc")), "900150983cd24fb0d6963f7d28e17f72");

        let mut data = vec![ERASED; 0x10000];
        data[0x9000..].fill(0x5a);
        let entry_off = 0x8000;
        data[entry_off..entry_off + 2].copy_from_slice(&[0xaa, 0x50]);
        data[entry_off + 2..entry_off + 4].copy_from_slice(&[1, 2]);
        data[entry_off + 4..entry_off + 8].copy_from_slice(&0x9000u32.to_le_bytes());
        data[entry_off + 8..entry_off + 12].copy_from_slice(&0x4000u32.to_le_bytes());
        let md5_off = 0x8020;
        data[md5_off..md5_off + 2].copy_from_slice(&[0xeb, 0xeb]);
        data[md5_off + 2..md5_off + 16].fill(0xff);
        let digest = md5(&data[0x8000..0x8020]);
        data[md5_off + 16..md5_off + 32].copy_from_slice(&digest);

        // Corrupted MD5 digest must fail without modifying any flash bytes.
        let mut bad_md5 = data.clone();
        bad_md5[md5_off + 16] ^= 0x01;
        let before = bad_md5.clone();
        assert!(factory_reset(&mut bad_md5).is_err());
        assert_eq!(bad_md5, before);

        // Malformed MD5 marker prefix must fail without modifying any flash bytes.
        let mut bad_marker = data.clone();
        bad_marker[md5_off + 2] = 0x00;
        let before = bad_marker.clone();
        assert!(factory_reset(&mut bad_marker).is_err());
        assert_eq!(bad_marker, before);

        // Corrupted partition entry (even if still aligned/valid) fails MD5 check.
        let mut bad_entry = data.clone();
        bad_entry[entry_off + 12] = b'X';
        let before = bad_entry.clone();
        assert!(factory_reset(&mut bad_entry).is_err());
        assert_eq!(bad_entry, before);

        // Valid MD5 record allows erasing only NVS.
        let mut expected = data.clone();
        expected[0x9000..0xd000].fill(ERASED);
        factory_reset(&mut data).unwrap();
        assert_eq!(data, expected);
    }

    #[test]
    fn interrupted_replacement_retains_last_complete_snapshot() {
        let root = temp_root("interrupted");
        let store = Store::open(&root, "one").unwrap();
        store.save(b"saved").unwrap();

        // Simulate a failed staging step (cannot unlink a directory at flash.wsf.tmp).
        let tmp = store.tmp_path();
        fs::create_dir(&tmp).unwrap();
        assert!(store.save(b"other").is_err());
        fs::remove_dir(&tmp).unwrap();

        // Partial staging file left by a crash is ignored on load and cleared on next save.
        fs::write(&tmp, b"partial").unwrap();
        let mut buf = [0u8; 5];
        assert!(store.load(&mut buf).unwrap());
        assert_eq!(&buf, b"saved");

        store.save(b"other").unwrap();
        assert!(!tmp.exists());
        assert!(store.load(&mut buf).unwrap());
        assert_eq!(&buf, b"other");
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn rejects_corrupt_truncated_oversize_and_foreign_magic_snapshots() {
        let root = temp_root("corrupt");
        let store = Store::open(&root, "dev").unwrap();
        store.save(b"abcd").unwrap();
        let path = store.snapshot_path();

        // Bit flip in payload triggers CRC-32 mismatch.
        let mut bytes = fs::read(&path).unwrap();
        bytes[HEADER_LEN] ^= 0x01;
        fs::write(&path, &bytes).unwrap();
        assert!(store.load(&mut [0u8; 4]).is_err());

        // Foreign magic (e.g. LilyGO LGS3F001) is rejected even with valid length/CRC.
        bytes[HEADER_LEN] ^= 0x01;
        bytes[..8].copy_from_slice(b"LGS3F001");
        fs::write(&path, &bytes).unwrap();
        assert!(store.load(&mut [0u8; 4]).is_err());

        // Truncated and wrong-capacity reads are rejected.
        bytes.pop();
        fs::write(&path, &bytes).unwrap();
        assert!(store.load(&mut [0u8; 4]).is_err());
        store.save(b"abcd").unwrap();
        assert!(store.load(&mut [0u8; 8]).is_err());

        drop(store);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn concurrent_lock_is_refused_and_independent_instances_isolate() {
        let root = temp_root("lock");
        let a = Store::open(&root, "alpha").unwrap();
        let b = Store::open(&root, "beta").unwrap();
        assert!(Store::open(&root, "alpha").is_err(), "second lock on alpha must fail");
        a.save(b"AAAA").unwrap();
        b.save(b"BBBB").unwrap();
        let mut buf = [0u8; 4];
        assert!(a.load(&mut buf).unwrap() && &buf == b"AAAA");
        assert!(b.load(&mut buf).unwrap() && &buf == b"BBBB");
        drop(a);
        let a2 = Store::open(&root, "alpha").unwrap();
        assert!(a2.load(&mut buf).unwrap() && &buf == b"AAAA");
        drop((a2, b));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn rejects_unsafe_instance_names() {
        let root = temp_root("names");
        let long = "a".repeat(65);
        for bad in ["", ".", "..", "../escape", "a/b", "a\\b", "has space", long.as_str()] {
            assert!(Store::open(&root, bad).is_err(), "should reject {bad:?}");
        }
        assert!(Store::open(&root, "valid_name-1").is_ok());
        fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn rejects_symlinks_hardlinks_and_exposed_permissions() {
        use std::os::unix::fs::PermissionsExt;
        let root = temp_root("sec");
        let real = root.join("real");
        let sym_root = root.join("sym-root");
        fs::create_dir(&real).unwrap();
        std::os::unix::fs::symlink(&real, &sym_root).unwrap();
        assert!(Store::open(&sym_root, "dev").is_err(), "symlinked store root must fail");

        let store = Store::open(&real, "dev").unwrap();
        store.save(b"test").unwrap();
        let file = store.snapshot_path();
        let lock = store.dir.join("flash.lock");

        // Group/world-readable snapshot rejected.
        fs::set_permissions(&file, fs::Permissions::from_mode(0o644)).unwrap();
        assert!(store.load(&mut [0u8; 4]).is_err());
        fs::set_permissions(&file, fs::Permissions::from_mode(0o600)).unwrap();

        // Hardlink alias rejected.
        let alias = real.join("alias");
        fs::hard_link(&file, &alias).unwrap();
        assert!(store.load(&mut [0u8; 4]).is_err());
        fs::remove_file(&alias).unwrap();

        // Symlinked snapshot rejected.
        let target = real.join("target.wsf");
        fs::rename(&file, &target).unwrap();
        std::os::unix::fs::symlink(&target, &file).unwrap();
        assert!(store.load(&mut [0u8; 4]).is_err());
        fs::remove_file(&file).unwrap();
        fs::rename(&target, &file).unwrap();

        // Exposed lock file and directory rejected on open.
        fs::set_permissions(&lock, fs::Permissions::from_mode(0o644)).unwrap();
        drop(store);
        assert!(Store::open(&real, "dev").is_err());
        fs::set_permissions(&lock, fs::Permissions::from_mode(0o600)).unwrap();
        fs::set_permissions(real.join("dev"), fs::Permissions::from_mode(0o755)).unwrap();
        assert!(Store::open(&real, "dev").is_err());

        // Symlinked instance dir rejected.
        let sym_inst = real.join("sym-inst");
        std::os::unix::fs::symlink(real.join("dev"), &sym_inst).unwrap();
        assert!(Store::open(&real, "sym-inst").is_err());

        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn web_isolation_rejects_overlap_symlinks_and_missing_paths_but_allows_siblings() {
        let root = temp_root("web-iso");
        let web = root.join("web");
        let safe_store = root.join("store");
        let prefix_store = root.join("web-store");
        fs::create_dir_all(web.join("sub")).unwrap();
        fs::create_dir(&safe_store).unwrap();
        fs::create_dir(&prefix_store).unwrap();

        // Valid sibling locations and name-prefix sibling (component-wise check).
        assert!(check_web_isolation(&web, Some(&root.join("flash.bin")), None).is_ok());
        assert!(check_web_isolation(&web, Some(&web.join("../safe-new.bin")), None).is_ok());
        assert!(check_web_isolation(&web, None, Some(&safe_store)).is_ok());
        assert!(check_web_isolation(&web, None, Some(&prefix_store)).is_ok());
        assert!(check_web_isolation(&web, Some(&prefix_store.join("new.bin")), Some(&root.join("new-store"))).is_ok());

        // Unsafe --flash-file inside --web-dir (existing, missing nested, traversal).
        let existing_flash = web.join("flash.bin");
        fs::write(&existing_flash, b"x").unwrap();
        assert!(check_web_isolation(&web, Some(&existing_flash), None).is_err());
        assert!(check_web_isolation(&web, Some(&web.join("new/nested/flash.bin")), None).is_err());
        assert!(check_web_isolation(&web, Some(&safe_store.join("../web/later.bin")), None).is_err());

        // Unsafe --flash-store overlapping --web-dir in either direction.
        assert!(check_web_isolation(&web, None, Some(&web)).is_err());
        assert!(check_web_isolation(&web, None, Some(&web.join("store"))).is_err());
        assert!(check_web_isolation(&web, None, Some(&web.join("new/store"))).is_err());
        assert!(check_web_isolation(&web, None, Some(&root)).is_err());

        #[cfg(unix)]
        {
            let sym_web = root.join("sym-web");
            std::os::unix::fs::symlink(&web, &sym_web).unwrap();
            let sym_flash = root.join("alias.bin");
            std::os::unix::fs::symlink(&existing_flash, &sym_flash).unwrap();
            // Dangling symlink pointing to a not-yet-created file inside --web-dir.
            let dangling = root.join("dangling.bin");
            std::os::unix::fs::symlink(web.join("future.bin"), &dangling).unwrap();
            let sym_store = root.join("sym-store");
            std::os::unix::fs::symlink(web.join("store-target"), &sym_store).unwrap();

            assert!(check_web_isolation(&sym_web, Some(&existing_flash), None).is_err());
            assert!(check_web_isolation(&web, Some(&sym_flash), None).is_err());
            assert!(check_web_isolation(&web, Some(&dangling), None).is_err());
            assert!(check_web_isolation(&web, None, Some(&sym_store)).is_err());
            assert!(check_web_isolation(&sym_web, None, Some(&root)).is_err());
            assert!(check_web_isolation(&sym_web, Some(&root.join("safe.bin")), Some(&safe_store)).is_ok());

            // Symlink cycle must fail cleanly rather than recursing forever.
            let cyc_a = root.join("cyc-a");
            let cyc_b = root.join("cyc-b");
            std::os::unix::fs::symlink(&cyc_b, &cyc_a).unwrap();
            std::os::unix::fs::symlink(&cyc_a, &cyc_b).unwrap();
            assert!(check_web_isolation(&web, Some(&cyc_a), None).is_err());
        }

        fs::remove_dir_all(root).unwrap();
    }
}
