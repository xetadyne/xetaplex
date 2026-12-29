# Trying arbitration without a VM

This is a standalone Rust program. It uses standard input and output
as one connection, with diagnostics on standard error. It does not open
a listener, mount a filesystem or require privileges. Run the commands
from this directory with a Rust 2024 toolchain (tested with 1.100.1) and
the packages pinned in Cargo.lock available locally.

The broker keeps names in memory by default. On Unix it can instead use
files in a [host directory](#directory-backed-broker), so that guest
requests contend with other host processes.

```sh
cargo test --locked --offline
cargo build --locked --offline --bins
```

## In-memory broker

Run `cargo run --quiet --locked --offline --bin broker` with binary input
from a [version 1](../protocols/arbitration.md) bridge or a recorded session.
See the [pipe tests](tests/streams.rs) for a complete exchange. The broker
sends hello immediately, then pings once after the peer's hello. This
finite example accepts increasing request IDs as issued by the bridge.
It arbitrates `.lock` names on the example share `code`, answers `local`
for other valid names and refuses unknown shares and unsafe paths.
Outcomes release failed creations or retain successes for this connection.
Contention returns `busy`. Up to 256 pending and 1,024 total names fit.

Use one process per transcript. EOF discards every record. A fresh process
cannot complete a previous grant. The example imposes no wall-clock
deadlines on pipes. A production broker needs connection timers, durable
identity checks and reconciliation with its own storage. This mode never
creates host files.

## Directory-backed broker

Pass `--directory DIR` to arbitrate against files in an existing
directory. This example reserves a name for ten seconds while the shell
tries to create the same file:

```sh
frame() {
    printf '\000\000\000'
    printf "\\$(printf '%03o' "${#1}")"
    printf '\020%s' "$1"
}
locks=$(mktemp -d)
{
    frame '{"id":0,"method":"hello","params":{"protocol":1}}'
    frame '{"id":1,"result":{}}'
    frame '{"id":1,"method":"reserve","params":{"share":"code","path":"index.lock"}}'
    sleep 10
} | cargo run --quiet --locked --offline --bin broker -- \
    --directory "$locks" | tr -d '\000-\037' &
sleep 5
ls "$locks"
(set -C; : > "$locks/index.lock") || echo 'name is held'
wait
ls "$locks"
```

The first listing shows `index.lock` and the shell cannot create it. The
broker's JSON may appear with stray characters from the frame headers. The
pipe then closes without an outcome, so the second listing is empty.
Create `index.lock` before starting the broker and the verdict is
`exists` instead.

Each reservation creates an empty file with an atomic exclusive create.
The host filesystem picks the winner among this broker, other brokers and
any program that creates its lock files exclusively.

| Event | Reply or effect |
| --- | --- |
| File created | `granted` |
| Name already present, including a link or another broker's placeholder | `exists` |
| Name pending on this connection, or a limit reached | `busy` |
| Nested, hidden or otherwise unsafe `.lock` name | `refused` |
| Any other host error | `io` |
| Outcome with `created` true | File stays, even after the broker exits |
| Outcome with `created` false | Placeholder withdrawn |
| EOF or link error before an outcome | Placeholder withdrawn |

A lock name must be one filename of ASCII letters, digits, `.`, `_` and
`-` that starts with a letter or digit. Other valid names still receive
`local` and never reach the directory. The name limits above also apply.
An open file is held for each pending grant, so a low descriptor limit
can produce `io` before the pending limit is reached.

### Assumptions and limits

- Use a dedicated directory on a local filesystem. You must trust
  everyone who can write to it or rename it or its parents. The broker
  resolves its path once at startup.
- Before withdrawing a placeholder, the broker checks that the name still
  refers to the same empty file. A file that was replaced or written to
  is left alone. Unix has no operation to remove a file by identity, so a
  small window remains between the check and the removal. Other writers
  must not remove or replace a file they did not create.
- A disconnect frees the host name even if the guest did create its file
  and the outcome was lost. Exclusion ends with the connection.
- A broker stopped by a signal leaves its placeholders behind. Close its
  input to stop it cleanly. Otherwise remove leftover files by hand once
  no broker is using the directory.
- After a successful create, the empty host file records only that the
  name is taken. The broker does not copy contents or notice when the
  guest deletes its file. Remove the host file to free the name.
