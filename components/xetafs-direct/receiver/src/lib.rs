// SPDX-License-Identifier: MIT

//! Standalone semantic receiver for the existing host directory-change stream.
//!
//! The stream supplies observations, never authority. The selected Direct
//! mount and native permissions remain authoritative at the local boundary.

pub mod local;
pub mod session;
pub mod wire;

#[cfg(target_os = "linux")]
pub mod linux;
