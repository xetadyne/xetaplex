// SPDX-License-Identifier: GPL-2.0-only

//! Linux guest process that installs xetafs presentations, brokers their
//! exclusive creates across synchronized replicas.

#[cfg(target_os = "linux")]
mod bridge;
#[cfg(any(target_os = "linux", test))]
mod bridge_wire;
#[cfg(any(target_os = "linux", test))]
mod config;
#[cfg(target_os = "linux")]
mod guest;
#[cfg(target_os = "linux")]
mod transport;
#[cfg(any(target_os = "linux", test))]
mod upcall;

use std::ffi::OsStr;
use std::path::Path;
use std::process::ExitCode;

/// Start the guest supervisor with the agent's private configuration path.
fn main() -> ExitCode {
    let mut args = std::env::args_os().skip(1);
    let path = match (args.next(), args.next(), args.next(), args.next()) {
        (Some(mode), Some(flag), Some(path), None)
            if mode == OsStr::new("guest") && flag == OsStr::new("--config") =>
        {
            path
        }
        _ => {
            eprintln!("usage: xetafsd guest --config PATH");
            return ExitCode::from(2);
        }
    };
    if let Err(error) = run(Path::new(&path)) {
        eprintln!("xetafsd: {error}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}

/// Load the Linux module and serve its guest links until termination.
#[cfg(target_os = "linux")]
fn run(path: &Path) -> std::io::Result<()> {
    guest::run(path)
}

/// Report the guest-only executable's operating-system requirement.
#[cfg(not(target_os = "linux"))]
fn run(_path: &Path) -> std::io::Result<()> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "xetafsd requires a Linux guest",
    ))
}

/// Emit an agent-readable status for a completed guest setup or link step.
#[cfg(target_os = "linux")]
fn print_status(mode: &str, state: &str, path: Option<&Path>) {
    let mut status = serde_json::json!({"mode":mode,"state":state});
    if let Some(path) = path {
        status["path"] = serde_json::json!(path);
    }
    println!("{status}");
}
