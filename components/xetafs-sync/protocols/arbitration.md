# Exclusive-create arbitration, version 1

A process wants to create a lock file exclusively in a local replica. A
broker can reserve the same name in a second namespace before the local
attempt. The two filesystems remain independent. The protocol can report a
local-only decision, so it does not promise distributed mutual exclusion
during failures.

## Connection and framing

The host broker connects to the guest bridge on vsock port 5010. Both
immediately write a hello, then require a hello for protocol 1 within ten
seconds. Neither acknowledges the hello. Each frame consists of a four-byte
unsigned **big-endian** JSON length (1–65,536), one byte `0x10`, then exactly
that many UTF-8 bytes encoding one JSON object. The length excludes the kind.
Frame boundaries need not match reads. Close on malformed or truncated
frames, duplicate or unexpected keys at any level, incorrect types, unknown
methods, bad handshake or unsolicited replies.

A request or notification contains exactly `id`, `method` and `params`.
On each connection, each sender must use unsigned 64-bit IDs starting at
zero for `hello` and increasing strictly for subsequent requests and
notifications, including `ping`. End the session before wraparound.
Each direction has its own sequence. Each response echoes the request
ID with exactly one of `result` or `error`. Notifications have no response.

The bridge requires the broker's `hello` ID to be zero and each later
`ping` ID to be greater than the previous broker request ID. It echoes
an accepted `ping` ID. Reserve replies belong to the other ID space:
they can arrive out of order but must match outstanding requests.
The example broker requires bridge hello ID zero and strictly increasing
subsequent calls. It accepts a `ping` reply only for its pending ping.
A host receiver may be more tolerant; senders must still follow the
sequence rules above.

| Sender | Method | Exact params | Response |
| --- | --- | --- | --- |
| Both | `hello` | `{"protocol":1}` | None |
| Broker | `ping` | `{}` | `{"id":1,"result":{}}` for ping 1 |
| Bridge | `reserve` | `{"share":"code","path":"index.lock"}` | Decision below |
| Bridge | `outcome` | `{"request":2,"created":true}` | None |

The bridge sends `path` relative to the mount's configured `lockroot`. With
`lockroot=payload`, a create of `payload/index.lock` is sent as `index.lock`.
Names outside that directory are never sent. The broker must bind the connection and share independently to an authorized root, enforce
write and name policy, and safely resolve the relative path beneath that
root. Reject unsafe components and platform aliases. Never join an
untrusted path to a host path and use it without containment checks.

## Decisions and recovery

For reserve 2 the response looks like `{"id":2,"result":{"verdict":"granted"}}`
or `{"id":2,"error":{"code":"busy","message":"pending"}}`. Diagnostics
are opaque. Do not take action based on message text.

| Verdict or error code | Meaning |
| --- | --- |
| `granted` | Name reserved. Attempt local creation and report its result once. |
| `exists` | Name already present. Reject as existing. |
| `local` | Attempt locally without a reservation. |
| `deadline` | Broker ran out of time. Attempt locally. |
| `busy`, `refused`, `io` | Capacity or contention, refusal, or broker failure. Fail the attempt. |

Serialize competing decisions for the same name. Allow up to 256 unanswered
reserves per connection. Replies can arrive in any order. Only a grant
requires an outcome. Use a fresh ID and the granted request ID.
`created: true` confirms that the guest created the lower file and
attached it to the presentation under that grant. The subsequent
backing open can still fail. The result does not confirm that a caller
received a descriptor or wrote any data.
Use `created: false` if creation failed or the grant arrived after the
local waiter left. The latter can happen even when a local fallback
succeeded. Never infer that the name is absent from a false outcome.
Reconcile unfinished grants on disconnect. Only undo a placeholder if
its identity and continued ownership are established.
Never delete a replacement by name. Drop link state on reconnect. A stale
outcome cannot authorize changes on a new connection.

The reference timing profile gives the broker four seconds inside a
five-second local wait. A local timeout or disconnected bridge allows local
creation. The broker closes after ten seconds without an expected outcome.
After 15 seconds idle it pings and allows five seconds for the response.
Bound retries and restart the handshake on each new link.

The [sample broker](../examples/README.md) can reserve names in memory or
create real lock files in a dedicated directory.
The [frame corpus](../tests/guest-link-v1.jsonl)
records a case name, decoding endpoint, five header bytes and payload.
A well-formed envelope can still fail version, method or session checks.
