// SPDX-License-Identifier: GPL-2.0-only

//! AF_VSOCK transport for the guest and host.
//!
//! The guest listens and the host connects. Port 5010 carries the
//! exclusive-create wire protocol. The bridge polls the nonblocking
//! accepted stream alongside the kernel device.

#![cfg(target_os = "linux")]

use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};

/// The fixed xetafs arbitration vsock port.
pub const VSOCK_PORT: u32 = 5010;

/// A connected vsock stream carrying the wire protocol.
pub struct VsockStream {
    /// The owned connected socket descriptor.
    fd: OwnedFd,
}

impl VsockStream {
    /// Supply a connected stream to the below-guest link fixture.
    #[cfg(test)]
    pub(crate) fn test_stream(socket: std::os::unix::net::UnixStream) -> Self {
        Self::from_fd(socket.into())
    }

    /// Borrow the connected descriptor for the bridge readiness loop.
    pub(crate) fn descriptor(&self) -> std::os::fd::RawFd {
        self.fd.as_raw_fd()
    }

    /// Wraps an already-connected socket descriptor.
    fn from_fd(fd: OwnedFd) -> Self {
        Self { fd }
    }
}

impl Read for VsockStream {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let ret = unsafe { libc::read(self.fd.as_raw_fd(), buf.as_mut_ptr().cast(), buf.len()) };
        transferred(ret)
    }
}

impl Write for VsockStream {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        let ret = unsafe { libc::write(self.fd.as_raw_fd(), buf.as_ptr().cast(), buf.len()) };
        transferred(ret)
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// Maps a `read`/`write` return value to a byte count or the OS error; a
/// non-negative result is always a valid `usize` byte count.
fn transferred(ret: libc::ssize_t) -> io::Result<usize> {
    usize::try_from(ret).map_err(|_| io::Error::last_os_error())
}

/// The `sockaddr_vm` length passed to bind/connect, as a `socklen_t`.
fn vsock_addr_len() -> libc::socklen_t {
    // sockaddr_vm is a small fixed struct, so its size always fits socklen_t.
    libc::socklen_t::try_from(std::mem::size_of::<libc::sockaddr_vm>())
        .expect("sockaddr_vm size fits socklen_t")
}

/// A listening vsock socket the guest accepts the host arbiter on.
pub struct VsockListener {
    /// The owned bound-and-listening socket descriptor.
    fd: OwnedFd,
}

impl VsockListener {
    /// Binds and listens on the given port for any peer CID.
    pub fn bind(port: u32) -> io::Result<Self> {
        let fd = new_vsock_socket()?;
        let addr = vsock_addr(libc::VMADDR_CID_ANY, port);
        let ret = unsafe {
            libc::bind(
                fd.as_raw_fd(),
                std::ptr::addr_of!(addr).cast(),
                vsock_addr_len(),
            )
        };
        if ret < 0 {
            return Err(io::Error::last_os_error());
        }
        if unsafe { libc::listen(fd.as_raw_fd(), 8) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self { fd })
    }

    /// Borrow the listening descriptor for the bridge readiness loop.
    pub(crate) fn descriptor(&self) -> std::os::fd::RawFd {
        self.fd.as_raw_fd()
    }

    /// Accept only the controlling host CID. The accepted socket cannot block
    /// the single event loop while another lock is waiting on its device.
    pub(crate) fn accept_host(&self) -> io::Result<Option<VsockStream>> {
        // SAFETY: sockaddr_vm and its length remain writable through accept4.
        let mut peer: libc::sockaddr_vm = unsafe { std::mem::zeroed() };
        let mut n = vsock_addr_len();
        let ret = unsafe {
            libc::accept4(
                self.fd.as_raw_fd(),
                std::ptr::addr_of_mut!(peer).cast(),
                &raw mut n,
                libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK,
            )
        };
        if ret < 0 {
            let error = io::Error::last_os_error();
            return if matches!(
                error.kind(),
                io::ErrorKind::WouldBlock
                    | io::ErrorKind::ConnectionAborted
                    | io::ErrorKind::ConnectionReset
            ) {
                Ok(None)
            } else {
                Err(error)
            };
        }
        // SAFETY: accept4 returned a fresh descriptor, including for denied peers.
        let socket = unsafe { OwnedFd::from_raw_fd(ret) };
        Ok(
            (n == vsock_addr_len() && peer.svm_cid == libc::VMADDR_CID_HOST)
                .then(|| VsockStream::from_fd(socket)),
        )
    }
}

/// Creates a nonblocking listener so a withdrawn connection cannot stall the bridge.
fn new_vsock_socket() -> io::Result<OwnedFd> {
    let fd: RawFd = unsafe {
        libc::socket(
            libc::AF_VSOCK,
            libc::SOCK_STREAM | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK,
            0,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: socket returned a fresh owned descriptor.
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

/// Builds a zeroed `sockaddr_vm` for the given CID and port.
fn vsock_addr(cid: u32, port: u32) -> libc::sockaddr_vm {
    let mut addr: libc::sockaddr_vm = unsafe { std::mem::zeroed() };
    addr.svm_family =
        libc::sa_family_t::try_from(libc::AF_VSOCK).expect("AF_VSOCK fits sa_family_t");
    addr.svm_cid = cid;
    addr.svm_port = port;
    addr
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Readiness can be stale when a peer goes away before accept.
    #[test]
    fn an_empty_nonblocking_listener_keeps_the_bridge_running() {
        let listener = std::net::TcpListener::bind(("127.0.0.1", 0)).unwrap();
        listener.set_nonblocking(true).unwrap();
        let listener = VsockListener {
            fd: listener.into(),
        };
        assert!(listener.accept_host().unwrap().is_none());
    }
}
