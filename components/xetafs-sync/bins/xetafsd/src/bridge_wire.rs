// SPDX-License-Identifier: GPL-2.0-only

//! Guest framing and strict broker messages for xetafs protocol 1.

use serde::de::{MapAccess, Visitor, value::MapAccessDeserializer};
use serde::{Deserialize, Deserializer};
use serde_json::{Value, json};
use std::collections::VecDeque;
use std::io::{self, Read, Write};
use std::marker::PhantomData;

/// Kind of a JSON control frame.
const CONTROL: u8 = 0x10;
/// Maximum JSON payload in one control frame.
const LIMIT: usize = 65536;

/// A hello or ping names exactly the fields of that method. Untagged variants
/// preserve duplicate-member detection, including in the result and parameters.
#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
pub(crate) enum Incoming {
    /// A broker hello (only while handshaking) or ping (only when connected).
    Request {
        id: u64,
        method: String,
        params: Params,
    },
    /// The reply to a pending exclusive create.
    Success {
        id: u64,
        #[serde(deserialize_with = "reply_object")]
        result: Verdict,
    },
    /// A failed reserve. Only deadline means the replica may decide locally.
    Failure {
        id: u64,
        #[serde(deserialize_with = "reply_object")]
        error: Failure,
    },
}

/// Require named reply fields. Derived structs also accept positional
/// arrays by default. Forward the original map so duplicate fields still fail.
fn reply_object<'de, D, T>(input: D) -> Result<T, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    /// Only the map entry point delegates to the typed reply decoder.
    struct Object<T>(PhantomData<T>);

    impl<'de, T: Deserialize<'de>> Visitor<'de> for Object<T> {
        type Value = T;

        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("a reservation reply object")
        }

        fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<T, A::Error> {
            T::deserialize(MapAccessDeserializer::new(map))
        }
    }

    input.deserialize_map(Object(PhantomData))
}

/// The only two parameter shapes the host can send.
#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
pub(crate) enum Params {
    /// The peer announces its exact protocol revision.
    Hello { protocol: u64 },
    /// Liveness carries no additional fields.
    Ping {},
}

/// A successful host reply.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Verdict {
    /// The three results defined for a reservation.
    pub(crate) verdict: Decision,
}

/// String values accepted in a reserve response.
#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum Decision {
    Granted,
    Exists,
    Local,
}

/// A protocol error never makes its diagnostic text authoritative.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Failure {
    /// A known error code.
    pub(crate) code: ErrorCode,
    /// The host supplies a diagnostic, even when the guest only needs the code.
    #[serde(rename = "message")]
    _message: String,
}

/// Only these four errors are valid on this channel.
#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum ErrorCode {
    Refused,
    Busy,
    Deadline,
    Io,
}

/// A bounded full duplex link. Writes are accumulated as complete frames and
/// resumed at the unsent byte; a partial incoming frame stays across poll calls.
#[derive(Default)]
pub(crate) struct Frames {
    input: Vec<u8>,
    output: VecDeque<Vec<u8>>,
    sent: usize,
}

impl Frames {
    /// Encode the mandatory first frame.
    pub(crate) fn hello(&mut self) -> io::Result<()> {
        self.queue(&json!({"id":0,"method":"hello","params":{"protocol":1}}))
    }

    /// Queue one complete frame without blocking the device reader.
    pub(crate) fn queue(&mut self, value: &Value) -> io::Result<()> {
        let mut frame = vec![0; 5];
        serde_json::to_writer(&mut frame, value)?;
        let bytes = frame.len() - 5;
        if bytes > LIMIT || self.output.len() >= 512 {
            return Err(invalid("guest link output exceeded its bound"));
        }
        frame[..4].copy_from_slice(
            &u32::try_from(bytes)
                .map_err(io::Error::other)?
                .to_be_bytes(),
        );
        frame[4] = CONTROL;
        self.output.push_back(frame);
        Ok(())
    }

    /// Poll for writable events only when a frame is waiting.
    pub(crate) fn waiting_to_write(&self) -> bool {
        !self.output.is_empty()
    }

    /// Send queued frames in order until the socket would block.
    pub(crate) fn write(&mut self, socket: &mut impl Write) -> io::Result<()> {
        while let Some(frame) = self.output.front() {
            match socket.write(&frame[self.sent..]) {
                Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
                Ok(n) => {
                    self.sent += n;
                    if self.sent == frame.len() {
                        self.output.pop_front();
                        self.sent = 0;
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
                Err(e) => return Err(e),
            }
        }
        Ok(())
    }

    /// Read one available chunk, validating every complete message it carries.
    pub(crate) fn read(&mut self, socket: &mut impl Read) -> io::Result<Vec<Incoming>> {
        let mut chunk = [0; 8192];
        match socket.read(&mut chunk) {
            Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
            Ok(n) => self.input.extend_from_slice(&chunk[..n]),
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::Interrupted | io::ErrorKind::WouldBlock
                ) =>
            {
                return Ok(Vec::new());
            }
            Err(e) => return Err(e),
        }

        let mut start = 0;
        let mut messages = Vec::new();
        while let Some(header) = self.input.get(start..start + 5) {
            let size =
                u32::from_be_bytes(header[..4].try_into().expect("four length bytes")) as usize;
            if size == 0 || size > LIMIT || header[4] != CONTROL {
                return Err(invalid("invalid guest link frame header"));
            }
            let end = start + 5 + size;
            let Some(payload) = self.input.get(start + 5..end) else {
                break;
            };
            messages.push(serde_json::from_slice(payload)?);
            start = end;
        }
        self.input.drain(..start);
        Ok(messages)
    }
}

/// Frame or method errors close only the offending link.
pub(crate) fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Positional tuples must never stand in for named reservation replies.
    #[test]
    fn rejects_array_replies() {
        let mut accepted = Vec::new();
        for reply in [
            json!({"id": 1, "result": ["granted"]}),
            json!({"id": 2, "result": ["local"]}),
            json!({"id": 3, "error": ["deadline", "expired"]}),
            json!({"id": 4, "error": ["refused", "denied"]}),
        ] {
            let mut sender = Frames::default();
            sender.queue(&reply).unwrap();
            let mut bytes = Vec::new();
            sender.write(&mut bytes).unwrap();
            if Frames::default().read(&mut bytes.as_slice()).is_ok() {
                accepted.push(reply);
            }
        }
        assert!(accepted.is_empty(), "unexpected replies: {accepted:?}");
    }

    /// Duplicate or positional reply fields cannot bypass the map decoder.
    #[test]
    fn rejects_duplicate_and_unknown_reply_members() {
        for body in [
            r#"{"id":1,"result":{"verdict":"granted","verdict":"local"}}"#,
            r#"{"id":1,"result":{"verdict":"granted","extra":0}}"#,
            r#"{"id":1,"error":{"code":"io","code":"deadline","message":"x"}}"#,
            r#"{"id":1,"error":{"code":"io","message":"x","message":"y"}}"#,
            r#"{"id":1,"error":{"code":"io","message":"x","extra":0}}"#,
            r#"{"id":1,"result":[],"error":{"code":"io","message":"x"}}"#,
        ] {
            let mut bytes = u32::try_from(body.len()).unwrap().to_be_bytes().to_vec();
            bytes.push(CONTROL);
            bytes.extend_from_slice(body.as_bytes());
            assert!(Frames::default().read(&mut bytes.as_slice()).is_err());
        }
    }

    /// Each row names its receiving endpoints, exact header and UTF-8 body.
    /// Using the independent broker's corpus also checks guest encoder bytes.
    #[test]
    fn guest_link_vectors() {
        let corpus = include_str!("../../../tests/guest-link-v1.jsonl");
        for row in corpus.lines() {
            let (name, receiver, header, body): (String, String, [u8; 5], String) =
                serde_json::from_str(row).unwrap();
            let frame = [header.as_slice(), body.as_bytes()].concat();
            let accepted = Frames::default()
                .read(&mut frame.as_slice())
                .is_ok_and(|messages| messages.len() == 1);
            assert_eq!(
                accepted,
                matches!(receiver.as_str(), "bridge" | "both"),
                "{name}"
            );

            // A frame produced by the guest is read by the host.
            if matches!(receiver.as_str(), "broker" | "both") {
                let mut output = Frames::default();
                output.queue(&serde_json::from_str(&body).unwrap()).unwrap();
                let mut encoded = Vec::new();
                output.write(&mut encoded).unwrap();
                assert_eq!(encoded, frame, "{name}");
            }
        }
    }

    /// An interrupted header or payload remains buffered across independent
    /// poll turns, with every verdict correlated to the original wire ID.
    #[test]
    fn reads_partial_hello_and_coalesced_responses() {
        let mut send = Frames::default();
        send.hello().unwrap();
        send.queue(&json!({"id":1,"result":{"verdict":"granted"}}))
            .unwrap();
        send.queue(&json!({"id":2,"error":{"code":"deadline","message":"expired"}}))
            .unwrap();
        let mut data = Vec::new();
        assert!(send.waiting_to_write());
        send.write(&mut data).unwrap();
        assert!(!send.waiting_to_write());
        let mut recv = Frames::default();
        assert!(recv.read(&mut &data[..3]).unwrap().is_empty());
        let mut results = recv.read(&mut &data[3..]).unwrap().into_iter();
        assert!(
            matches!(results.next(), Some(Incoming::Request {id:0,method,params:Params::Hello {protocol:1}}) if method=="hello")
        );
        assert!(matches!(
            results.next(),
            Some(Incoming::Success {
                id: 1,
                result: Verdict {
                    verdict: Decision::Granted
                }
            })
        ));
        assert!(matches!(
            results.next(),
            Some(Incoming::Failure {
                id: 2,
                error: Failure {
                    code: ErrorCode::Deadline,
                    ..
                }
            })
        ));
        assert!(results.next().is_none());
    }
}
