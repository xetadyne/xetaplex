//! Single-session exclusive-create broker. SPDX-License-Identifier: MIT
//!
//! Names live in memory by default. With `--directory DIR` they are files in
//! a trusted, dedicated host directory, contended for with other processes.

use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};

/// Maximum JSON bytes per frame.
const MAX_BYTES: usize = 65_536;
/// Cap unfinished reservations on this connection.
const PENDING: usize = 256;
/// Limit retained names in the example even after successful creates.
const NAMES: usize = 1024;

/// Only the bridge sends these three methods.
#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
enum Method {
    /// Advertise the protocol version.
    Hello,
    /// Try to acquire an exclusive name.
    Reserve,
    /// Resolve a prior grant.
    Outcome,
}

/// Preserve fields until deserialization so duplicate keys cannot collapse.
#[derive(Deserialize)]
#[serde(deny_unknown_fields, untagged)]
enum Message {
    /// A call or notification from the bridge.
    Call {
        /// Sender's new request number.
        id: u64,
        /// Determines the required parameter shape.
        method: Method,
        /// Exact parameter object.
        params: Parameters,
    },
    /// Response to the broker's liveness probe.
    Pong {
        /// ID of the outstanding ping.
        id: u64,
        /// No result fields are permitted.
        result: Empty,
    },
}

/// Require an object. A plain unit-like struct could accept an empty array.
#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum Empty {
    /// The ping response contains an object with zero properties.
    Object {},
}

/// Decode each object against the exact set of allowed properties.
#[derive(Deserialize)]
#[serde(deny_unknown_fields, untagged)]
enum Parameters {
    /// Negotiate the link before accepting any name.
    Version {
        /// Protocol number.
        protocol: u64,
    },
    /// Request an exclusive name in an authorized share.
    Name {
        /// Untrusted share label.
        share: String,
        /// Relative path within the share.
        path: String,
    },
    /// Report a lower create.
    Completion {
        /// ID of the original granted request.
        request: u64,
        /// True only on successful creation.
        created: bool,
    },
}

/// An empty host file that this process created exclusively.
struct Placeholder {
    /// Location directly inside the dedicated directory.
    path: PathBuf,
    /// Holding the file open keeps its inode number from being reused.
    file: File,
}

impl Placeholder {
    /// Let the filesystem pick one winner. Exclusive creation never follows a
    /// symbolic link at the final component and never truncates a file.
    fn create(directory: &Path, name: &str) -> io::Result<Self> {
        let path = directory.join(name);
        let file = File::create_new(&path)?;
        Ok(Self { path, file })
    }

    /// Remove the file unless another writer has replaced, filled or removed it.
    /// Unix cannot unlink by identity, so writers must not replace the name
    /// between this check and the removal.
    fn withdraw(self) -> io::Result<()> {
        if untouched(&self.file, &self.path)? {
            fs::remove_file(&self.path)?;
        }
        Ok(())
    }
}

/// Report whether the path still names this same file and it is still empty.
#[cfg(unix)]
fn untouched(file: &File, path: &Path) -> io::Result<bool> {
    use std::os::unix::fs::MetadataExt;

    let current = match fs::symlink_metadata(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        result => result?,
    };
    let held = file.metadata()?;
    Ok(current.dev() == held.dev() && current.ino() == held.ino() && current.len() == 0)
}

/// Directory mode is rejected at startup where file identity is unavailable.
#[cfg(not(unix))]
fn untouched(_file: &File, _path: &Path) -> io::Result<bool> {
    Ok(false)
}

/// A granted name whose outcome has not arrived.
struct Grant {
    /// Name from the reserve request.
    path: String,
    /// Host file holding the name, in directory mode only.
    host: Option<Placeholder>,
}

/// State for a single peer, discarded on disconnect.
#[derive(Default)]
struct Session {
    /// The example accepts the bridge's increasing call IDs.
    last: Option<u64>,
    /// Until the ping is answered, the broker can still process calls.
    ping: bool,
    /// Unfinished grants are withdrawn on disconnect.
    pending: BTreeMap<u64, Grant>,
    /// Successful creates. These decide `exists` in memory mode and only count
    /// toward the name limit in directory mode, where the host files decide.
    created: BTreeSet<String>,
    /// Trusted directory for host files, or none for memory mode.
    directory: Option<PathBuf>,
}

/// Accept one plain ASCII filename that starts with a letter or digit. This
/// excludes separators, hidden files and names that resemble shell options.
fn flat(name: &str) -> bool {
    name.starts_with(|first: char| first.is_ascii_alphanumeric())
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
}

/// Report invalid input without reflecting any guest-controlled strings.
fn invalid() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "invalid broker input")
}

/// Bound allocation before reading the JSON. EOF between messages is clean.
fn read(input: &mut impl Read) -> io::Result<Option<Message>> {
    let mut header = [0; 5];
    if input.read(&mut header[..1])? == 0 {
        return Ok(None);
    }
    input.read_exact(&mut header[1..])?;
    let size = u32::from_be_bytes(header[..4].try_into().unwrap()) as usize;
    if header[4] != 16 || !(1..=MAX_BYTES).contains(&size) {
        return Err(invalid());
    }
    let mut bytes = vec![0; size];
    input.read_exact(&mut bytes)?;
    serde_json::from_slice(&bytes)
        .map(Some)
        .map_err(|_| invalid())
}

/// Write one complete frame, flushing before waiting for another message.
fn send(out: &mut impl Write, value: Value) -> io::Result<()> {
    let mut frame = vec![0, 0, 0, 0, 16];
    serde_json::to_writer(&mut frame, &value)?;
    let size = frame.len() - 5;
    if size > MAX_BYTES {
        return Err(invalid());
    }
    frame[..4].copy_from_slice(&(size as u32).to_be_bytes());
    out.write_all(&frame)?;
    out.flush()
}

impl Session {
    /// Model a host which shares only "code" and arbitrates .lock names.
    fn acquire(&mut self, id: u64, share: &str, path: String) -> Value {
        if share != "code"
            || path.len() > 4095
            || path.contains(['\0', '\\'])
            || path
                .split('/')
                .any(|part| matches!(part, "" | "." | "..") || part.len() > 255)
        {
            return json!({"id":id,"error":{"code":"refused","message":"outside example scope"}});
        }
        if !path.ends_with(".lock") {
            return json!({"id":id,"result":{"verdict":"local"}});
        }
        if self.directory.is_some() && !flat(&path) {
            return json!({"id":id,"error":{"code":"refused","message":"outside example scope"}});
        }
        if self.directory.is_none() && self.created.contains(&path) {
            return json!({"id":id,"result":{"verdict":"exists"}});
        }

        // Keep the decision and the insertion serialized in this loop.
        if self.pending.len() >= PENDING
            || self.created.len() + self.pending.len() >= NAMES
            || self.pending.values().any(|held| held.path == path)
        {
            return json!({"id":id,"error":{"code":"busy","message":"unavailable"}});
        }

        // In directory mode, atomic creation decides between host processes.
        let attempt = match &self.directory {
            Some(directory) => Placeholder::create(directory, &path).map(Some),
            None => Ok(None),
        };
        let host = match attempt {
            Ok(host) => host,
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                return json!({"id":id,"result":{"verdict":"exists"}});
            }
            Err(error) => {
                eprintln!("host create failed: {}", error.kind());
                return json!({"id":id,"error":{"code":"io","message":"host create failed"}});
            }
        };
        self.pending.insert(id, Grant { path, host });
        json!({"id":id,"result":{"verdict":"granted"}})
    }

    /// Withdraw every unfinished grant, continuing past individual failures.
    fn release(&mut self) -> io::Result<()> {
        let mut result = Ok(());
        while let Some((_, grant)) = self.pending.pop_first() {
            if let Some(host) = grant.host {
                result = result.and(host.withdraw());
            }
        }
        result
    }

    /// Discard unsolicited replies and invalid method/parameter pairs by closing.
    fn handle(&mut self, message: Message) -> io::Result<Option<Value>> {
        match message {
            Message::Pong {
                id: 1,
                result: Empty::Object {},
            } if self.ping => {
                self.ping = false;
                Ok(None)
            }
            Message::Call { id, method, params } if self.last.is_some_and(|last| id > last) => {
                self.last = Some(id);
                match (method, params) {
                    (Method::Reserve, Parameters::Name { share, path }) => {
                        Ok(Some(self.acquire(id, &share, path)))
                    }
                    (Method::Outcome, Parameters::Completion { request, created }) => {
                        let grant = self.pending.remove(&request).ok_or_else(invalid)?;
                        if created {
                            // The host file stays behind and only its handle closes.
                            self.created.insert(grant.path);
                        } else if let Some(host) = grant.host {
                            host.withdraw()?;
                        }
                        Ok(None)
                    }
                    _ => Err(invalid()),
                }
            }
            _ => Err(invalid()),
        }
    }

    /// Answer messages until EOF. Calls and responses have independent ID spaces.
    fn converse(&mut self, input: &mut impl Read, out: &mut impl Write) -> io::Result<()> {
        while let Some(message) = read(input)? {
            if let Some(reply) = self.handle(message)? {
                send(out, reply)?;
            }
        }
        Ok(())
    }
}

/// Start a clean session and exercise ping immediately after the hello.
fn serve(
    input: &mut impl Read,
    out: &mut impl Write,
    directory: Option<PathBuf>,
) -> io::Result<()> {
    send(
        out,
        json!({"id":0,"method":"hello","params":{"protocol":1}}),
    )?;
    let Some(Message::Call {
        id: 0,
        method: Method::Hello,
        params: Parameters::Version { protocol: 1 },
    }) = read(input)?
    else {
        return Err(invalid());
    };
    let mut session = Session {
        last: Some(0),
        ping: true,
        directory,
        ..Session::default()
    };
    send(out, json!({"id":1,"method":"ping","params":{}}))?;

    // Release unfinished grants after a clean EOF and after a link error.
    let result = session.converse(input, out);
    let released = session.release();
    result.and(released)
}

/// Resolve the trusted directory once, before exchanging any message.
fn dedicated(path: &Path) -> io::Result<PathBuf> {
    if !cfg!(unix) {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "directory mode requires Unix",
        ));
    }
    let directory = fs::canonicalize(path)?;
    if !directory.is_dir() {
        return Err(io::ErrorKind::NotADirectory.into());
    }
    Ok(directory)
}

/// Run a single stream with no listener.
fn main() -> io::Result<()> {
    let mut args = env::args_os().skip(1);
    let directory = match (args.next(), args.next(), args.next()) {
        (None, ..) => None,
        (Some(flag), Some(path), None) if flag == "--directory" => {
            Some(dedicated(Path::new(&path))?)
        }
        _ => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "usage: broker [--directory DIR]",
            ));
        }
    };
    serve(&mut io::stdin().lock(), &mut io::stdout().lock(), directory)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Supply no more than one byte per read.
    struct Fragmented<'a>(&'a [u8]);

    impl Read for Fragmented<'_> {
        fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
            let n = buf.len().min(1);
            self.0.read(&mut buf[..n])
        }
    }

    /// Decode the broker's outbound frames independently of the message schema.
    fn replies(wire: &[u8]) -> Vec<Value> {
        let mut data = wire;
        let mut result = Vec::new();
        while !data.is_empty() {
            let size = u32::from_be_bytes(data[..4].try_into().unwrap()) as usize;
            assert_eq!(data[4], 16);
            result.push(serde_json::from_slice(&data[5..size + 5]).unwrap());
            data = &data[size + 5..];
        }
        result
    }

    /// Check the grant lifecycle, contention, recovery and ID scoping.
    #[test]
    fn dialogue() {
        let mut stream = Vec::new();
        send(
            &mut stream,
            json!({"id":0,"method":"hello","params":{"protocol":1}}),
        )
        .unwrap();
        let reserve = |id: u64| json!({"id":id,"method":"reserve","params":{"share":"code","path":"index.lock"}});
        let finish = |id: u64, request: u64, created: bool| json!({"id":id,"method":"outcome","params":{"request":request,"created":created}});
        for message in [
            reserve(1),
            json!({"id":1,"result":{}}),
            reserve(2),
            finish(3, 1, false),
            reserve(4),
            finish(5, 4, true),
            reserve(6),
        ] {
            send(&mut stream, message).unwrap();
        }
        let mut wire = Vec::new();
        serve(&mut Fragmented(&stream), &mut wire, None).unwrap();
        let result = replies(&wire);
        assert_eq!(result.len(), 6);
        assert_eq!(result[0]["params"]["protocol"], 1);
        assert_eq!(result[1]["method"], "ping");
        assert_eq!(result[2], json!({"id":1,"result":{"verdict":"granted"}}));
        assert_eq!(result[3]["error"]["code"], "busy");
        assert_eq!(result[4]["result"]["verdict"], "granted");
        assert_eq!(result[5]["result"]["verdict"], "exists");

        // A grant cannot be completed twice or carried to another connection.
        send(&mut stream, finish(7, 4, true)).unwrap();
        assert!(serve(&mut stream.as_slice(), &mut Vec::new(), None).is_err());
        let mut next = Vec::new();
        send(
            &mut next,
            json!({"id":0,"method":"hello","params":{"protocol":1}}),
        )
        .unwrap();
        send(&mut next, finish(1, 4, true)).unwrap();
        assert!(serve(&mut next.as_slice(), &mut Vec::new(), None).is_err());
    }

    /// A fresh hello uses zero and only the pending ping accepts a reply.
    #[test]
    fn hello_and_pong_ids_are_scoped() {
        for hello_id in [1_u64, u64::MAX] {
            let mut input = Vec::new();
            send(
                &mut input,
                json!({"id":hello_id,"method":"hello","params":{"protocol":1}}),
            )
            .unwrap();
            assert!(serve(&mut input.as_slice(), &mut Vec::new(), None).is_err());
        }

        // A pong neither advances nor borrows the bridge's call sequence.
        let mut state = Session {
            last: Some(0),
            ping: true,
            ..Session::default()
        };
        let message = |value| serde_json::from_value(value).unwrap();
        assert!(state.handle(message(json!({"id":2,"result":{}}))).is_err());
        assert!(
            state
                .handle(message(json!({"id":1,"result":{}})))
                .unwrap()
                .is_none()
        );
        assert_eq!(state.last, Some(0));
        assert!(state.handle(message(json!({"id":1,"result":{}}))).is_err());
    }

    /// Unknown shares, malformed names, local-only paths and overload are distinct.
    #[test]
    fn policy() {
        let mut state = Session::default();
        for (share, path) in [
            ("other", "x.lock"),
            ("code", "../x.lock"),
            ("code", "/x.lock"),
            ("code", "a//b.lock"),
        ] {
            assert_eq!(
                state.acquire(1, share, path.into())["error"]["code"],
                "refused"
            );
        }
        assert_eq!(
            state.acquire(2, "code", "a".into())["result"]["verdict"],
            "local"
        );
        for id in 1..=PENDING as u64 {
            assert_eq!(
                state.acquire(id, "code", format!("a/{id}.lock"))["result"]["verdict"],
                "granted"
            );
        }
        assert_eq!(
            state.acquire(300, "code", "last.lock".into())["error"]["code"],
            "busy"
        );
    }

    /// Reject malformed envelopes and duplicate keys before dispatch.
    #[test]
    fn malformed() {
        for bad in [
            r#"{"id":1,"id":2,"result":{}}"#,
            r#"{"id":2,"method":"reserve","params":{"path":"a","path":"b","share":"code"}}"#,
            r#"{"id":1,"result":{"unused":1}}"#,
            r#"{"id":1,"result":[]}"#,
            r#"{"id":0,"method":"hello","params":[1]}"#,
            r#"{"id":2,"method":"reserve","params":["code","x.lock"]}"#,
        ] {
            let mut bytes = (bad.len() as u32).to_be_bytes().to_vec();
            bytes.push(16);
            bytes.extend_from_slice(bad.as_bytes());
            assert!(read(&mut bytes.as_slice()).is_err());
        }
        for bad in [
            &[0, 0, 0, 0, 16][..],
            &[0, 1, 0, 1, 16],
            &[0, 0, 0, 9, 16, 123],
            &[0, 0, 0, 1, 17, 0],
        ] {
            assert!(read(&mut &bad[..]).is_err());
        }
    }
}
