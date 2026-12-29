# Interfaces for xetafsd and xetafs

The bridge is a guest executable. It loads the selected module, mounts
presentations and exchanges messages over a Linux device and one
AF_VSOCK stream. The host broker connects to the guest listener. The host must
validate each request against its own grants. A guest-supplied name, ID or
path conveys no authority.

## Launch

Run `xetafsd guest --config FILE`. The JSON document has `version` 1, an
optional `module` path (required if the module needs loading), and a nonempty
`mounts` array. Each mount supplies distinct absolute `lower` and `mountpoint`
paths, a boolean `readOnly`, and the `options` string. Include one `own=dynamic`
or `own=fixed:UID:GID` option and one `canonical=UID:GID` option.

To arbitrate exclusive creates, add one `lockroot=NAME` option and one
`lockpaths=PATTERNS` option, and name a unique nonempty `share`. All three are
required together. Omit all three when locks are disabled. For example:

```json
{
  "lower": "/run/lower",
  "mountpoint": "/run/view",
  "readOnly": false,
  "options": "own=dynamic,canonical=1000:1000,lockroot=payload,lockpaths=*.lock",
  "share": "code"
}
```

`lockroot` names one directory directly below the mount root. It is 1 through
255 ASCII letters, digits, dots, underscores or hyphens, and is neither `.`
nor `..`. Only names below that directory are eligible for arbitration. With
the example above, `payload/index.lock` is eligible while `index.lock` and
`payload2/index.lock` are always created locally. The directory need not
exist when the mount is created. The module and bridge both read the root
from this option, and mountinfo reports it before `lockpaths`.
See bins/xetafsd/src/config.rs for the field grammar and tests.

## Startup, reload and shutdown

Read newline-delimited JSON from standard output. Diagnostics go to
standard error. Each status contains `"mode": "guest"` and a `state`.
The two mount statuses also include the absolute presentation `path`.

| State | Meaning |
| --- | --- |
| `module-ready` | The module is available. |
| `stack-mounted` | A presentation was mounted or found during setup. |
| `mount-registered` | The bridge registered a new or replaced presentation. |
| `listening` | The arbitration listener was bound on port 5010. |
| `connected` | The arbitration handshake succeeded. |
| `degraded` | The arbitration link closed. |

SIGHUP asks a serving bridge to reread the same configuration file and
refresh registration. On restart or reload the bridge mounts missing
presentations. It reuses an existing xetafs mount at `mountpoint` if its
recorded source matches `lower` and its `lockroot` in mountinfo matches the
configured one. A different source or `lockroot` there is an error, as is a
`lockroot` present on only one side. A reload refused for this reason leaves
the previous registrations in service.

The bridge applies `readOnly` and `options` only when creating a mount.
Apart from `lockroot`, it neither compares nor reapplies them on reuse. To
change either, the guest supervisor must unmount the old presentation and
have the bridge create it again. A successful reload alone does not make an
existing writable mount read-only.

A reload can report an error after mount operations have taken effect.
Do not assume it rolls back those operations or removes old mounts.
SIGTERM requests clean process exit. The guest supervisor manages
unmounting. A setup-only invocation can exit successfully after mounting
without emitting `listening`. Check exit status as well as the statuses
above.

## Device ABI 1

Open /dev/xetafs. Check the ABI via _IO('x', 0). Pass a mount directory
descriptor to _IO('x', 1) to obtain its mount ID. Device records use native
byte order. A packed header holds kind u8, three zero bytes, mount ID u32
and request ID u64. Both IDs must be nonzero.

- A type 1 request appends u16 length and a mount-relative name of that
  length, 2 through 4096 bytes including one terminating zero.
- A type 2 outcome appends a signed 32-bit lower create result. Zero means
  success. A negative value is the error.
- Write a packed request ID u64 followed by verdict u8. Values 0, 1, 2 and
  3 mean granted, exists, error and local respectively.

## Connecting a host

The bridge accepts only the controlling host CID. A mount set without
lock-enabled presentations can finish setup and exit without a listener.
Only a lock-enabled mount can register with the device.

| Interface | Use | Connection |
| --- | --- | --- |
| [Arbitration](protocols/arbitration.md) | Reserve a lock name across replicas | 5010, framed JSON |

Only a lock request below the configured `lockroot` with a nonempty UTF-8
relative path can travel to the broker. Other names remain local. To try
the protocol without loading a module, see the
[standalone broker](examples/README.md).
