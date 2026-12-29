// SPDX-License-Identifier: MIT

//! Independent bounded producer and semantic consumer for port 5012 examples.

use std::io::{self, Read, Write};
use xetafs_direct_receiver::wire::{Framer, Identity, Observation};

/// Parse the small explicit example surface without loading user configuration.
fn main() -> io::Result<()> {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    match arguments.as_slice() {
        [command] if command == "consume" => consume(),
        [command] if command == "pair" => pair(),
        [command, node, inode, name] if command == "produce" || command == "send" => {
            let parse = |value: &str| {
                value.parse::<u64>().map_err(|_| {
                    io::Error::new(io::ErrorKind::InvalidInput, "invalid explicit identity")
                })
            };
            let parent = Identity {
                node: parse(node)?,
                inode: parse(inode)?,
            };
            if command == "produce" {
                produce(parent, name.as_bytes())
            } else {
                send_ready(
                    &mut io::stdin().lock(),
                    &mut io::stdout().lock(),
                    parent,
                    name.as_bytes(),
                )
            }
        }
        [command, flag, fd] if command == "identity" && flag == "--directory-fd" => identity(fd),
        _ => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "usage: direct-peer consume | pair | produce NODE INODE NAME | send NODE INODE NAME | identity --directory-fd N",
        )),
    }
}

/// Decode a redirected byte stream and print only semantic counts, never paths.
fn consume() -> io::Result<()> {
    let mut input = io::stdin().lock();
    let mut decoder = Framer::default();
    let mut chunk = [0; 997];
    loop {
        let count = input.read(&mut chunk)?;
        if count == 0 {
            return decoder.finish();
        }
        decoder.feed(&chunk[..count], |observations| {
            let loss = observations
                .iter()
                .filter(|item| matches!(item, Observation::Loss))
                .count();
            println!("batch observations={} loss={loss}", observations.len());
            Ok(())
        })?;
    }
}

/// Produce loss followed by a regular-name observation with unknown object IDs.
fn produce(parent: Identity, name: &[u8]) -> io::Result<()> {
    io::stdout()
        .lock()
        .write_all(&producer_frame(parent, name)?)
}

/// Wait for the peer's exact readiness byte, then send and flush one sample.
/// Both streams must be in blocking mode: EAGAIN is an error, never a retry,
/// so a nonblocking descriptor can fail before R or part way through a frame.
fn send_ready(
    input: &mut impl Read,
    output: &mut impl Write,
    parent: Identity,
    name: &[u8],
) -> io::Result<()> {
    // Validate the sample before waiting. The supplying socket/harness owns
    // connection, read and write timeouts; this example never discovers peers.
    let frame = producer_frame(parent, name)?;
    let mut greeting = [0];
    input.read_exact(&mut greeting)?;
    if greeting != *b"R" {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "wrong readiness byte",
        ));
    }

    // Never emit a byte until readiness succeeds. Surface failed writes/flush.
    output.write_all(&frame)?;
    output.flush()
}

/// Independent producer layout, intentionally not the receiver's wire encoder.
fn producer_frame(parent: Identity, name: &[u8]) -> io::Result<Vec<u8>> {
    if parent.node <= 1 || parent.inode == 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "explicit known directory identity required",
        ));
    }
    if name.is_empty()
        || name.len() > 255
        || matches!(name, b"." | b"..")
        || name.contains(&0)
        || name.contains(&b'/')
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid component",
        ));
    }

    // The first record is anonymous loss; the second has unknown object IDs.
    let body_len = 4 + 36 + 36 + name.len();
    let mut frame = vec![0; body_len + 4];
    frame[..4].copy_from_slice(&(body_len as u32).to_le_bytes());
    frame[4..8].copy_from_slice(&2_u32.to_le_bytes());
    frame[40] = 0x80;
    frame[44..52].copy_from_slice(&parent.node.to_le_bytes());
    frame[52..60].copy_from_slice(&parent.inode.to_le_bytes());
    frame[76] = 1;
    frame[78..80].copy_from_slice(&(name.len() as u16).to_le_bytes());
    frame[80..].copy_from_slice(name);
    Ok(frame)
}

/// Exercise readiness and fragmentation over an anonymous local socket pair.
#[cfg(unix)]
fn pair() -> io::Result<()> {
    use std::os::unix::net::UnixStream;
    use xetafs_direct_receiver::session::Sessions;

    let (mut producer, mut consumer) = UnixStream::pair()?;
    producer.set_read_timeout(Some(std::time::Duration::from_secs(2)))?;
    consumer.set_read_timeout(Some(std::time::Duration::from_secs(2)))?;
    let worker = std::thread::spawn(move || -> io::Result<()> {
        // This producer cannot send a frame until the consumer is ready.
        let mut ready = [0];
        producer.read_exact(&mut ready)?;
        if ready != *b"R" {
            return Err(io::Error::other("wrong readiness byte"));
        }
        let frame = producer_frame(Identity { node: 9, inode: 21 }, b"sample")?;
        for chunk in frame.chunks(7) {
            producer.write_all(chunk)?;
        }
        Ok(())
    });

    // CID 2 here is a model input. No real vsock admission is claimed.
    let mut sessions = Sessions::default();
    let token = sessions.accept(2, &mut consumer)?;
    let mut chunk = [0; 11];
    let mut seen = 0;
    loop {
        let count = consumer.read(&mut chunk)?;
        if count == 0 {
            break;
        }
        sessions.feed(token, &chunk[..count], |observations| {
            if observations.len() != 2 || observations[0] != Observation::Loss {
                return Err(io::Error::other("unexpected independent sample"));
            }
            seen += 1;
            Ok(())
        })?;
    }
    sessions.disconnect(token)?;
    worker
        .join()
        .map_err(|_| io::Error::other("producer thread failed"))??;
    if seen != 1 {
        return Err(io::Error::other("missing independent sample"));
    }
    println!("ready=R batches=1 observations=2 loss=1");
    Ok(())
}

/// Refuse to substitute a filesystem socket or a remote endpoint on Windows.
#[cfg(not(unix))]
fn pair() -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "pair example requires Unix",
    ))
}

/// Obtain a current directory identity without opening any host path.
#[cfg(target_os = "linux")]
fn identity(raw: &str) -> io::Result<()> {
    let fd = raw
        .parse::<i32>()
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid directory FD"))?;
    let identity = xetafs_direct_receiver::linux::directory_identity(fd)?;
    println!("{} {}", identity.node, identity.inode);
    Ok(())
}

/// Refuse to manufacture a FUSE identity on a different host platform.
#[cfg(not(target_os = "linux"))]
fn identity(_: &str) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "directory identity observation requires Linux",
    ))
}

#[cfg(test)]
mod tests {
    //! Stdio peer interoperability without opening any device or network.

    use super::*;

    /// Capture bytes and require an observable successful flush.
    #[derive(Default)]
    struct Output {
        /// Bytes written only after the readiness check.
        bytes: Vec<u8>,
        /// Whether the producer flushed its completed frame.
        flushed: bool,
        /// Simulate a closed transport while flushing.
        fail_flush: bool,
    }

    impl Write for Output {
        /// Keep all output for semantic validation by the independent decoder.
        fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
            self.bytes.extend_from_slice(bytes);
            Ok(bytes.len())
        }
        /// Report a completed flush or the requested transport failure.
        fn flush(&mut self) -> io::Result<()> {
            if self.fail_flush {
                return Err(io::ErrorKind::BrokenPipe.into());
            }
            self.flushed = true;
            Ok(())
        }
    }

    /// A real R admits a loss-first sample consumable by the semantic receiver.
    #[test]
    fn live_send_waits_for_ready_and_flushes() {
        let mut output = Output::default();
        send_ready(
            &mut &b"R"[..],
            &mut output,
            Identity { node: 9, inode: 21 },
            b"sample",
        )
        .unwrap();
        assert!(output.flushed);
        let mut calls = 0;
        Framer::default()
            .feed(&output.bytes, |observations| {
                assert_eq!(observations.len(), 2);
                assert_eq!(observations[0], Observation::Loss);
                calls += 1;
                Ok(())
            })
            .unwrap();
        assert_eq!(calls, 1);
    }

    /// Wrong or truncated readiness cannot publish even the length prefix.
    #[test]
    fn live_send_rejects_failed_greetings_without_output() {
        for greeting in [&b"X"[..], &b""[..]] {
            let mut output = Output::default();
            let mut input = greeting;
            assert!(
                send_ready(
                    &mut input,
                    &mut output,
                    Identity { node: 9, inode: 21 },
                    b"sample"
                )
                .is_err()
            );
            assert!(output.bytes.is_empty());
            assert!(!output.flushed);
        }
    }

    /// A buffered transport failure remains visible to the supplying harness.
    #[test]
    fn live_send_surfaces_failed_flush() {
        let mut output = Output {
            fail_flush: true,
            ..Output::default()
        };
        let error = send_ready(
            &mut &b"R"[..],
            &mut output,
            Identity { node: 9, inode: 21 },
            b"sample",
        )
        .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
        assert!(!output.flushed);
    }
}
