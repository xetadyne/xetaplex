// SPDX-License-Identifier: MIT

//! Bounded, whole-batch decoding of the unchanged port 5012 format.

use std::io;

/// Maximum host body length, without its four-byte framing prefix.
pub const MAX_BODY: usize = 65_532;

/// Fixed host record size before its raw component bytes.
const RECORD_BYTES: usize = 36;

/// Filesystem identifiers scoped to one connection and mount lifetime.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub struct Identity {
    /// FUSE connection node identifier; zero with inode zero means unknown.
    pub node: u64,
    /// Original guest-visible inode number; zero with node zero means unknown.
    pub inode: u64,
}

/// One observed directory name, carrying no permission or path authority.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Entry<'a> {
    /// Observed parent directory identity, checked locally before delivery.
    pub parent: Identity,
    /// Observed object identity; both halves are zero when wholly unknown.
    pub object: Identity,
    /// Whether the name was present when observed.
    pub exists: bool,
    /// Whether the observed object was a directory.
    pub directory: bool,
    /// A single raw component, never a path or NUL-terminated string.
    pub name: &'a [u8],
}

/// A semantic observation borrowed from a fully validated frame.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Observation<'a> {
    /// Continuity has been lost; this carries no invented filesystem event.
    Loss,
    /// Observed state of one directory entry.
    Entry(Entry<'a>),
}

/// Report an invalid peer stream without echoing untrusted bytes or names.
pub fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

/// Validate the single-component rule independently of character encoding.
pub fn valid_name(name: &[u8]) -> bool {
    (1..=255).contains(&name.len())
        && !matches!(name, b"." | b"..")
        && !name.contains(&0)
        && !name.contains(&b'/')
}

/// Validate every record before returning any observations to a consumer.
pub fn decode(body: &[u8]) -> io::Result<Vec<Observation<'_>>> {
    // Bound the allocation using the bytes already in hand, never peer count.
    if !(4..=MAX_BODY).contains(&body.len()) {
        return Err(invalid("host frame length is out of bounds"));
    }
    let count = u32::from_le_bytes(body[..4].try_into().unwrap()) as usize;
    if count > (body.len() - 4) / RECORD_BYTES {
        return Err(invalid("host count exceeds frame contents"));
    }
    let mut observations = Vec::with_capacity(count);
    let mut rest = &body[4..];

    // Consume exactly the declared records, retaining only borrowed names.
    for _ in 0..count {
        let (head, tail) = rest
            .split_first_chunk::<RECORD_BYTES>()
            .ok_or_else(|| invalid("truncated host record"))?;
        let length = usize::from(u16::from_le_bytes([head[34], head[35]]));
        let (name, tail) = tail
            .split_at_checked(length)
            .ok_or_else(|| invalid("truncated host name"))?;
        let id = |offset| u64::from_le_bytes(head[offset..offset + 8].try_into().unwrap());
        let flags = head[32];
        let observation = if flags == 0x80 {
            if head[..32] != [0; 32] || head[33] != 0 || !name.is_empty() {
                return Err(invalid("invalid host loss record"));
            }
            Observation::Loss
        } else {
            if flags > 3 || head[33] != 0 || !valid_name(name) {
                return Err(invalid("invalid host entry record"));
            }
            Observation::Entry(Entry {
                parent: Identity {
                    node: id(0),
                    inode: id(8),
                },
                object: Identity {
                    node: id(16),
                    inode: id(24),
                },
                exists: flags & 1 != 0,
                directory: flags & 2 != 0,
                name,
            })
        };
        observations.push(observation);
        rest = tail;
    }
    if !rest.is_empty() {
        return Err(invalid("host frame has trailing bytes"));
    }
    Ok(observations)
}

/// Independently encode a producer's semantic observations into host frames.
pub fn encode(observations: &[Observation<'_>]) -> io::Result<Vec<u8>> {
    // Build a bounded body and validate components before adding their bytes.
    let mut body = Vec::new();
    let count = u32::try_from(observations.len()).map_err(|_| invalid("too many records"))?;
    body.extend_from_slice(&count.to_le_bytes());
    for observation in observations {
        let mut fields = [0_u8; RECORD_BYTES];
        let name = match observation {
            Observation::Loss => {
                fields[32] = 0x80;
                &[][..]
            }
            Observation::Entry(entry) => {
                if !valid_name(entry.name) {
                    return Err(invalid("invalid producer name"));
                }
                for (offset, value) in [
                    (0, entry.parent.node),
                    (8, entry.parent.inode),
                    (16, entry.object.node),
                    (24, entry.object.inode),
                ] {
                    fields[offset..offset + 8].copy_from_slice(&value.to_le_bytes());
                }
                fields[32] = u8::from(entry.exists) | (u8::from(entry.directory) << 1);
                fields[34..36].copy_from_slice(&(entry.name.len() as u16).to_le_bytes());
                entry.name
            }
        };
        if body.len() + fields.len() + name.len() > MAX_BODY {
            return Err(invalid("producer batch exceeds frame bound"));
        }
        body.extend_from_slice(&fields);
        body.extend_from_slice(name);
    }

    // Prefix the completed body once; no partial producer frame is returned.
    let mut frame = Vec::with_capacity(body.len() + 4);
    frame.extend_from_slice(&(body.len() as u32).to_le_bytes());
    frame.extend_from_slice(&body);
    Ok(frame)
}

/// One connection's incomplete frame, with a maximum of 65,536 buffered bytes.
#[derive(Default)]
pub struct Framer {
    /// Only the current frame, never a tail from a previous connection.
    bytes: Vec<u8>,
}

impl Framer {
    /// Whether a bounded frame still needs bytes from this connection.
    pub fn has_partial(&self) -> bool {
        !self.bytes.is_empty()
    }

    /// Consume arbitrary fragments and expose only completely valid batches.
    pub fn feed(
        &mut self,
        mut input: &[u8],
        mut submit: impl FnMut(&[Observation<'_>]) -> io::Result<()>,
    ) -> io::Result<usize> {
        let mut completed = 0;
        // Copy at most one frame, even when one read contains many frames.
        while !input.is_empty() {
            let target = if self.bytes.len() < 4 {
                4
            } else {
                let size = u32::from_le_bytes(self.bytes[..4].try_into().unwrap()) as usize;
                if !(4..=MAX_BODY).contains(&size) {
                    return Err(invalid("host frame length is out of bounds"));
                }
                size + 4
            };
            let amount = input.len().min(target - self.bytes.len());
            self.bytes.extend_from_slice(&input[..amount]);
            input = &input[amount..];
            if self.bytes.len() == target && target != 4 {
                let observations = decode(&self.bytes[4..])?;
                submit(&observations)?;
                self.bytes.clear();
                completed += 1;
            }
        }
        Ok(completed)
    }

    /// A clean close is allowed only between complete frames.
    pub fn finish(&self) -> io::Result<()> {
        if self.bytes.is_empty() {
            Ok(())
        } else {
            Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "truncated host frame",
            ))
        }
    }
}
