// SPDX-License-Identifier: GPL-2.0-only

//! The kernel-facing side of the guest bridge: the `/dev/xetafs` device.
//!
//! `xetafsd guest` opens the misc device the module registers, binds each
//! xetafs mount it performs to a module-assigned `mount_id` via an ioctl,
//! reads exclusive-create request records and writes verdict records.
//! Exclusive-create records use native byte order.

#[cfg(target_os = "linux")]
use std::fs::File;
#[cfg(any(target_os = "linux", test))]
use std::io;
#[cfg(target_os = "linux")]
use std::io::{Read, Write};
#[cfg(target_os = "linux")]
use std::os::fd::AsRawFd;
#[cfg(target_os = "linux")]
use std::path::Path;

/// The device the module exposes for O_EXCL arbitration.
#[cfg(target_os = "linux")]
pub const DEVICE_PATH: &str = "/dev/xetafs";

/// Verdict byte: the arbiter granted the local create.
#[cfg(target_os = "linux")]
pub const VERDICT_OK: u8 = 0;
/// Verdict byte: the path already exists; fail the create with `-EEXIST`.
#[cfg(target_os = "linux")]
pub const VERDICT_EXISTS: u8 = 1;
/// Verdict byte: fail a denied or malformed request with EIO.
#[cfg(target_os = "linux")]
pub const VERDICT_ERROR: u8 = 2;
/// The lower filesystem decides without reporting a reserved create outcome.
#[cfg(target_os = "linux")]
pub const VERDICT_LOCAL: u8 = 3;

/// `XETAFS_IOC_REGISTER` (`_IO('x', 1)`): binds the mount whose root fd is the
/// argument and returns the assigned `mount_id`. Kept in sync with the module.
/// Typed `u32` because `libc::ioctl`'s request parameter is `c_ulong` on
/// glibc but `c_int` on musl (the Alpine guest target); the call site casts
/// with `as _` so both libcs accept the same constant.
#[cfg(target_os = "linux")]
const XETAFS_IOC_REGISTER: u32 = io_request_code(b'x', 1);

/// Reconstructs the kernel `_IO(type, nr)` request number for a no-argument
/// ioctl so the daemon and module agree without a shared C header.
#[cfg(target_os = "linux")]
const fn io_request_code(kind: u8, nr: u8) -> u32 {
    // _IO encodes dir=0 and size=0, leaving (type << 8) | nr.
    ((kind as u32) << 8) | (nr as u32)
}

/// The device ABI this bridge implements.
#[cfg(target_os = "linux")]
const DEVICE_ABI: i32 = 1;

/// A decoded exclusive-create request read from the device.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct UpcallRequest {
    /// Correlation id assigned by the module; echoed in the verdict.
    pub id: u64,
    /// The mount the request originated from (bound at registration).
    pub mount_id: u32,
    /// Native mount-relative filename bytes, with the trailing NUL stripped.
    /// Unsupported path encodings keep the create local to the guest.
    pub path: Vec<u8>,
}

/// The largest path record the daemon will accept, matching the module bound.
#[cfg(any(target_os = "linux", test))]
const PATH_MAX: usize = 4096;

/// A guest kernel's request or the asynchronous outcome of its lower create.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Record {
    /// The bridge replies with exactly one verdict for this request.
    Request(UpcallRequest),
    /// The creator finished after a grant on this open device description.
    Outcome { id: u64, created: bool },
}

/// Decode packed native device records. Malformed records end the bridge.
#[cfg(any(target_os = "linux", test))]
pub(crate) fn decode_record(record: &[u8]) -> io::Result<Record> {
    let invalid = || io::Error::new(io::ErrorKind::InvalidData, "malformed xetafs device record");
    if record.len() < 18 || record[1..4] != [0; 3] {
        return Err(invalid());
    }
    let mount_id = u32::from_ne_bytes(record[4..8].try_into().expect("four bytes"));
    let id = u64::from_ne_bytes(record[8..16].try_into().expect("eight bytes"));
    if mount_id == 0 || id == 0 {
        return Err(invalid());
    }
    match record[0] {
        1 => {
            let n = usize::from(u16::from_ne_bytes(
                record[16..18].try_into().expect("two bytes"),
            ));
            if !(2..=PATH_MAX).contains(&n)
                || record.len() != 18 + n
                || record.last() != Some(&0)
                || record[18..record.len() - 1].contains(&0)
            {
                return Err(invalid());
            }
            Ok(Record::Request(UpcallRequest {
                mount_id,
                id,
                path: record[18..record.len() - 1].to_vec(),
            }))
        }
        2 if record.len() == 20 => {
            let errno = i32::from_ne_bytes(record[16..20].try_into().expect("four bytes"));
            if errno > 0 {
                return Err(invalid());
            }
            Ok(Record::Outcome {
                id,
                created: errno == 0,
            })
        }
        _ => Err(invalid()),
    }
}

/// The open `/dev/xetafs` device.
#[cfg(target_os = "linux")]
pub struct UpcallDevice {
    /// The single-opener device handle.
    file: File,
}

#[cfg(target_os = "linux")]
impl UpcallDevice {
    /// Record verdict bytes on a local stream in the below-guest tests.
    #[cfg(test)]
    pub(crate) fn test_stream(socket: std::os::unix::net::UnixStream) -> Self {
        Self {
            file: File::from(std::os::fd::OwnedFd::from(socket)),
        }
    }

    /// Opens the upcall device, failing if another reader already holds it
    /// (the module enforces a single opener).
    pub fn open() -> io::Result<Self> {
        use std::os::unix::fs::OpenOptionsExt;
        let file = File::options()
            .read(true)
            .write(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(DEVICE_PATH)?;
        // This no-argument ioctl returns the ABI itself. A stale module must
        // never interpret a verdict intended for a different record layout.
        #[allow(clippy::cast_lossless, clippy::cast_possible_wrap)]
        let abi = unsafe { libc::ioctl(file.as_raw_fd(), io_request_code(b'x', 0) as _) };
        if abi < 0 {
            return Err(io::Error::last_os_error());
        }
        if abi != DEVICE_ABI {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                format!("xetafs device ABI {abi} is unsupported, expected {DEVICE_ABI}"),
            ));
        }
        Ok(Self { file })
    }

    /// Borrow the descriptor for the bridge's single readiness poll.
    pub(crate) fn descriptor(&self) -> std::os::fd::RawFd {
        self.file.as_raw_fd()
    }

    /// Read one whole record, retaining no state across device reads.
    pub(crate) fn record(&mut self) -> io::Result<Option<Record>> {
        let mut record = [0; 18 + PATH_MAX];
        match self.file.read(&mut record) {
            Ok(n) => decode_record(&record[..n]).map(Some),
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => Ok(None),
            Err(e) => Err(e),
        }
    }

    /// Registers an xetafs mount by its root-directory path and returns the
    /// module-assigned `mount_id` the daemon records against a share.
    pub fn register_mount(&self, mount_root: &Path) -> io::Result<u32> {
        // Open the mount root read-only so the module can identify the
        // superblock; the fd is only borrowed for the duration of the ioctl.
        let root = File::open(mount_root)?;
        // The request cast is inferred (`as _`) because the parameter is
        // `c_ulong` on glibc but `c_int` on musl; neither `From` nor
        // `TryFrom` can express both conversions, so the lossless-cast lints
        // are allowed for this one call.
        #[allow(clippy::cast_lossless, clippy::cast_possible_wrap)]
        let ret = unsafe {
            libc::ioctl(
                self.file.as_raw_fd(),
                XETAFS_IOC_REGISTER as _,
                root.as_raw_fd() as libc::c_int,
            )
        };
        if ret < 0 {
            return Err(io::Error::last_os_error());
        }
        u32::try_from(ret)
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "mount_id out of range"))
    }

    /// Deliver a verdict without waiting for lower creation. ESRCH means the waiting create has ended.
    pub fn write_verdict(&mut self, id: u64, verdict: u8) -> io::Result<bool> {
        // The record is the packed `struct xetafs_upcall_verdict`: u64 id then
        // the verdict byte, native-endian. A single write delivers it whole,
        // so inspect the result directly rather than looping on short writes.
        let mut record = [0u8; 9];
        record[0..8].copy_from_slice(&id.to_ne_bytes());
        record[8] = verdict;
        match self.file.write(&record) {
            Ok(9) => Ok(true),
            Ok(_) => Err(io::Error::new(
                io::ErrorKind::WriteZero,
                "short xetafs verdict",
            )),
            Err(error) if error.raw_os_error() == Some(libc::ESRCH) => Ok(false),
            Err(error) => Err(error),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Build a complete device record header with known kernel and mount IDs.
    fn header(kind: u8) -> Vec<u8> {
        let mut bytes = vec![kind, 0, 0, 0];
        bytes.extend(13u32.to_ne_bytes());
        bytes.extend(42u64.to_ne_bytes());
        bytes
    }

    /// A withdrawn request between poll and read leaves the device usable.
    #[test]
    #[cfg(target_os = "linux")]
    fn ready_device_without_a_current_record_is_idle() {
        let (reader, _writer) = std::os::unix::net::UnixStream::pair().unwrap();
        reader.set_nonblocking(true).unwrap();
        let file = File::from(std::os::fd::OwnedFd::from(reader));
        assert!(UpcallDevice { file }.record().unwrap().is_none());
    }

    /// Spell out the little-endian record layout for an exclusive create below
    /// a lock root and the outcome after a grant. These fixed bytes check the
    /// decoder independently of Rust's synthetic native-endian header.
    #[cfg(target_endian = "little")]
    #[test]
    fn little_endian_device_request_and_outcome() {
        let request = &[
            0x01, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x00, 0x00, 0x15, 0x00, 0x70, 0x61, 0x79, 0x6c, 0x6f, 0x61, 0x64, 0x2f, 0x66, 0x69,
            0x78, 0x74, 0x75, 0x72, 0x65, 0x2e, 0x6c, 0x6f, 0x63, 0x6b, 0x00,
        ];
        let outcome = &[
            0x02, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        ];
        assert_eq!(
            decode_record(request).unwrap(),
            Record::Request(UpcallRequest {
                mount_id: 1,
                id: 1,
                path: b"payload/fixture.lock".to_vec()
            })
        );
        assert_eq!(
            decode_record(outcome).unwrap(),
            Record::Outcome {
                id: 1,
                created: true
            }
        );
    }

    /// A filename may contain non-UTF-8 bytes. The bridge decides whether
    /// to contact the broker only after decoding the whole kernel record.
    #[test]
    fn complete_record_retains_filename_bytes() {
        let mut bytes = header(1);
        bytes.extend(3u16.to_ne_bytes());
        bytes.extend([0xfe, b'x', 0]);
        assert_eq!(
            decode_record(&bytes).unwrap(),
            Record::Request(UpcallRequest {
                id: 42,
                mount_id: 13,
                path: vec![0xfe, b'x']
            })
        );
        bytes.pop();
        assert!(decode_record(&bytes).is_err());
        bytes.extend([0, 0]);
        assert!(decode_record(&bytes).is_err());
    }

    /// Exactly one asynchronous outcome carries success or a negative Linux errno.
    #[test]
    fn lower_outcome_requires_a_valid_complete_record() {
        for (errno, created) in [(0i32, true), (-17, false)] {
            let mut bytes = header(2);
            bytes.extend(errno.to_ne_bytes());
            assert_eq!(
                decode_record(&bytes).unwrap(),
                Record::Outcome { id: 42, created }
            );
            bytes[1] = 1;
            assert!(decode_record(&bytes).is_err());
        }
        let mut bytes = header(2);
        bytes.extend(1i32.to_ne_bytes());
        assert!(decode_record(&bytes).is_err());
    }
}
