// SPDX-License-Identifier: MIT

//! Narrow Linux bindings for the administrative mount and host-only vsock.

use crate::{local, session::HOST_CID, wire::Identity};
use std::fs::File;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};

/// Administrative observation ABI: Linux _IOW(0xd7, 0x13, 16-byte header).
const OBSERVE_V1: libc::Ioctl = 0x4010_d713;

/// Fixed guest service port for the unchanged host observation stream.
pub const PORT: u32 = 5_012;

/// Pinned administrator-selected directory, rechecked by the kernel per call.
pub struct AdminMount(File);

/// Own a descriptor received through the explicit process startup contract.
fn take_fd(fd: RawFd) -> io::Result<OwnedFd> {
    // Standard streams cannot accidentally become a mount capability.
    if fd < 3 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "inherited FD must be at least 3",
        ));
    }
    // SAFETY: fcntl validates the raw descriptor before Rust assumes ownership.
    let copy = unsafe { libc::fcntl(fd, libc::F_DUPFD_CLOEXEC, 3) };
    if copy < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: Successful duplication established that the inherited FD is live.
    // The startup contract transfers ownership; close the inherited copy now.
    unsafe { libc::close(fd) };
    // SAFETY: The successful duplication returned one new owned descriptor.
    Ok(unsafe { OwnedFd::from_raw_fd(copy) })
}

impl AdminMount {
    /// Pin the provided FD, check its basic type and probe the selected ABI.
    pub fn take(fd: RawFd) -> io::Result<Self> {
        // Retain no path string and never reopen or discover an export by name.
        let file = File::from(take_fd(fd)?);
        if !file.metadata()?.is_dir() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "admin FD is not a directory",
            ));
        }
        let mut filesystem = std::mem::MaybeUninit::<libc::statfs>::uninit();
        // SAFETY: fstatfs writes the complete output on success; FD stays open.
        if unsafe { libc::fstatfs(file.as_raw_fd(), filesystem.as_mut_ptr()) } != 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: The successful call initialized the output. This FUSE magic
        // check alone does not establish administrative root policy.
        if unsafe { filesystem.assume_init() }.f_type != 0x6573_5546 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "admin FD is not on FUSE",
            ));
        }
        let mount = Self(file);
        if mount.submit(&[])? != 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "nonzero empty probe result",
            ));
        }
        Ok(mount)
    }

    /// Encode and submit a completely validated semantic batch once.
    pub fn submit(&self, observations: &[crate::wire::Observation<'_>]) -> io::Result<u32> {
        let local = local::encode(observations)?;
        // SAFETY: The local encoder constructed one bounded contiguous ABI V1
        // allocation. ioctl copies it synchronously; this FD stays pinned.
        let result = unsafe { libc::ioctl(self.0.as_raw_fd(), OBSERVE_V1, local.as_ptr()) };
        if result < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(result as u32)
        }
    }
}

/// Convert one successfully created socket into an owned non-inheritable FD.
fn socket() -> io::Result<OwnedFd> {
    // SAFETY: Constants select Linux stream vsock; no pointer arguments.
    let fd = unsafe {
        libc::socket(
            libc::AF_VSOCK,
            libc::SOCK_STREAM | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK,
            0,
        )
    };
    if fd < 0 {
        Err(io::Error::last_os_error())
    } else {
        // SAFETY: socket returned one new owned descriptor.
        Ok(unsafe { OwnedFd::from_raw_fd(fd) })
    }
}

/// Listen on the fixed guest service without connecting to any remote address.
pub fn listen() -> io::Result<OwnedFd> {
    let fd = socket()?;
    // SAFETY: All-zero initialization is valid for sockaddr_vm padding.
    let mut address: libc::sockaddr_vm = unsafe { std::mem::zeroed() };
    address.svm_family = libc::AF_VSOCK as libc::sa_family_t;
    address.svm_cid = libc::VMADDR_CID_ANY;
    address.svm_port = PORT;
    // SAFETY: The address points to the initialized complete sockaddr_vm.
    let result = unsafe {
        libc::bind(
            fd.as_raw_fd(),
            (&address as *const libc::sockaddr_vm).cast(),
            std::mem::size_of_val(&address) as libc::socklen_t,
        )
    };
    if result != 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: The bound socket is live and its backlog is naturally bounded.
    if unsafe { libc::listen(fd.as_raw_fd(), 1) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(fd)
}

/// Accept a connection only when its kernel-reported peer is the real host.
pub fn accept(listener: &OwnedFd) -> io::Result<(File, u32)> {
    // SAFETY: All-zero initialization is valid before accept4 fills it.
    let mut peer: libc::sockaddr_vm = unsafe { std::mem::zeroed() };
    let mut length = std::mem::size_of_val(&peer) as libc::socklen_t;
    // SAFETY: Both output pointers are correctly sized for this live socket.
    let raw = unsafe {
        libc::accept4(
            listener.as_raw_fd(),
            (&mut peer as *mut libc::sockaddr_vm).cast(),
            &mut length,
            libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK,
        )
    };
    if raw < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: accept4 returned one owned descriptor, even for a rejected peer.
    let file = File::from(unsafe { OwnedFd::from_raw_fd(raw) });
    if length as usize != std::mem::size_of_val(&peer)
        || peer.svm_family != libc::AF_VSOCK as libc::sa_family_t
        || peer.svm_cid != HOST_CID
    {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "non-host vsock peer",
        ));
    }
    Ok((file, peer.svm_cid))
}

/// Exact FUSE FILEID_INO64_GEN result from a held guest directory.
#[repr(C)]
struct FuseHandle {
    /// Capacity on input, actual size on output.
    bytes: u32,
    /// Kernel export format, required to be 0x81.
    kind: i32,
    /// High node word, low node word, generation, in native order.
    words: [u32; 3],
}

/// Observe one already-open guest directory using a supported public syscall.
pub fn directory_identity(fd: RawFd) -> io::Result<Identity> {
    // Take only the explicit FD, then check its type before asking for a FID.
    let file = File::from(take_fd(fd)?);
    if !file.metadata()?.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "identity FD is not a directory",
        ));
    }
    let mut filesystem = std::mem::MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: The selected directory FD stays live and fstatfs writes this output.
    if unsafe { libc::fstatfs(file.as_raw_fd(), filesystem.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: The successful fstatfs initialized this output.
    if unsafe { filesystem.assume_init() }.f_type != 0x6573_5546 {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "directory is not on FUSE",
        ));
    }
    let mut stat = std::mem::MaybeUninit::<libc::stat>::uninit();
    // SAFETY: fstat receives a live FD and correctly sized output.
    if unsafe { libc::fstat(file.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    let mut handle = FuseHandle {
        bytes: 12,
        kind: 0,
        words: [0; 3],
    };
    let mut mount_id = 0_i32;
    // SAFETY: The syscall receives an empty NUL-terminated path, a complete
    // file_handle-compatible allocation and writable mount ID. AT_EMPTY_PATH
    // binds observation to this FD; AT_HANDLE_FID asks only for an identifier.
    let result = unsafe {
        libc::syscall(
            libc::SYS_name_to_handle_at,
            file.as_raw_fd(),
            c"".as_ptr(),
            &mut handle,
            &mut mount_id,
            libc::AT_EMPTY_PATH | 0x200,
        )
    };
    if result != 0 {
        return Err(io::Error::last_os_error());
    }
    if handle.kind != 0x81 || handle.bytes != 12 {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "unsupported guest file-handle format",
        ));
    }
    let node = (u64::from(handle.words[0]) << 32) | u64::from(handle.words[1]);
    // SAFETY: The successful fstat call initialized this value.
    let inode = unsafe { stat.assume_init() }.st_ino;
    if node <= 1 || inode == 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "unusable guest directory identity",
        ));
    }
    Ok(Identity { node, inode })
}
