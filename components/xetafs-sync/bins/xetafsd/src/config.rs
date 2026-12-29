// SPDX-License-Identifier: GPL-2.0-only

//! Versioned configuration written by the guest agent for xetafs.

use serde::Deserialize;
use std::collections::HashSet;
use std::io;
use std::path::{Component, Path, PathBuf};

/// The complete mount generation, validated before any filesystem change.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Config {
    /// Kernel interface and mount schema version.
    version: u8,
    /// Agent-selected module for the running kernel, when it needs loading.
    pub module: Option<PathBuf>,
    /// All presentations, in their installation order.
    pub mounts: Vec<Mount>,
}

/// A lower directory and the presentation that the agent publishes.
#[derive(Clone, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct Mount {
    /// The guest's verified lower directory.
    pub lower: PathBuf,
    /// Directory where the presentation is mounted.
    pub mountpoint: PathBuf,
    /// Ownership and the optional lock root and patterns, in kernel mount syntax.
    pub options: String,
    /// Whether the presentation itself is mounted read-only.
    pub read_only: bool,
    /// The share whose lock names may be sent to the host.
    pub share: Option<String>,
}

impl Mount {
    /// The one directory whose names are arbitrated, read from the same option
    /// the module receives so that both sides apply the same boundary.
    pub fn lock_root(&self) -> Option<&str> {
        self.options
            .split(',')
            .find_map(|item| item.strip_prefix("lockroot="))
    }
}

impl Config {
    /// Check every entry before the caller loads or mounts anything.
    pub fn validate(&self) -> io::Result<()> {
        let invalid = |detail| io::Error::new(io::ErrorKind::InvalidData, detail);
        if self.version != 1 || self.mounts.is_empty() {
            return Err(invalid("xetafs needs version 1 and at least one mount"));
        }
        let mut paths = HashSet::new();
        let mut shares = HashSet::new();
        for mount in &self.mounts {
            for path in [&mount.lower, &mount.mountpoint] {
                if !path.is_absolute()
                    || path.components().any(|part| part == Component::ParentDir)
                    || !paths.insert(path)
                {
                    return Err(invalid("mount paths must be distinct absolute paths"));
                }
            }
            let mut root = false;
            let mut locks = false;
            let mut own = false;
            let mut canonical = false;
            for item in mount.options.split(',') {
                match item.split_once('=') {
                    Some(("own", value))
                        if !own
                            && (value == "dynamic"
                                || value.strip_prefix("fixed:").is_some_and(owner_pair)) =>
                    {
                        own = true;
                    }
                    Some(("canonical", value)) if !canonical && owner_pair(value) => {
                        canonical = true;
                    }
                    Some(("lockroot", name)) if !root && root_name(name) => {
                        root = true;
                    }
                    Some(("lockpaths", patterns)) if !locks && lock_patterns(patterns) => {
                        locks = true;
                    }
                    _ => return Err(invalid("invalid or repeated xetafs mount option")),
                }
            }
            if !own || !canonical {
                return Err(invalid("own and canonical mount options are required"));
            }
            match (&mount.share, root, locks) {
                (None, false, false) => {}
                (Some(share), true, true) if !share.is_empty() && shares.insert(share) => {}
                _ => {
                    return Err(invalid(
                        "a unique share, lockroot and lockpaths are required together",
                    ));
                }
            }
        }
        Ok(())
    }
}

/// Both IDs must be decimal and map to an unsigned Linux ID other than -1.
fn owner_pair(value: &str) -> bool {
    let valid = |s: &str| {
        !s.is_empty()
            && s.bytes().all(|b| b.is_ascii_digit())
            && s.parse::<u32>().is_ok_and(|n| n != u32::MAX)
    };
    value
        .split_once(':')
        .is_some_and(|(uid, gid)| valid(uid) && valid(gid))
}

/// Match the module's grammar for one directory directly below the mount root.
fn root_name(value: &str) -> bool {
    (1..=255).contains(&value.len())
        && !matches!(value, "." | "..")
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

/// Match the module's byte grammar and setup-time limits.
fn lock_patterns(value: &str) -> bool {
    value.len() <= 1024
        && value.split(':').count() <= 32
        && value.split(':').all(|pattern| {
            let name = pattern.strip_prefix('*').unwrap_or(pattern);
            (1..=64).contains(&name.len())
                && name
                    .bytes()
                    .all(|b| b >= 0x20 && !matches!(b, b'/' | b',' | b':' | b'*' | b'\\' | 0x7f))
        })
}

/// Read the agent's already-opened regular file, without following a final link.
#[cfg(target_os = "linux")]
pub(crate) fn load(path: &Path) -> io::Result<Config> {
    use std::os::unix::fs::OpenOptionsExt;
    let file = std::fs::File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    if !file.metadata()?.is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "guest config must be a regular file",
        ));
    }
    let config: Config = serde_json::from_reader(file)?;
    config.validate()?;
    Ok(config)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// A binding is accepted only together with its lock root and patterns.
    #[test]
    fn checks_the_entire_request_before_mounting() {
        // Validation uses the native path grammar. The fixture uses absolute
        // paths on every test host, including Windows.
        let root = std::env::temp_dir();
        let entry = json!({
            "lower": root.join("lower"),
            "mountpoint": root.join("upper"),
            "options": "own=dynamic,canonical=1000:1000,lockroot=payload,lockpaths=*.lock",
            "readOnly": false,
            "share": "s"
        });
        let validate = |mounts| {
            serde_json::from_value::<Config>(json!({"version":1,"mounts":mounts}))
                .map_err(io::Error::other)
                .and_then(|c| c.validate())
        };
        let config: Config = serde_json::from_value(
            json!({"version":1,"module":"/kernel/xetafs.ko","mounts":[entry]}),
        )
        .unwrap();
        assert_eq!(
            config.module.as_deref(),
            Some(Path::new("/kernel/xetafs.ko"))
        );
        assert!(!config.mounts[0].read_only);
        assert_eq!(config.mounts[0].lock_root(), Some("payload"));
        assert!(validate(json!([entry])).is_ok());
        assert!(validate(json!([entry, entry])).is_err());
        for (key, value) in [
            ("options", "own=dynamic,canonical=3:4"),
            (
                "options",
                "own=dynamic,canonical=3:4,lockroot=payload,lockpaths=a:**b",
            ),
            ("share", ""),
            ("unknown", "field"),
        ] {
            let mut bad = entry.clone();
            bad[key] = json!(value);
            assert!(validate(json!([bad])).is_err(), "{key}: {value}");
        }

        // A mount without locks needs no share, and a share needs locks.
        let mut local = entry.clone();
        local["options"] = json!("own=dynamic,canonical=3:4");
        local.as_object_mut().unwrap().remove("share");
        assert!(validate(json!([local])).is_ok());
        local["options"] = entry["options"].clone();
        assert!(validate(json!([local])).is_err());
    }

    /// The root is one plain directory name, given once and only with patterns.
    /// The module applies the same rules, so a bad value fails before mounting.
    #[test]
    fn lock_root_is_one_safe_component_paired_with_patterns() {
        let root = std::env::temp_dir();
        let accepts = |locks: &str| {
            let config: Config = serde_json::from_value(json!({
                "version": 1,
                "mounts": [{
                    "lower": root.join("lower"),
                    "mountpoint": root.join("upper"),
                    "options": format!("own=dynamic,canonical=3:4,{locks}"),
                    "readOnly": false,
                    "share": "s"
                }]
            }))
            .unwrap();
            config.validate().is_ok()
        };

        // Option order is free, and dots are ordinary bytes within a name.
        let longest = "a".repeat(255);
        for name in ["payload", ".payload", "...", "a-b_c.1", &longest] {
            assert!(
                accepts(&format!("lockroot={name},lockpaths=*.lock")),
                "{name}"
            );
        }
        assert!(accepts("lockpaths=*.lock,lockroot=payload"));

        // Reject anything that is not exactly one unescaped component.
        let too_long = "a".repeat(256);
        for name in [
            "", ".", "..", "/", "/payload", "payload/", "a/b", "../a", "a b", "a:b", "a=b", "a\\b",
            "a\0b", "a\nb", "é", &too_long,
        ] {
            assert!(
                !accepts(&format!("lockroot={name},lockpaths=*.lock")),
                "{name:?}"
            );
        }

        // Reject an incomplete pair, a missing value and a repeated option.
        for locks in [
            "lockpaths=*.lock",
            "lockroot=payload",
            "lockroot,lockpaths=*.lock",
            "lockroot=payload,lockroot=payload,lockpaths=*.lock",
            "lockroot=payload,lockroot=other,lockpaths=*.lock",
        ] {
            assert!(!accepts(locks), "{locks}");
        }
    }
}
