// SPDX-License-Identifier: MIT

//! Independent encoding for the selected Direct administrative observation ABI.

use crate::wire::{Observation, invalid, valid_name};
use std::io;

/// Version of the typed local observation operation.
pub const ABI_VERSION: u32 = 1;

/// Largest accepted number of typed observations in one local submission.
pub const MAX_RECORDS: usize = 1_820;

/// Largest complete local buffer, including its header and compact names.
pub const MAX_BYTES: usize = 73_728;

/// Local fixed-header width, also encoded in the ioctl command number.
pub const HEADER_BYTES: usize = 16;

/// Local typed-observation width before the separately packed name area.
pub const ENTRY_BYTES: usize = 40;

/// Build local ABI bytes from semantic values, without retaining host framing.
pub fn encode(observations: &[Observation<'_>]) -> io::Result<Vec<u8>> {
    // Check every name and the natural whole-batch bounds before allocating.
    if observations.len() > MAX_RECORDS {
        return Err(invalid("too many local observations"));
    }
    let mut names_len = 0;
    for observation in observations {
        if let Observation::Entry(entry) = observation {
            if !valid_name(entry.name) {
                return Err(invalid("invalid local observation name"));
            }
            names_len += entry.name.len();
        }
    }
    let names_start = HEADER_BYTES + ENTRY_BYTES * observations.len();
    if names_start + names_len > MAX_BYTES {
        return Err(invalid("local observation buffer exceeds bound"));
    }
    let mut output = vec![0; names_start + names_len];
    output[..4].copy_from_slice(&ABI_VERSION.to_le_bytes());
    output[4..8].copy_from_slice(&(observations.len() as u32).to_le_bytes());
    output[8..12].copy_from_slice(&(names_len as u32).to_le_bytes());

    // Use a running cursor: names cannot overlap or leave unexplained gaps.
    let mut cursor = 0;
    for (index, observation) in observations.iter().enumerate() {
        let offset = HEADER_BYTES + index * ENTRY_BYTES;
        output[offset + 32..offset + 36].copy_from_slice(&(cursor as u32).to_le_bytes());
        match observation {
            Observation::Loss => output[offset + 38] = 4,
            Observation::Entry(entry) => {
                for (field, value) in [
                    (0, entry.parent.node),
                    (8, entry.parent.inode),
                    (16, entry.object.node),
                    (24, entry.object.inode),
                ] {
                    output[offset + field..offset + field + 8]
                        .copy_from_slice(&value.to_le_bytes());
                }
                output[offset + 36..offset + 38]
                    .copy_from_slice(&(entry.name.len() as u16).to_le_bytes());
                output[offset + 38] = u8::from(entry.exists) | (u8::from(entry.directory) << 1);
                output[names_start + cursor..names_start + cursor + entry.name.len()]
                    .copy_from_slice(entry.name);
                cursor += entry.name.len();
            }
        }
    }
    Ok(output)
}
