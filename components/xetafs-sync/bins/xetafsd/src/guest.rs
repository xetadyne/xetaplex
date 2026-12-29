// SPDX-License-Identifier: GPL-2.0-only

//! Install and track the guest's private presentations across bridge reconnects.

use crate::config::{self, Config, Mount};
use crate::{bridge, print_status, transport, upcall::UpcallDevice};
use std::collections::HashMap;
use std::ffi::CString;
use std::fs::File;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

/// A mount ID is meaningful only for this running guest kernel.
pub(crate) type ShareTable = HashMap<u32, (String, String)>;

/// The registered mounts the bridge serves.
pub(crate) struct Registered {
    /// Lock-enabled mounts by ID, with their share and lock root.
    pub shares: ShareTable,
}

/// Install the declared presentations, then maintain one device and its
/// host links while any mount is registered.
pub(crate) fn run(path: &Path) -> io::Result<()> {
    let config = config::load(path)?;
    if !Path::new("/sys/module/xetafs").is_dir() {
        let module = config
            .module
            .as_ref()
            .ok_or_else(|| io::Error::other("xetafs module path is required"))?;
        let module = File::open(module)?;
        // SAFETY: the module fd is live and the empty parameter string is NUL-terminated.
        if unsafe { libc::syscall(libc::SYS_finit_module, module.as_raw_fd(), c"".as_ptr(), 0) } < 0
        {
            return Err(io::Error::last_os_error());
        }
    }
    print_status("guest", "module-ready", None);
    mount_presentations(&config, &HashMap::new())?;

    // Local presentations need no broker; only lock-enabled mounts register.
    if !config.mounts.iter().any(|mount| mount.share.is_some()) {
        return Ok(());
    }

    let signals = Lifecycle::open()?;
    let mut device = UpcallDevice::open()?;
    let mut previous = HashMap::new();
    let registered = register(&config, &mut previous, &device)?;
    let listener = transport::VsockListener::bind(transport::VSOCK_PORT)?;
    print_status("guest", "listening", None);
    bridge::run(&mut device, &listener, &signals, registered, |device| {
        let config = config::load(path)?;
        mount_presentations(&config, &previous)?;
        register(&config, &mut previous, device)
    })
}

/// What the kernel reports about an xetafs mount that is already installed.
struct Mounted {
    /// The recorded lower directory.
    lower: Vec<u8>,
    /// The directory the module arbitrates, absent when locks are disabled.
    lock_root: Option<Vec<u8>>,
}

impl Mounted {
    /// Refuse to reuse a mount whose lower directory or lock root differs from
    /// the configuration. Both are fixed for the life of the mount.
    fn verify(&self, mount: &Mount) -> io::Result<()> {
        let mismatch = if self.lower != mount.lower.as_os_str().as_bytes() {
            "source"
        } else if self.lock_root.as_deref() != mount.lock_root().map(str::as_bytes) {
            "lockroot"
        } else {
            return Ok(());
        };
        Err(io::Error::other(format!(
            "unexpected xetafs {mismatch} at {}",
            mount.mountpoint.display()
        )))
    }
}

/// Find all existing xetafs roots by target in this namespace's mountinfo.
/// Reopening the bridge must leave the kernel presentation, its inode watches
/// and all binds intact.
fn mounted_presentations(mountinfo: &[u8]) -> HashMap<Vec<u8>, Mounted> {
    let mut result = HashMap::new();
    for line in mountinfo.split(|b| *b == b'\n') {
        let mut fields = line.split(|b| *b == b' ');
        let Some(target) = fields.nth(4) else {
            continue;
        };
        if fields.find(|s| *s == b"-").is_some()
            && fields.next() == Some(b"xetafs".as_slice())
            && let Some(source) = fields.next()
        {
            // The root's grammar has no bytes that mountinfo would escape.
            let lock_root = fields.next().and_then(|options| {
                options
                    .split(|b| *b == b',')
                    .find_map(|option| option.strip_prefix(b"lockroot="))
            });
            result.insert(
                unescape_mountinfo(target),
                Mounted {
                    lower: unescape_mountinfo(source),
                    lock_root: lock_root.map(<[u8]>::to_vec),
                },
            );
        }
    }
    result
}

/// Decode mountinfo's escaped spaces, tabs, newlines and backslashes as bytes.
fn unescape_mountinfo(mut input: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(input.len());
    while let Some((&first, rest)) = input.split_first() {
        if first == b'\\'
            && let Some([a @ b'0'..=b'3', b @ b'0'..=b'7', c @ b'0'..=b'7']) = rest.get(..3)
        {
            out.push((a - b'0') * 64 + (b - b'0') * 8 + (c - b'0'));
            input = &rest[3..];
        } else {
            out.push(first);
            input = rest;
        }
    }
    out
}

/// Verify already-installed roots on restart and mount only missing entries.
fn mount_presentations(config: &Config, previous: &HashMap<PathBuf, u32>) -> io::Result<()> {
    let mounted = mounted_presentations(&std::fs::read("/proc/self/mountinfo")?);
    for mount in &config.mounts {
        if let Some(existing) = mounted.get(mount.mountpoint.as_os_str().as_bytes()) {
            existing.verify(mount)?;
            if previous.contains_key(&mount.mountpoint) {
                continue;
            }
        } else {
            mount_one(mount)?;
        }
        print_status("guest", "stack-mounted", Some(&mount.mountpoint));
    }
    Ok(())
}

/// The VFS flags apply to every presentation, including writable replicas.
fn mount_one(mount: &Mount) -> io::Result<()> {
    let lower = CString::new(mount.lower.as_os_str().as_bytes())?;
    let upper = CString::new(mount.mountpoint.as_os_str().as_bytes())?;
    let options = CString::new(mount.options.as_bytes())?;
    let flags =
        libc::MS_NOSUID | libc::MS_NODEV | if mount.read_only { libc::MS_RDONLY } else { 0 };
    // SAFETY: all three buffers remain NUL-terminated and live through the call.
    if unsafe {
        libc::mount(
            lower.as_ptr(),
            upper.as_ptr(),
            c"xetafs".as_ptr(),
            flags,
            options.as_ptr().cast(),
        )
    } != 0
    {
        return Err(io::Error::other(format!(
            "mount xetafs at {}: {}",
            mount.mountpoint.display(),
            io::Error::last_os_error()
        )));
    }
    Ok(())
}

/// Build the full next binding set before replacing the previous mapping.
/// Only lock-enabled mounts need the kernel-device binding and broker link.
fn register(
    config: &Config,
    previous: &mut HashMap<PathBuf, u32>,
    device: &UpcallDevice,
) -> io::Result<Registered> {
    let mut ids = HashMap::new();
    let mut registered = Registered {
        shares: HashMap::new(),
    };
    for mount in &config.mounts {
        let Some((share, root)) = mount.share.as_ref().zip(mount.lock_root()) else {
            continue;
        };
        // Register on every reload. Registration is idempotent for a
        // superblock and returns its identifier, so asking again costs one
        // ioctl and follows a presentation mounted anew at the same place,
        // whose new superblock has a new identifier; a remembered one would
        // name the old superblock, which no longer receives anything.
        let id = device.register_mount(&mount.mountpoint)?;
        if previous.get(&mount.mountpoint) != Some(&id) {
            print_status("guest", "mount-registered", Some(&mount.mountpoint));
        }
        ids.insert(mount.mountpoint.clone(), id);
        registered
            .shares
            .insert(id, (share.clone(), root.to_owned()));
    }
    *previous = ids;
    Ok(registered)
}

/// Linux signal descriptor watched alongside the port and kernel device.
pub(crate) struct Lifecycle(OwnedFd);

impl Lifecycle {
    /// Block the two lifecycle signals and receive them without a signal handler.
    fn open() -> io::Result<Self> {
        // SAFETY: sigemptyset initializes the mask before any use.
        let mut mask = std::mem::MaybeUninit::uninit();
        unsafe {
            libc::sigemptyset(mask.as_mut_ptr());
            let mut mask = mask.assume_init();
            libc::sigaddset(&raw mut mask, libc::SIGTERM);
            libc::sigaddset(&raw mut mask, libc::SIGHUP);
            if libc::sigprocmask(libc::SIG_BLOCK, &raw const mask, std::ptr::null_mut()) < 0 {
                return Err(io::Error::last_os_error());
            }
            let fd = libc::signalfd(-1, &raw const mask, libc::SFD_NONBLOCK | libc::SFD_CLOEXEC);
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(Self(OwnedFd::from_raw_fd(fd)))
        }
    }

    /// Return the fd for the bridge's one blocking poll.
    pub fn descriptor(&self) -> i32 {
        self.0.as_raw_fd()
    }

    /// Read a single ready signal. SIGTERM requests a clean exit.
    pub fn terminate(&self) -> io::Result<bool> {
        let mut info = std::mem::MaybeUninit::<libc::signalfd_siginfo>::uninit();
        // SAFETY: read fills exactly one kernel signalfd_siginfo record.
        let n = unsafe {
            libc::read(
                self.descriptor(),
                info.as_mut_ptr().cast(),
                size_of::<libc::signalfd_siginfo>(),
            )
        };
        if n < 0 {
            return Err(io::Error::last_os_error());
        }
        if usize::try_from(n).ok() != Some(size_of::<libc::signalfd_siginfo>()) {
            return Err(io::Error::other("short signalfd record"));
        }
        Ok(unsafe { info.assume_init() }.ssi_signo == libc::SIGTERM.cast_unsigned())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Reuse an installed mount only while its lock root matches, including
    /// when locks were added or removed. Otherwise the module and bridge would
    /// disagree about the boundary and every lock would silently stay local.
    #[test]
    fn existing_mounts_must_keep_the_configured_lock_root() {
        const LOCAL: &str = "own=dynamic,canonical=3:4";
        const PAYLOAD: &str = "own=dynamic,canonical=3:4,lockroot=payload,lockpaths=*.lock";
        const REORDERED: &str = "lockpaths=lockroot=x:*.lock,lockroot=payload,own=dynamic";
        const OTHER: &str = "own=dynamic,canonical=3:4,lockroot=payload2,lockpaths=*.lock";

        for (installed, configured, reusable) in [
            (LOCAL, LOCAL, true),
            (PAYLOAD, PAYLOAD, true),
            (REORDERED, PAYLOAD, true),
            (PAYLOAD, OTHER, false),
            (OTHER, PAYLOAD, false),
            (LOCAL, PAYLOAD, false),
            (PAYLOAD, LOCAL, false),
        ] {
            let mountinfo = format!(
                "40 1 8:1 / /lower rw - ext4 /dev/vdb rw\n\
                 41 1 0:42 / /view rw,nosuid shared:1 - xetafs /lower rw,{installed}\n"
            );
            let mounted = mounted_presentations(mountinfo.as_bytes());
            assert_eq!(mounted.len(), 1);
            let mount = Mount {
                lower: "/lower".into(),
                mountpoint: "/view".into(),
                options: configured.to_owned(),
                read_only: false,
                share: None,
            };
            assert_eq!(
                mounted[b"/view".as_slice()].verify(&mount).is_ok(),
                reusable,
                "{installed} reused as {configured}"
            );
        }
    }
}
