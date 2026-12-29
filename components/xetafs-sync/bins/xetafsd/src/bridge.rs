// SPDX-License-Identifier: GPL-2.0-only

//! Poll the device, host listener and current arbitration link together.

use crate::bridge_wire::{Decision, ErrorCode, Frames, Incoming, Params, invalid};
use crate::guest::{Lifecycle, Registered, ShareTable};
use crate::transport::{VsockListener, VsockStream};
use crate::upcall::{
    Record, UpcallDevice, VERDICT_ERROR, VERDICT_EXISTS, VERDICT_LOCAL, VERDICT_OK,
};
use serde_json::json;
use std::collections::HashMap;
use std::io;
use std::time::{Duration, Instant};

/// Session state never migrates when the host supplies a replacement stream.
struct Link {
    socket: VsockStream,
    frames: Frames,
    /// Handshake must complete within ten seconds of accept.
    hello: Option<Instant>,
    /// The sender's IDs for requests and notifications never repeat on a link.
    next_id: u64,
    /// Last broker request ID; replies use the separate guest ID space.
    peer_id: u64,
    /// Unanswered outgoing reserves, mapping wire request to kernel waiter.
    waiting: HashMap<u64, u64>,
    /// Delivered grants, mapping kernel outcome to original wire request.
    grants: HashMap<u64, u64>,
}

/// Device errors stop the guest helper; a peer failure only ends that link.
enum Failure {
    Device(io::Error),
    Link(io::Error),
}

impl From<io::Error> for Failure {
    fn from(error: io::Error) -> Self {
        Self::Link(error)
    }
}

impl Link {
    /// Queue the host handshake immediately after accepting the controlling CID.
    fn new(socket: VsockStream) -> io::Result<Self> {
        let mut frames = Frames::default();
        frames.hello()?;
        Ok(Self {
            socket,
            frames,
            hello: Some(Instant::now() + Duration::from_secs(10)),
            next_id: 1,
            peer_id: 0,
            waiting: HashMap::new(),
            grants: HashMap::new(),
        })
    }

    /// Local creates receive no late outcomes after the originating link closes.
    fn disconnect(self, device: &mut UpcallDevice) -> io::Result<()> {
        for id in self.waiting.into_values() {
            device.write_verdict(id, VERDICT_LOCAL)?;
        }
        crate::print_status("guest", "degraded", None);
        Ok(())
    }

    /// Assign a monotonic request or notification ID on this link.
    fn issue(&mut self) -> io::Result<u64> {
        let id = self.next_id;
        self.next_id = id
            .checked_add(1)
            .ok_or_else(|| invalid("guest link exhausted request IDs"))?;
        Ok(id)
    }

    /// Tell the broker exactly what a delivered grant did in the lower filesystem.
    fn outcome(&mut self, request: u64, created: bool) -> io::Result<()> {
        let id = self.issue()?;
        self.frames.queue(
            &json!({"id":id,"method":"outcome","params":{"request":request,"created":created}}),
        )
    }

    /// Forward one admitted kernel request, or return the verdict for a full link.
    fn reserve(
        &mut self,
        device: &mut UpcallDevice,
        kernel_id: u64,
        share: &str,
        path: &str,
    ) -> Result<(), Failure> {
        if self.waiting.len() >= 256 {
            device
                .write_verdict(kernel_id, VERDICT_ERROR)
                .map_err(Failure::Device)?;
            return Ok(());
        }
        let id = self.issue()?;
        self.waiting.insert(id, kernel_id);
        self.frames
            .queue(&json!({"id":id,"method":"reserve","params":{"share":share,"path":path}}))?;
        Ok(())
    }

    /// Parse responses only for this link; an expired kernel waiter refuses a late grant.
    fn incoming(&mut self, device: &mut UpcallDevice, message: Incoming) -> Result<(), Failure> {
        if self.hello.is_some() {
            if !matches!(message,Incoming::Request{id:0,method,params:Params::Hello{protocol:1}} if method=="hello")
            {
                return Err(invalid("expected protocol 1 hello").into());
            }
            self.hello = None;
            crate::print_status("guest", "connected", None);
            return Ok(());
        }
        let (wire, verdict) = match message {
            Incoming::Request {
                id,
                method,
                params: Params::Ping {},
            } if method == "ping" && id > self.peer_id => {
                self.peer_id = id;
                self.frames.queue(&json!({"id":id,"result":{}}))?;
                return Ok(());
            }
            Incoming::Success { id, result } => (
                id,
                match result.verdict {
                    Decision::Granted => VERDICT_OK,
                    Decision::Exists => VERDICT_EXISTS,
                    Decision::Local => VERDICT_LOCAL,
                },
            ),
            Incoming::Failure { id, error } => (
                id,
                if matches!(error.code, ErrorCode::Deadline) {
                    VERDICT_LOCAL
                } else {
                    VERDICT_ERROR
                },
            ),
            Incoming::Request { .. } => {
                return Err(invalid("unknown broker method or parameters").into());
            }
        };
        let id = self
            .waiting
            .remove(&wire)
            .ok_or_else(|| invalid("response for unknown reserve"))?;
        let delivered = device.write_verdict(id, verdict).map_err(Failure::Device)?;
        if verdict == VERDICT_OK {
            if delivered {
                self.grants.insert(id, wire);
            } else {
                self.outcome(wire, false)?;
            }
        }
        Ok(())
    }

    /// Read and write only what the socket can handle without blocking the kernel device.
    fn ready(&mut self, device: &mut UpcallDevice, events: i16) -> Result<(), Failure> {
        if events & libc::POLLIN != 0 {
            for message in self.frames.read(&mut self.socket)? {
                self.incoming(device, message)?;
            }
        }
        if events & libc::POLLOUT != 0 {
            self.frames.write(&mut self.socket)?;
        }
        if events & (libc::POLLHUP | libc::POLLERR | libc::POLLNVAL) != 0 {
            return Err(io::Error::from(io::ErrorKind::BrokenPipe).into());
        }
        Ok(())
    }
}

/// One upstream path, relative to the mount's lock root. A name outside it or
/// a non-UTF-8 name creates locally without disclosing the path to the host.
fn device_record(
    device: &mut UpcallDevice,
    shares: &ShareTable,
    link: Option<&mut Link>,
    record: Record,
) -> Result<(), Failure> {
    match record {
        Record::Outcome { id, created } => {
            if let Some(link) = link
                && let Some(request) = link.grants.remove(&id)
            {
                link.outcome(request, created)?;
            }
        }
        Record::Request(request) => {
            let Some((share, root)) = shares.get(&request.mount_id) else {
                device
                    .write_verdict(request.id, VERDICT_ERROR)
                    .map_err(Failure::Device)?;
                return Ok(());
            };
            let path = request
                .path
                .strip_prefix(root.as_bytes())
                .and_then(|p| p.strip_prefix(b"/"))
                .filter(|p| !p.is_empty())
                .and_then(|p| std::str::from_utf8(p).ok());
            if let (Some(path), Some(link)) = (path, link.filter(|l| l.hello.is_none())) {
                link.reserve(device, request.id, share, path)?;
            } else {
                device
                    .write_verdict(request.id, VERDICT_LOCAL)
                    .map_err(Failure::Device)?;
            }
        }
    }
    Ok(())
}

/// Map one pollfd result back to the guest link or the fatal device error.
fn handled(
    result: Result<(), Failure>,
    active: &mut Option<Link>,
    device: &mut UpcallDevice,
) -> io::Result<()> {
    match result {
        Ok(()) => Ok(()),
        Err(Failure::Device(error)) => Err(error),
        Err(Failure::Link(error)) => {
            eprintln!("xetafsd: ending broker link: {error}");
            if let Some(link) = active.take() {
                link.disconnect(device)?;
            }
            Ok(())
        }
    }
}

/// A ready descriptor reports its next operation through this poll entry.
fn pollfd(fd: i32, events: i16) -> libc::pollfd {
    libc::pollfd {
        fd,
        events,
        revents: 0,
    }
}

/// Service one accepted host; simultaneous requests and ping stay independent
/// of a slow response or a lower filesystem still doing a create.
pub(crate) fn run(
    device: &mut UpcallDevice,
    listener: &VsockListener,
    signals: &Lifecycle,
    mut registered: Registered,
    mut reload: impl FnMut(&mut UpcallDevice) -> io::Result<Registered>,
) -> io::Result<()> {
    let mut active: Option<Link> = None;
    loop {
        let socket = active.as_ref().map_or(pollfd(-1, 0), |l| {
            pollfd(
                l.socket.descriptor(),
                libc::POLLIN
                    | if l.frames.waiting_to_write() {
                        libc::POLLOUT
                    } else {
                        0
                    },
            )
        });
        let timeout = active.as_ref().and_then(|l| l.hello).map_or(-1, |end| {
            i32::try_from(end.saturating_duration_since(Instant::now()).as_millis())
                .unwrap_or(i32::MAX)
        });
        let mut fds = [
            pollfd(listener.descriptor(), libc::POLLIN),
            pollfd(device.descriptor(), libc::POLLIN),
            socket,
            pollfd(signals.descriptor(), libc::POLLIN),
        ];
        // SAFETY: poll receives exactly the four initialized entries of this array.
        let count = unsafe { libc::poll(fds.as_mut_ptr(), 4, timeout) };
        if count < 0 {
            let e = io::Error::last_os_error();
            if e.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(e);
        }
        if fds[3].revents & libc::POLLIN != 0 {
            if signals.terminate()? {
                return Ok(());
            }
            match reload(device) {
                Ok(next) => registered = next,
                Err(error) => eprintln!("xetafsd: rejected mount reload: {error}"),
            }
        }

        if active
            .as_ref()
            .and_then(|l| l.hello)
            .is_some_and(|end| Instant::now() >= end)
        {
            if let Some(old) = active.take() {
                old.disconnect(device)?;
            }
            continue;
        }
        if fds[0].revents & libc::POLLIN != 0
            && let Some(socket) = listener.accept_host()?
        {
            if let Some(old) = active.take() {
                old.disconnect(device)?;
            }
            active = Some(Link::new(socket)?);
            // Any socket readiness returned by this poll belonged to the previous link.
            continue;
        }
        if fds[1].revents & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL) != 0 {
            return Err(invalid("xetafs device closed"));
        }
        if fds[2].revents != 0
            && let Some(link) = &mut active
        {
            let result = link.ready(device, fds[2].revents);
            handled(result, &mut active, device)?;
        }
        if fds[1].revents & libc::POLLIN != 0 {
            // The creating process may have left after poll reported readiness.
            let Some(record) = device.record()? else {
                continue;
            };
            let result = device_record(device, &registered.shares, active.as_mut(), record);
            handled(result, &mut active, device)?;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::upcall::UpcallRequest;
    use std::io::Read as _;
    use std::os::unix::net::UnixStream;

    /// The broker sees names relative to the lock root. A sibling sharing the
    /// root's prefix, the root itself and any other path stay local.
    #[test]
    fn only_names_below_the_lock_root_reach_the_broker() {
        let (socket, _host) = UnixStream::pair().unwrap();
        let mut link = Link::new(VsockStream::test_stream(socket)).unwrap();
        link.hello = None;
        let (writer, mut reader) = UnixStream::pair().unwrap();
        let mut device = UpcallDevice::test_stream(writer);
        let shares = ShareTable::from([(7, ("code".to_owned(), "payload".to_owned()))]);

        // The first request is the only one inside the boundary.
        let paths: [&[u8]; 7] = [
            b"payload/nested/index.lock",
            b"payload",
            b"payload/",
            b"payload2/index.lock",
            b"other/payload/index.lock",
            b"index.lock",
            b"payload/\xfe.lock",
        ];
        for (id, path) in (1_u64..).zip(paths) {
            let record = Record::Request(UpcallRequest {
                id,
                mount_id: 7,
                path: path.to_vec(),
            });
            assert!(device_record(&mut device, &shares, Some(&mut link), record).is_ok());
        }
        assert_eq!(link.waiting, HashMap::from([(1, 1)]));

        // Exactly one reserve follows the hello, without the root's name.
        let mut output = Vec::new();
        link.frames.write(&mut output).unwrap();
        let mut frames = Frames::default();
        frames.hello().unwrap();
        frames
            .queue(&json!({
                "id": 1,
                "method": "reserve",
                "params": {"share": "code", "path": "nested/index.lock"}
            }))
            .unwrap();
        let mut wire = Vec::new();
        frames.write(&mut wire).unwrap();
        assert_eq!(output, wire);

        // Every other creator is released to the lower filesystem at once.
        drop(device);
        let mut verdicts = Vec::new();
        reader.read_to_end(&mut verdicts).unwrap();
        let mut expected = Vec::new();
        for id in 2_u64..=7 {
            expected.extend(id.to_ne_bytes());
            expected.push(VERDICT_LOCAL);
        }
        assert_eq!(verdicts, expected);
    }

    /// Hello starts the host sequence at zero; repeated or decreasing ping
    /// IDs cannot be echoed as a fresh host request on the same connection.
    #[test]
    fn hello_and_ping_ids_follow_the_host_sequence() {
        for bad in [0_u64, 1, 2] {
            // Keep both peers live so a rejected message cannot look like EOF.
            let (socket, _host) = UnixStream::pair().unwrap();
            let mut link = Link::new(VsockStream::test_stream(socket)).unwrap();
            let (writer, mut reader) = UnixStream::pair().unwrap();
            let mut device = UpcallDevice::test_stream(writer);
            let message = |value| serde_json::from_value(value).unwrap();

            // A nonzero hello fails before any request reaches the device.
            assert!(matches!(
                link.incoming(
                    &mut device,
                    message(json!({"id":1,"method":"hello","params":{"protocol":1}})),
                ),
                Err(Failure::Link(_))
            ));
            assert!(
                link.incoming(
                    &mut device,
                    message(json!({"id":0,"method":"hello","params":{"protocol":1}})),
                )
                .is_ok()
            );
            for id in [1_u64, 2] {
                assert!(
                    link.incoming(
                        &mut device,
                        message(json!({"id":id,"method":"ping","params":{}})),
                    )
                    .is_ok()
                );
            }
            assert!(matches!(
                link.incoming(
                    &mut device,
                    message(json!({"id":bad,"method":"ping","params":{}})),
                ),
                Err(Failure::Link(_))
            ));

            // Only accepted pings produce a pong, and none writes a verdict.
            let mut output = Vec::new();
            link.frames.write(&mut output).unwrap();
            let mut expected = Frames::default();
            expected.hello().unwrap();
            for id in [1_u64, 2] {
                expected.queue(&json!({"id":id,"result":{}})).unwrap();
            }
            let mut wire = Vec::new();
            expected.write(&mut wire).unwrap();
            assert_eq!(output, wire);
            drop(device);
            let mut verdicts = Vec::new();
            reader.read_to_end(&mut verdicts).unwrap();
            assert!(verdicts.is_empty());
        }
    }

    /// Reserve responses can complete in reverse order independently of
    /// increasing host ping IDs, which belong to a different sequence.
    #[test]
    fn reserve_replies_do_not_share_the_ping_sequence() {
        let (socket, _host) = UnixStream::pair().unwrap();
        let mut link = Link::new(VsockStream::test_stream(socket)).unwrap();
        let (writer, mut reader) = UnixStream::pair().unwrap();
        let mut device = UpcallDevice::test_stream(writer);
        let message = |value| serde_json::from_value(value).unwrap();

        // Use actual outstanding kernel waiters and known wire correlation.
        assert!(
            link.incoming(
                &mut device,
                message(json!({"id":0,"method":"hello","params":{"protocol":1}})),
            )
            .is_ok()
        );
        link.waiting.extend([(1, 21), (2, 22)]);
        for value in [
            json!({"id":7,"method":"ping","params":{}}),
            json!({"id":2,"result":{"verdict":"exists"}}),
            json!({"id":8,"method":"ping","params":{}}),
            json!({"id":1,"result":{"verdict":"local"}}),
        ] {
            assert!(link.incoming(&mut device, message(value)).is_ok());
        }
        assert!(link.waiting.is_empty());
        assert_eq!(link.peer_id, 8);

        // Device verdicts retain the kernel waiter IDs despite reply order.
        drop(device);
        let mut bytes = Vec::new();
        reader.read_to_end(&mut bytes).unwrap();
        let mut expected = 22_u64.to_ne_bytes().to_vec();
        expected.push(VERDICT_EXISTS);
        expected.extend(21_u64.to_ne_bytes());
        expected.push(VERDICT_LOCAL);
        assert_eq!(bytes, expected);
    }

    /// A frame with valid field types can still arrive in the wrong link
    /// state. The bridge closes that link before writing a kernel verdict.
    #[test]
    fn handshake_and_response_ids_are_checked_before_any_device_reply() {
        let corpus = include_str!("../../../tests/guest-link-v1.jsonl");
        let frames: Vec<(String, String, [u8; 5], String)> = corpus
            .lines()
            .map(|row| serde_json::from_str(row).unwrap())
            .collect();
        let frame = |name: &str| {
            let (_, _, header, body) = frames.iter().find(|row| row.0 == name).unwrap();
            let bytes = [header.as_slice(), body.as_bytes()].concat();
            Frames::default()
                .read(&mut bytes.as_slice())
                .unwrap()
                .pop()
                .unwrap()
        };
        for (name, ready) in [
            ("unavailable protocol", false),
            ("ping", false),
            ("unknown method", true),
            ("granted", true),
        ] {
            let (socket, _peer) = UnixStream::pair().unwrap();
            let mut link = Link::new(VsockStream::test_stream(socket)).unwrap();
            let (writer, mut reader) = UnixStream::pair().unwrap();
            let mut device = UpcallDevice::test_stream(writer);
            if ready {
                assert!(link.incoming(&mut device, frame("hello")).is_ok());
                assert!(link.incoming(&mut device, frame("ping")).is_ok());
            }
            assert!(
                matches!(link.incoming(&mut device, frame(name)),
                Err(Failure::Link(error)) if error.kind() == io::ErrorKind::InvalidData),
                "{name}"
            );
            drop(device);
            let mut verdict = Vec::new();
            reader.read_to_end(&mut verdict).unwrap();
            assert!(verdict.is_empty(), "{name}");
        }
    }
}
