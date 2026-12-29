// SPDX-License-Identifier: MIT

//! Host-only readiness, replacement and framing state independent of sockets.

use crate::wire::{Framer, Observation};
use std::io::{self, Write};
use std::time::{Duration, Instant};

/// Linux's well-known host VM socket identifier, never selected by the peer.
pub const HOST_CID: u32 = 2;

/// Time allowed to complete one frame, measured from its first bytes.
pub const PARTIAL_BUDGET: Duration = Duration::from_secs(5);

/// Current accepted connection and its bounded incomplete frame.
#[derive(Default)]
pub struct Sessions {
    /// Monotonic process-local connection token; never received over the wire.
    token: u64,
    /// Whether the current token still names a connected host.
    connected: bool,
    /// Incomplete bytes belonging only to this token.
    framer: Framer,
    /// When the incomplete frame started; None while no frame is unfinished.
    partial_since: Option<Instant>,
}

impl Sessions {
    /// Time left to complete the unfinished frame, or None without a deadline.
    pub fn partial_remaining(&self, now: Instant) -> Option<Duration> {
        self.partial_since
            .map(|start| PARTIAL_BUDGET.saturating_sub(now.saturating_duration_since(start)))
    }

    /// Retire the current connection if its unfinished frame is overdue.
    /// Callers check this before reading, whatever woke them, so neither other
    /// activity nor a late fragment can extend the budget.
    pub fn expire(&mut self, now: Instant) -> bool {
        let expired = self.partial_remaining(now) == Some(Duration::ZERO);
        if expired {
            // The truncation error is expected; the caller reports the expiry.
            let _ = self.disconnect(self.token);
        }
        expired
    }

    /// Greet an admitted replacement before discarding the old partial frame.
    pub fn accept(&mut self, cid: u32, ready: &mut impl Write) -> io::Result<u64> {
        // A rejected peer or failed greeting must not replace the working link.
        if cid != HOST_CID {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "non-host vsock peer",
            ));
        }
        let token = self
            .token
            .checked_add(1)
            .ok_or_else(|| io::Error::other("session token exhausted"))?;
        ready.write_all(b"R")?;
        self.token = token;
        self.connected = true;
        self.framer = Framer::default();
        self.partial_since = None;
        Ok(token)
    }

    /// Return a replacement only after host admission and its R greeting.
    /// A rejected peer, failed greeting or drained accept queue leaves the
    /// existing session and its already-polled descriptor ready to service.
    pub fn admit<T: Write>(
        &mut self,
        candidate: io::Result<(T, u32)>,
    ) -> io::Result<Option<(T, u64)>> {
        // These admission outcomes do not invalidate the existing poll result.
        let (mut stream, cid) = match candidate {
            Ok(candidate) => candidate,
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::PermissionDenied | io::ErrorKind::WouldBlock
                ) =>
            {
                return Ok(None);
            }
            Err(error) => return Err(error),
        };

        // The successful greeting precedes all replacement state changes.
        match self.accept(cid, &mut stream) {
            Ok(token) => Ok(Some((stream, token))),
            // Wrong peers stay silent, so they cannot fill the diagnostics.
            Err(_) if cid != HOST_CID => Ok(None),
            Err(error) => {
                // Report only the fixed kind, never raw error or peer data.
                eprintln!("host greeting failed: {}", error.kind());
                Ok(None)
            }
        }
    }

    /// Submit bytes only from the current admitted connection.
    pub fn feed(
        &mut self,
        token: u64,
        bytes: &[u8],
        submit: impl FnMut(&[Observation<'_>]) -> io::Result<()>,
    ) -> io::Result<usize> {
        if !self.connected || token != self.token {
            return Err(io::ErrorKind::NotConnected.into());
        }
        let had_partial = self.framer.has_partial();
        let result = self.framer.feed(bytes, submit);

        // Only a new frame starts a budget; later fragments never extend it.
        if !self.framer.has_partial() {
            self.partial_since = None;
        } else if !had_partial || result.as_ref().is_ok_and(|completed| *completed > 0) {
            self.partial_since = Some(Instant::now());
        }
        result
    }

    /// End this connection, discarding incomplete bytes even on truncation.
    pub fn disconnect(&mut self, token: u64) -> io::Result<()> {
        if !self.connected || token != self.token {
            return Err(io::ErrorKind::NotConnected.into());
        }
        let result = self.framer.finish();
        self.connected = false;
        self.framer = Framer::default();
        self.partial_since = None;
        result
    }
}
