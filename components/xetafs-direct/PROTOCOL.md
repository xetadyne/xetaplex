# Direct directory observations

This receiver serves developer Git and editor watchers on explicitly selected
Direct shares. Ordinary file operations stay on the ordinary FUSE path, while
one validated observation batch crosses one local boundary. A host export
grant and native filesystem permissions remain
authoritative. IDs, names and observation flags grant no access.

The receiver runs independently of xetafs. It listens on guest port 5012
and needs no host paths or mount discovery. The separate xetafsd bridge
uses guest port 5010 for exclusive-create arbitration.

## Startup and mount lifetime

The guest supervisor opens the selected private Direct base root
and deliberately passes its directory FD as `--admin-fd N` (N >= 3).
The supervisor owns mount and peer selection. The receiver duplicates that FD
with close-on-exec, closes its inherited copy and holds the duplicate until
exit. It checks directory and FUSE type and submits an empty valid V1 command
before opening its listener. A successful probe establishes ABI availability;
it does **not** prove that an arbitrary FUSE directory is the selected root.
The kernel must check administration authority, explicit Direct policy and
the exact base-root binding on every command. Routing must fail startup when
these root/control constraints cannot be established.

After the probe and successful listen, the receiver writes exactly `READY\n`
once to stdout and flushes it. A failed write fails startup. This indication
is for the guest supervisor, independent of the network `R` greeting; a quiet
device needs no active host session to become ready. Diagnostics use stderr
and include no peer names or record bytes. No later line is written to stdout.

Remounting requires a new process and fresh selected FD. No identity learned
on one export or mount is reused on another. There is no pathname fallback.

## Host stream

Listen only on Linux guest vsock port 5012. Accept only the kernel-reported
host CID 2. A peer cannot choose a mount, CID, command or path. Before replacing
the active link, write the single byte `R` (0x52) to the admitted new link.
A failed greeting or rejected peer leaves the old link intact. A successful
greeting discards the old link and every incomplete byte belonging to it.
Each new link has a fresh decoder. One link is active at a time.
If admission fails while the old link was also polled ready, service that old
link in the same turn. Only a successful replacement invalidates its poll
result. Rejected peers cannot repeatedly skip already-ready host observations.

The sender starts each connection with loss, then pending name observations.
The receiver decodes loss anywhere, without requiring a loss in every batch.
There are no acknowledgements, sequence IDs, replay or exactly-once promises.
An ordinary close, invalid frame or incomplete-frame deadline ends only that
link; the fixed listener can accept another host connection. Partial frames
have a five-second completion budget; healthy idle links have no deadline.

All host integers are little-endian. A u32 body length (4..65532) precedes
that exact body. The body starts with u32 count followed by count records:

| Field | Bytes |
| --- | ---: |
| Parent FUSE node ID | 8 |
| Parent guest-visible original inode | 8 |
| Object FUSE node ID | 8 |
| Object guest-visible original inode | 8 |
| Flags: present 1, directory 2; or loss alone 0x80 | 1 |
| Reserved zero | 1 |
| Raw name length | 2 |
| Raw single-component name | length |

Loss has four zero IDs, zero reserved and zero name length. Ordinary names
are 1..255 bytes, non-UTF-8 allowed, excluding slash, NUL, `.` and `..`.
Either ordinary flag can be clear independently. A wholly unknown identity
has both node and inode zero. A partial pair (only one half zero) cannot match
a live pair and must not be treated as wholly unknown. The receiver preserves
these hints without filling either half or resolving a host path. Validate
the full batch, count, names, flags and exact consumed length before any
submission.
Malformed or truncated input submits none of that batch. Already submitted
earlier complete batches are unaffected. At most one 65536-byte frame is
buffered; a peer count cannot request a larger allocation.

The [byte vectors](tests/observation-v1.txt) give accepted and rejected streams
and the local command for each accepted stream.

## Semantic local ABI V1

The receiver rebuilds a separate local allocation from validated semantic
observations. It never passes a network receive buffer to an ioctl.
Supported targets are little-endian Linux ARM64 and AMD64. The command is
`_IOW(0xd7, 0x13, header)` = `0x4010d713`, with a 16-byte header:

| Offset | Type | Meaning |
| ---: | --- | --- |
| 0 | u32 | Version 1 |
| 4 | u32 | Observation count, at most 1820 |
| 8 | u32 | Compact names area length |
| 12 | u32 | Reserved zero |

Exactly count 40-byte entries follow, then exactly names_len bytes. Total
allocation is at most 73728 bytes. Each entry is:

| Offset | Type | Meaning |
| ---: | --- | --- |
| 0,8,16,24 | u64 each | Parent node/inode, object node/inode |
| 32 | u32 | Name offset in compact names area |
| 36 | u16 | Name length |
| 38 | u8 | 0 absent, 1 present, 2 absent directory, 3 present directory, 4 loss |
| 39 | u8 | Reserved zero |

Offsets must equal the running name cursor, including for loss. Entries cannot
overlap names, leave gaps or name a path. Loss has all-zero IDs and length,
opcode 4, zero reserved and the current cursor. Its position in the batch is
preserved. There are no nested user pointers. The kernel copies and validates
the whole allocation before observing any names, then validates each parent
against the selected connection's live permitted child roots. Distinct known
ownership views may share one underlying parent identity; all matching views
receive the observation. Conflicting identities are ambiguous, rather than
an invitation to select an arbitrary view. The kernel ignores unknown,
stale, conflicting and synthetic-base parent identities. A wholly unknown
object pair may permit an ordinary single-name lookup under the local view's
existing permissions; a partial pair is never converted into that case.
An object hint cannot extend the grant or force a pathname lookup outside
those roots.

The ioctl returns a nonnegative count of matching ordinary observations,
independent of watcher fanout. Zero is valid for probe, loss or no match.
A count is diagnostic, not an acknowledgement to the producer and not proof
that any watcher consumed an event. Local command errors terminate the
receiver so the supervisor can diagnose a mount/ABI problem. Concurrent growth
of the mount list may return EAGAIN before any effect when it exceeds the
kernel's snapshot capacity. Any bounded retry belongs to that local snapshot
operation; the receiver adds no generic retry or replay of observation batches.

Loss marks a discontinuity. It cannot synthesize missed inotify events or
guarantee a replay. Consumers that need a correct listing must rescan through
their ordinary permitted filesystem access. Duplicate and coalesced hints,
renames as separate names and state changing again before delivery are normal.

## Identity acquisition and interoperability

The producer needs the guest-visible FUSE node/inode pair for an already-known
directory on the same connection. Never assume node equals inode or carry
numbers across remounts. `direct-peer identity --directory-fd N` independently
observes a held guest directory using `name_to_handle_at(AT_EMPTY_PATH |
AT_HANDLE_FID)` and `fstat`. It accepts only the retained stock FUSE format
0x81, exactly 12 bytes: native u32 high-node, low-node, generation. Generation
is not sent on the host stream. Other handle formats, unavailable
syscalls and synthetic root IDs fail clearly. The FD keeps the named directory
open during observation; the producer still needs a separately scoped mapping
from its own granted host export to that guest identity. This helper does not
discover that mapping or elevate permissions.

The example's Unix pair and file modes demonstrate framing and semantic
interoperation. They do not demonstrate kernel enforcement, actual host CID,
mount lifecycle or watcher delivery. The identity observer requires the
supported FUSE handle format and fails on other filesystems or formats.
For an actual harness-supplied full-duplex stream, `direct-peer send NODE
INODE NAME` reads one exact `R` byte from stdin before emitting the loss-first
sample to stdout. It checks the final flush. The supplying harness owns the
connection and read/write deadlines and must terminate a stalled example;
the example opens no socket, discovers no peer and has no timeout policy of
its own. A bad or short greeting emits no bytes.
