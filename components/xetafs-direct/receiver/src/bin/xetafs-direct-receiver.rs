// SPDX-License-Identifier: MIT

//! Fixed-port standalone Linux receiver, started with one explicit admin FD.

#[cfg(target_os = "linux")]
fn main() -> std::io::Result<()> {
    run()
}

#[cfg(not(target_os = "linux"))]
fn main() -> std::io::Result<()> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "the guest receiver requires Linux",
    ))
}

/// Hold one active host session and retire only that session on bad input.
#[cfg(target_os = "linux")]
fn run() -> std::io::Result<()> {
    use std::io::{self, Read, Write};
    use std::os::fd::AsRawFd;
    use std::time::Instant;
    use xetafs_direct_receiver::{linux, session::Sessions};

    // The supervisor supplies an inherited capability, never a peer path.
    let mut arguments = std::env::args().skip(1);
    if arguments.next().as_deref() != Some("--admin-fd") {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "usage: xetafs-direct-receiver --admin-fd N",
        ));
    }
    let fd = arguments
        .next()
        .and_then(|value| value.parse::<i32>().ok())
        .filter(|_| arguments.next().is_none())
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "invalid admin FD"))?;
    let mount = linux::AdminMount::take(fd)?;
    let listener = linux::listen()?;
    // The supervisor's readiness is independent of a quiet host feed. Reserve
    // stdout for this one fixed line and fail startup if it cannot be flushed.
    {
        let mut ready = io::stdout().lock();
        ready.write_all(b"READY\n")?;
        ready.flush()?;
    }
    let mut sessions = Sessions::default();
    let mut active: Option<(std::fs::File, u64)> = None;

    // Only a partial frame has a deadline. An idle healthy stream can wait.
    loop {
        // Round up so that a timed-out poll finds the deadline already passed.
        let timeout = sessions
            .partial_remaining(Instant::now())
            .map_or(-1, |left| left.as_millis() as i32 + 1);
        let mut polls = [
            libc::pollfd {
                fd: listener.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            },
            libc::pollfd {
                fd: active.as_ref().map_or(-1, |(file, _)| file.as_raw_fd()),
                events: libc::POLLIN,
                revents: 0,
            },
        ];
        // SAFETY: The initialized two-entry array lives for this bounded poll.
        let result =
            unsafe { libc::poll(polls.as_mut_ptr(), polls.len() as libc::nfds_t, timeout) };
        if result < 0 {
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error);
        }

        // Check the deadline on every turn, not only when poll times out: a busy
        // listener or late fragment must not extend it. Poll again afterwards,
        // since the second entry still describes the retired FD.
        if sessions.expire(Instant::now()) {
            active = None;
            eprintln!("host session ended: incomplete frame deadline");
            continue;
        }

        // A successful R greeting replaces the old link and its partial bytes.
        if polls[0].revents & libc::POLLIN != 0
            && let Some((file, token)) = sessions.admit(linux::accept(&listener))?
        {
            active = Some((file, token));
            // The prior poll's second entry cannot describe a replacement FD.
            continue;
        }
        if polls[0].revents & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL) != 0 {
            return Err(io::Error::other("guest listener failed"));
        }

        // Read one chunk per turn so reconnect admission cannot be starved.
        if polls[1].revents != 0 {
            let Some((file, token)) = active.as_mut() else {
                continue;
            };
            let token = *token;
            let mut bytes = [0; 16_384];
            let mut close = false;
            match file.read(&mut bytes) {
                Ok(0) => close = true,
                Ok(size) => {
                    let mut local_failure = None;
                    let result = sessions.feed(token, &bytes[..size], |observations| {
                        mount.submit(observations).map(|_| ()).inspect_err(|error| {
                            local_failure = Some(error.kind());
                        })
                    });
                    if local_failure.is_some() {
                        return result.map(|_| ());
                    }
                    close = result.is_err();
                }
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                    close =
                        polls[1].revents & (libc::POLLHUP | libc::POLLERR | libc::POLLNVAL) != 0;
                }
                Err(_) => close = true,
            }
            if close {
                let _ = sessions.disconnect(token);
                active = None;
                eprintln!("host session ended");
            }
        }
    }
}
