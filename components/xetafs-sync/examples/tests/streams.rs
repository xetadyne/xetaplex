//! Exchange frames with the standalone broker. SPDX-License-Identifier: MIT

use serde_json::{Value, json};
use std::io::Write;
use std::process::{Command, Output, Stdio};

/// Use pipes only. All example transcripts fit in a single small pipe buffer.
fn run(program: &str, args: &[&str], input: &[u8]) -> Output {
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child.stdin.take().unwrap().write_all(input).unwrap();
    child.wait_with_output().unwrap()
}

/// Generate a new request without depending on a particular JSON member order.
fn request(value: Value) -> Vec<u8> {
    let bytes = serde_json::to_vec(&value).unwrap();
    let mut frame = (bytes.len() as u32).to_be_bytes().to_vec();
    frame.push(16);
    frame.extend(bytes);
    frame
}

/// Send an entire session, including the response to the broker's ping.
#[test]
fn arbitrate() {
    let hello = request(json!({"id":0,"method":"hello","params":{"protocol":1}}));
    let reserve =
        request(json!({"id":1,"method":"reserve","params":{"share":"code","path":"file.lock"}}));
    let mut input = hello.clone();
    input.extend(request(json!({"id":1,"result":{}})));
    input.extend(&reserve);
    let broker = env!("CARGO_BIN_EXE_broker");
    let result = run(broker, &[], &input);
    assert!(result.status.success());
    let mut expected = hello;
    expected.extend(request(json!({"id":1,"method":"ping","params":{}})));
    expected.extend(request(json!({"id":1,"result":{"verdict":"granted"}})));
    assert_eq!(result.stdout, expected);

    // Reusing a request ID is a link error even if the path is unchanged.
    input.extend(reserve);
    assert!(!run(broker, &[], &input).status.success());
}

/// Contend for real host files with live broker processes.
#[cfg(unix)]
mod directory {
    use super::{request, run};
    use serde_json::{Value, json};
    use std::fs::{self, File};
    use std::io::{ErrorKind, Read, Write};
    use std::path::{Path, PathBuf};
    use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};

    /// A dedicated directory unique to one test in this process.
    struct Scratch(PathBuf);

    impl Scratch {
        /// Fail rather than share a directory that already exists.
        fn new(test: &str) -> Self {
            let name = format!("broker-{}-{test}", std::process::id());
            let path = Path::new(env!("CARGO_TARGET_TMPDIR")).join(name);
            fs::create_dir(&path).unwrap();
            Self(path)
        }

        /// Locate a file in the directory.
        fn file(&self, name: &str) -> PathBuf {
            self.0.join(name)
        }
    }

    impl Drop for Scratch {
        /// Clean up after success and after a failed assertion.
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    /// The bridge's end of one live broker process.
    struct Peer {
        /// Broker process.
        child: Child,
        /// Closing this pipe disconnects the broker.
        input: ChildStdin,
        /// Frames from the broker.
        output: ChildStdout,
        /// Last call ID sent.
        last: u64,
    }

    impl Peer {
        /// Start a broker and complete the handshake and its ping.
        fn start(directory: &Path) -> Self {
            let mut child = Command::new(env!("CARGO_BIN_EXE_broker"))
                .arg("--directory")
                .arg(directory)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .spawn()
                .unwrap();
            let mut peer = Self {
                input: child.stdin.take().unwrap(),
                output: child.stdout.take().unwrap(),
                child,
                last: 0,
            };
            peer.send(json!({"id":0,"method":"hello","params":{"protocol":1}}));
            assert_eq!(peer.receive()["method"], "hello");
            assert_eq!(peer.receive()["method"], "ping");
            peer.send(json!({"id":1,"result":{}}));
            peer
        }

        /// Write one frame.
        fn send(&mut self, value: Value) {
            self.input.write_all(&request(value)).unwrap();
        }

        /// Wait for one frame.
        fn receive(&mut self) -> Value {
            let mut header = [0; 5];
            self.output.read_exact(&mut header).unwrap();
            let size = u32::from_be_bytes(header[..4].try_into().unwrap());
            let mut body = vec![0; size as usize];
            self.output.read_exact(&mut body).unwrap();
            serde_json::from_slice(&body).unwrap()
        }

        /// Reserve a name and return the verdict or the error code.
        fn reserve(&mut self, path: &str) -> String {
            self.last += 1;
            let id = self.last;
            self.send(json!({"id":id,"method":"reserve","params":{"share":"code","path":path}}));
            let reply = self.receive();
            assert_eq!(reply["id"], id);
            let answer = reply["result"]["verdict"].as_str();
            answer
                .or(reply["error"]["code"].as_str())
                .unwrap()
                .to_owned()
        }

        /// Finish the grant just received. A later reply proves it was handled.
        fn outcome(&mut self, created: bool) {
            let granted = self.last;
            self.last += 1;
            let id = self.last;
            self.send(
                json!({"id":id,"method":"outcome","params":{"request":granted,"created":created}}),
            );
            assert_eq!(self.reserve("unlocked"), "local");
        }

        /// Close the link, wait for exit and report whether it was clean.
        fn disconnect(mut self) -> bool {
            drop(self.input);
            self.child.wait().unwrap().success()
        }
    }

    /// An existing host file or link wins and is neither changed nor followed.
    #[test]
    fn existing_file_wins() {
        let scratch = Scratch::new("existing");
        let lock = scratch.file("index.lock");
        let target = scratch.file("target");
        fs::write(&lock, "host").unwrap();
        std::os::unix::fs::symlink(&target, scratch.file("link.lock")).unwrap();

        let mut peer = Peer::start(&scratch.0);
        assert_eq!(peer.reserve("index.lock"), "exists");
        assert_eq!(peer.reserve("link.lock"), "exists");
        assert!(peer.disconnect());
        assert_eq!(fs::read(&lock).unwrap(), b"host");
        assert!(!target.exists());
    }

    /// Only one of two brokers and this process can hold a name. Failure frees
    /// the name for the others and success keeps it past the winner's exit.
    #[test]
    fn processes_contend() {
        let scratch = Scratch::new("contend");
        let lock = scratch.file("index.lock");
        let mut first = Peer::start(&scratch.0);
        let mut second = Peer::start(&scratch.0);

        // A pending grant excludes every other host process.
        assert_eq!(first.reserve("index.lock"), "granted");
        assert_eq!(second.reserve("index.lock"), "exists");
        let error = File::create_new(&lock).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::AlreadyExists);

        // A failed guest create removes the placeholder.
        first.outcome(false);
        assert!(!lock.exists());

        // A successful guest create keeps the file after its broker exits.
        assert_eq!(second.reserve("index.lock"), "granted");
        second.outcome(true);
        assert!(second.disconnect());
        assert!(lock.exists());
        assert_eq!(first.reserve("index.lock"), "exists");

        // The host file is authoritative, so removing it frees the name.
        fs::remove_file(&lock).unwrap();
        assert_eq!(first.reserve("index.lock"), "granted");
        assert_eq!(first.reserve("index.lock"), "busy");
        assert!(first.disconnect());
    }

    /// Both a clean EOF and a link error withdraw unfinished grants.
    #[test]
    fn disconnect_releases() {
        let scratch = Scratch::new("disconnect");
        let lock = scratch.file("index.lock");
        for clean in [true, false] {
            let mut peer = Peer::start(&scratch.0);
            assert_eq!(peer.reserve("index.lock"), "granted");
            assert!(lock.exists());
            if !clean {
                peer.send(json!({"unexpected":true}));
            }
            assert_eq!(peer.disconnect(), clean);
            assert!(!lock.exists());
        }
    }

    /// Withdrawal leaves a file that another writer replaced or filled.
    #[test]
    fn other_writers_survive() {
        let scratch = Scratch::new("writers");
        let lock = scratch.file("index.lock");
        for replace in [true, false] {
            for report in [true, false] {
                let mut peer = Peer::start(&scratch.0);
                assert_eq!(peer.reserve("index.lock"), "granted");
                if replace {
                    fs::remove_file(&lock).unwrap();
                    File::create_new(&lock).unwrap();
                } else {
                    fs::write(&lock, "other").unwrap();
                }
                if report {
                    peer.outcome(false);
                }
                assert!(peer.disconnect());
                assert!(lock.exists());
                fs::remove_file(&lock).unwrap();
            }
        }
    }

    /// Names that are not single plain filenames never reach the filesystem.
    #[test]
    fn unsafe_names_are_refused() {
        let scratch = Scratch::new("names");
        let nested = scratch.file("nested");
        fs::create_dir(&nested).unwrap();
        let mut peer = Peer::start(&nested);
        for name in [
            "../x.lock",
            "/x.lock",
            "nested/x.lock",
            ".x.lock",
            "-x.lock",
            "x y.lock",
            "\u{e9}.lock",
        ] {
            assert_eq!(peer.reserve(name), "refused");
        }
        assert!(peer.disconnect());
        assert_eq!(fs::read_dir(&nested).unwrap().count(), 0);
        assert_eq!(fs::read_dir(&scratch.0).unwrap().count(), 1);
    }

    /// Bad arguments fail before the broker sends its hello.
    #[test]
    fn arguments() {
        let scratch = Scratch::new("arguments");
        let missing = scratch.file("missing");
        let file = scratch.file("file");
        fs::write(&file, "").unwrap();
        for args in [
            &["--directory"][..],
            &["--unknown", "x"],
            &["--directory", missing.to_str().unwrap()],
            &["--directory", file.to_str().unwrap()],
        ] {
            let result = run(env!("CARGO_BIN_EXE_broker"), args, &[]);
            assert!(!result.status.success());
            assert!(result.stdout.is_empty());
        }
    }
}
