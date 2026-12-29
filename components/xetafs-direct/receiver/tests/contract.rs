// SPDX-License-Identifier: MIT

//! Contract checks for hostile framing, bounded sessions and semantic ABI.

use std::io::{self, Read, Write};
use std::time::{Duration, Instant};
use xetafs_direct_receiver::{
    local,
    session::{PARTIAL_BUDGET, Sessions},
    wire::{self, Entry, Framer, Identity, Observation},
};

/// Produce a representative entry with a wholly unknown object identity.
fn entry(name: &[u8]) -> Observation<'_> {
    Observation::Entry(Entry {
        parent: Identity { node: 9, inode: 21 },
        object: Identity::default(),
        exists: true,
        directory: false,
        name,
    })
}

/// Every possible two-part split preserves complete-batch observations.
#[test]
fn fragmented_and_coalesced_frames() {
    let expected = [Observation::Loss, entry(b"a\xff")];
    let frame = wire::encode(&expected).unwrap();
    for split in 0..=frame.len() {
        let mut framer = Framer::default();
        let mut calls = 0;
        let mut check = |observations: &[Observation<'_>]| {
            assert_eq!(observations, expected);
            calls += 1;
            Ok(())
        };
        framer.feed(&frame[..split], &mut check).unwrap();
        framer.feed(&frame[split..], &mut check).unwrap();
        framer.finish().unwrap();
        assert_eq!(calls, 1);
    }
    let mut many = frame.clone();
    many.extend_from_slice(&frame);
    let mut calls = 0;
    Framer::default()
        .feed(&many, |_| {
            calls += 1;
            Ok(())
        })
        .unwrap();
    assert_eq!(calls, 2);
}

/// A bad final record prevents submission of an earlier valid record.
#[test]
fn malformed_tail_is_atomic() {
    let mut frame = wire::encode(&[entry(b"first"), entry(b"second")]).unwrap();
    *frame.last_mut().unwrap() = b'/';
    let mut calls = 0;
    assert!(
        Framer::default()
            .feed(&frame, |_| {
                calls += 1;
                Ok(())
            })
            .is_err()
    );
    assert_eq!(calls, 0);
}

/// Reserved bits, counts, lengths, names and loss identities are validated.
#[test]
fn malformed_variants_are_rejected() {
    let good = wire::encode(&[entry(b"name")]).unwrap();
    for (offset, value) in [(4, 2), (40, 4), (41, 1), (42, 255), (44, 0), (44, b'/')] {
        let mut bad = good.clone();
        bad[offset] = value;
        assert!(
            Framer::default()
                .feed(&bad, |_| panic!("bad frame exposed"))
                .is_err()
        );
    }
    for name in [
        &b"."[..],
        &b".."[..],
        &b""[..],
        &b"x\0y"[..],
        &b"x/y"[..],
        &[b'x'; 256][..],
    ] {
        assert!(wire::encode(&[entry(name)]).is_err());
    }
    let mut loss = wire::encode(&[Observation::Loss]).unwrap();
    loss[8] = 1;
    assert!(
        Framer::default()
            .feed(&loss, |_| panic!("bad loss exposed"))
            .is_err()
    );
    let mut trailing = good;
    trailing.push(0);
    let length = (trailing.len() - 4) as u32;
    trailing[..4].copy_from_slice(&length.to_le_bytes());
    assert!(
        Framer::default()
            .feed(&trailing, |_| panic!("tail exposed"))
            .is_err()
    );
}

/// End-of-stream rejects every partial prefix or body with no submission.
#[test]
fn truncated_frame_dies_with_its_connection() {
    let frame = wire::encode(&[entry(b"file")]).unwrap();
    for end in 1..frame.len() {
        let mut framer = Framer::default();
        framer
            .feed(&frame[..end], |_| panic!("partial frame exposed"))
            .unwrap();
        assert_eq!(
            framer.finish().unwrap_err().kind(),
            io::ErrorKind::UnexpectedEof
        );
    }
}

/// Failed readiness is unable to replace a live connection.
struct BrokenReady;

impl Write for BrokenReady {
    /// Simulate a peer disappearing before receiving the readiness byte.
    fn write(&mut self, _: &[u8]) -> io::Result<usize> {
        Err(io::ErrorKind::BrokenPipe.into())
    }
    /// No buffering exists in this deliberately failed writer.
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// Only successful host greetings replace framing; tokens prevent stale reuse.
#[test]
fn readiness_replacement_reconnect_and_wrong_peer() {
    let frame = wire::encode(&[Observation::Loss, entry(b"x")]).unwrap();
    let mut sessions = Sessions::default();
    let mut ready = Vec::new();
    let old = sessions.accept(2, &mut ready).unwrap();
    assert_eq!(ready, b"R");
    sessions
        .feed(old, &frame[..7], |_| panic!("partial exposed"))
        .unwrap();
    assert!(sessions.accept(3, &mut ready).is_err());
    assert!(sessions.accept(2, &mut BrokenReady).is_err());
    let mut calls = 0;
    sessions
        .feed(old, &frame[7..], |_| {
            calls += 1;
            Ok(())
        })
        .unwrap();
    assert_eq!(calls, 1);
    sessions
        .feed(old, &frame[..5], |_| panic!("partial exposed"))
        .unwrap();
    let new = sessions.accept(2, &mut ready).unwrap();
    assert_ne!(new, old);
    assert!(
        sessions
            .feed(old, &frame, |_| panic!("stale stream exposed"))
            .is_err()
    );
    sessions
        .feed(new, &frame, |observations| {
            assert!(matches!(observations[0], Observation::Loss));
            Ok(())
        })
        .unwrap();
    sessions.disconnect(new).unwrap();
    assert!(
        sessions
            .feed(new, &frame, |_| panic!("closed stream exposed"))
            .is_err()
    );
}

/// Local ABI has independent layout, contiguous names and ordered loss markers.
#[test]
fn semantic_local_encoding() {
    let data = local::encode(&[entry(b"one"), Observation::Loss, entry(b"two")]).unwrap();
    assert_eq!(
        &data[..16],
        &[1, 0, 0, 0, 3, 0, 0, 0, 6, 0, 0, 0, 0, 0, 0, 0]
    );
    assert_eq!(data.len(), 16 + 3 * 40 + 6);
    assert_eq!(&data[136..], b"onetwo");
    assert_eq!(&data[48..56], &[0, 0, 0, 0, 3, 0, 1, 0]);
    assert_eq!(&data[56..88], &[0; 32]);
    assert_eq!(&data[88..96], &[3, 0, 0, 0, 0, 0, 4, 0]);
    assert_eq!(&data[128..136], &[3, 0, 0, 0, 3, 0, 1, 0]);
    assert_eq!(local::encode(&[]).unwrap().len(), 16);
}

/// Identity numbers remain observations; only the selected local mount matches.
#[test]
fn unknown_and_stale_identity_are_not_locally_invented() {
    let known = Identity { node: 9, inode: 21 };
    let mut deliveries = 0;
    for parent in [
        Identity::default(),
        Identity { node: 9, inode: 0 },
        Identity { node: 0, inode: 21 },
        Identity { node: 9, inode: 20 },
        known,
    ] {
        let observation = Observation::Entry(Entry {
            parent,
            object: Identity::default(),
            exists: true,
            directory: false,
            name: b"x",
        });
        let frame = wire::encode(&[observation]).unwrap();
        Framer::default()
            .feed(&frame, |observations| {
                // This model represents kernel matching, not a receiver ACL. The
                // actual kernel's cached identities and root checks need VM proof.
                assert_eq!(observations, [observation]);
                if let Observation::Entry(entry) = observations[0]
                    && entry.parent == known
                {
                    deliveries += 1;
                }
                Ok(())
            })
            .unwrap();
    }
    assert_eq!(deliveries, 1);
}

/// The maximum count does not trigger unbounded allocation from peer metadata.
#[test]
fn count_and_local_size_bounds() {
    let mut body = vec![0; 4];
    body.copy_from_slice(&u32::MAX.to_le_bytes());
    assert!(wire::decode(&body).is_err());
    assert!(local::encode(&vec![Observation::Loss; local::MAX_RECORDS + 1]).is_err());
    assert!(local::encode(&vec![entry(&[b'x'; 255]); 300]).is_err());
}

/// A memory-only full-duplex link, with no socket or device operations.
struct PendingLink {
    /// Already-ready host bytes that must remain serviceable after rejection.
    input: io::Cursor<Vec<u8>>,
    /// Readiness bytes emitted only for admitted peers.
    output: Vec<u8>,
    /// A disappearing candidate cannot receive the readiness greeting.
    fail_greeting: bool,
}

impl PendingLink {
    /// Supply fixed pending data without consulting user or filesystem state.
    fn new(bytes: Vec<u8>, fail_greeting: bool) -> Self {
        Self {
            input: io::Cursor::new(bytes),
            output: Vec::new(),
            fail_greeting,
        }
    }
}

impl Read for PendingLink {
    /// Return only the requested part of the already-pending host stream.
    fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
        self.input.read(bytes)
    }
}

impl Write for PendingLink {
    /// Model successful readiness or disappearance before its first byte.
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        if self.fail_greeting {
            return Err(io::ErrorKind::BrokenPipe.into());
        }
        self.output.write(bytes)
    }
    /// Memory writes have no buffered transport to flush.
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// Repeated rejected listener activity must not starve an already-ready host.
#[test]
fn rejected_admissions_leave_the_old_polled_link_serviceable() {
    // One complete pending frame per poll turn makes skipped service visible.
    let frame = wire::encode(&[entry(b"editor-save")]).unwrap();
    let mut sessions = Sessions::default();
    let mut original = PendingLink::new(frame.repeat(12), false);
    let token = sessions.accept(2, &mut original).unwrap();
    let mut active = (original, token);
    let mut delivered = 0;

    // Exercise the runtime's typed replacement result with both sources ready.
    // Only Some invalidates the old polled FD; every rejection falls through.
    for turn in 0..12 {
        let candidate = match turn % 4 {
            0 => Err(io::ErrorKind::PermissionDenied.into()),
            1 => Ok((PendingLink::new(Vec::new(), false), 3)),
            2 => Ok((PendingLink::new(Vec::new(), true), 2)),
            _ => Err(io::ErrorKind::WouldBlock.into()),
        };
        if let Some(replacement) = sessions.admit(candidate).unwrap() {
            active = replacement;
            continue;
        }

        // The actual decoder consumes the old link in this same poll turn.
        let mut chunk = vec![0; frame.len()];
        let count = active.0.read(&mut chunk).unwrap();
        assert_eq!(count, frame.len());
        let complete = sessions
            .feed(active.1, &chunk[..count], |observations| {
                assert_eq!(observations, [entry(b"editor-save")]);
                delivered += 1;
                Ok(())
            })
            .unwrap();
        assert_eq!(complete, 1);
        assert_eq!(delivered, turn + 1);
    }
    assert_eq!(active.0.output, b"R");
    sessions.disconnect(active.1).unwrap();
}

/// A successful greeting is the only result that invalidates the old poll FD.
#[test]
fn admitted_replacement_greets_before_it_retires_the_old_token() {
    let frame = wire::encode(&[entry(b"replacement")]).unwrap();
    let mut sessions = Sessions::default();
    let mut ready = Vec::new();
    let old = sessions.accept(2, &mut ready).unwrap();
    sessions
        .feed(old, &frame[..7], |_| panic!("partial exposed"))
        .unwrap();

    // Failed readiness must retain both the old token and its partial frame.
    assert!(
        sessions
            .admit(Ok((PendingLink::new(Vec::new(), true), 2)))
            .unwrap()
            .is_none()
    );
    sessions.feed(old, &frame[7..], |_| Ok(())).unwrap();
    sessions
        .feed(old, &frame[..7], |_| panic!("partial exposed"))
        .unwrap();

    // Successful replacement has already received R and starts a fresh decoder.
    let (replacement, new) = sessions
        .admit(Ok((PendingLink::new(Vec::new(), false), 2)))
        .unwrap()
        .unwrap();
    assert_eq!(replacement.output, b"R");
    assert_ne!(new, old);
    assert!(
        sessions
            .feed(old, &frame, |_| panic!("stale stream exposed"))
            .is_err()
    );
    assert_eq!(sessions.feed(new, &frame, |_| Ok(())).unwrap(), 1);
}

/// Busy admissions and late fragments cannot extend an unfinished frame.
/// Otherwise a stalled frame could hold the only host link indefinitely.
#[test]
fn partial_deadline_ignores_busy_admissions_and_late_fragments() {
    // Supply future instants instead of sleeping. Bracketing the first feed
    // bounds its internal start time, so both sides of the limit are exact.
    let frame = wire::encode(&[entry(b"late")]).unwrap();
    let last = frame.len() - 1;
    let mut sessions = Sessions::default();
    let token = sessions.accept(2, &mut io::sink()).unwrap();
    assert!(sessions.partial_remaining(Instant::now()).is_none());
    let before = Instant::now();
    sessions
        .feed(token, &frame[..7], |_| panic!("partial exposed"))
        .unwrap();
    let after = Instant::now();

    // Every turn has listener activity and one more byte of the same frame.
    for at in 7..last {
        let rejected = Ok((PendingLink::new(Vec::new(), false), 3));
        assert!(sessions.admit(rejected).unwrap().is_none());
        sessions
            .feed(token, &frame[at..=at], |_| panic!("partial exposed"))
            .unwrap();
    }

    // The original budget still applies, and its expiry refuses the late tail.
    assert!(!sessions.expire(before + PARTIAL_BUDGET - Duration::from_nanos(1)));
    assert!(sessions.expire(after + PARTIAL_BUDGET));
    assert_eq!(
        sessions
            .feed(token, &frame[last..], |_| panic!("late tail exposed"))
            .unwrap_err()
            .kind(),
        io::ErrorKind::NotConnected
    );

    // A replacement inherits no deadline, even from an unfinished old frame.
    let old = sessions.accept(2, &mut io::sink()).unwrap();
    sessions
        .feed(old, &frame[..7], |_| panic!("partial exposed"))
        .unwrap();
    let new = sessions.accept(2, &mut io::sink()).unwrap();
    assert!(!sessions.expire(Instant::now() + PARTIAL_BUDGET));
    assert_eq!(sessions.feed(new, &frame, |_| Ok(())).unwrap(), 1);
    assert!(sessions.partial_remaining(Instant::now()).is_none());
}
