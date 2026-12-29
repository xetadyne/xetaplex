# Architecture

The two components present directories inside a Linux guest in different ways.
A guest can use either one or both.

| | xetafs Synchronized | xetafs Direct |
| --- | --- | --- |
| File data | A directory on guest storage | A host directory through virtiofs |
| Kernel source here | One stacking filesystem module | A replacement for the FUSE and virtiofs modules |
| Guest program | `xetafsd` | `xetafs-direct-receiver` |
| Message from the host | Verdicts on exclusive creates | Hints about directory changes |
| Guest vsock port | 5010 | 5012 |
| When the host is silent | Creates continue locally | File access continues without hints |

## What this repository contains

The modules and services run inside the guest. This tree also includes
standalone host examples. Supply the kernel and production host services
separately.

| Included source | Supplied separately |
| --- | --- |
| `xetafs.ko` | Stock Linux kernel, headers and other drivers |
| `fuse.ko` and `virtiofs.ko`, from Linux 7.3.11 with [Direct patches](components/xetafs-direct/patches/README.md) | The rest of the Linux source |
| `xetafsd` and `xetafs-direct-receiver` | Guest startup policy and service supervision |
| Protocols, test vectors and example peers | Production broker, observation producer and virtiofs server |
| Build scripts and input records | Packages, toolchains and the build machine |
| | Any program that synchronizes guest storage with a host |

The kernel build applies the Direct patches before compiling FUSE and
virtiofs. It uses the same kernel tree to build xetafs. The
[origin record](components/xetafs-direct/ORIGIN.md) compares them with upstream.
The [license manifest](LICENSES.md) covers each path.

## xetafs Synchronized

```mermaid
flowchart LR
  subgraph guest[Linux guest]
    app[Application]
    subgraph kernel[Kernel]
      xetafs[xetafs.ko]
      lower[(Lower directory)]
    end
    bridge[xetafsd]
  end
  subgraph host[Host, supplied separately]
    broker[Broker]
    names[(Reserved names)]
  end
  app -->|file operations| xetafs
  xetafs -->|all file data| lower
  xetafs <-->|/dev/xetafs| bridge
  broker <-->|vsock 5010| bridge
  broker --- names
```

File contents travel through the lower directory, outside the arbitration protocol.
The module changes the owner that a program sees and checks access against that
owner.

Only one kind of operation can involve the host. An exclusive create is sent to
the broker when all of these are true:

- the mount has the `lockroot` and `lockpaths` options
- the file is below the `lockroot` directory
- its name matches one of the `lockpaths` patterns
- `xetafsd` has registered the mount and a broker is connected

### Exclusive create and local fallback

```mermaid
sequenceDiagram
  participant A as Application
  participant M as xetafs.ko
  participant B as xetafsd
  participant H as Broker
  A->>M: create index.lock with O_EXCL
  alt broker connected
    M->>B: request
    B->>H: reserve
    H-->>B: granted
    B-->>M: verdict
    M->>M: create in lower directory
    M->>B: lower create outcome
    B->>H: outcome
    M-->>A: open result
  else no broker, or no answer in 5 seconds
    M->>M: create in lower directory
    M-->>A: result
  end
```

The outcome reports creation, independently of the final open result.
The bridge forwards it asynchronously. A broker can also report that the name
exists or let the guest decide locally. Contention, a refusal or a broker error
fails the create. The
[arbitration protocol](components/xetafs-sync/protocols/arbitration.md)
defines every answer.

The broker only reserves names. A separate synchronizer can copy changes
between replicas while the broker reconnects. File data never travels over
the arbitration channel.
The guest uses `xetafs.ko` and `xetafsd` to set up the synchronized mount.

The fallback keeps programs such as Git working when the host is away. It also
means that two sides can create the same lock during a failure. The protocol
reduces lock conflicts and does not provide distributed mutual exclusion.

## xetafs Direct

```mermaid
flowchart LR
  subgraph guest[Linux guest]
    app[Application]
    receiver[xetafs-direct-receiver]
    subgraph kernel[Kernel]
      view[Views]
      base[Private base mount]
      fuse[fuse.ko and virtiofs.ko]
    end
  end
  subgraph host[Host, supplied separately]
    server[virtiofs server]
    producer[Observation producer]
    files[(Host directory)]
  end
  app -->|file operations| view
  view --> fuse
  base --> fuse
  fuse <-->|virtiofs device| server
  server --> files
  producer -.->|vsock 5012| receiver
  receiver -.->|ioctl on the base root| base
  fuse -.->|file events| app
```

Solid lines carry file operations. Dotted lines carry hints.

One device has one connection to the host. The guest administrator mounts the
private base first and then one or more views. Each view shows its own owner. The
[module guide](components/xetafs-direct/MODULE.md) describes the options.

The receiver checks each batch of observations and passes it to the module. The
module expires cached names and wakes file watchers. It never opens a path that
came from the host stream.

## Channels

You can write your own host program for either port. The guest listens and the
host connects.

| Channel | Ends | Format | Specification |
| --- | --- | --- | --- |
| vsock 5010 | Broker and `xetafsd` | Framed JSON | [Arbitration](components/xetafs-sync/protocols/arbitration.md) |
| vsock 5012 | Observation producer and `xetafs-direct-receiver` | Binary batches | [Observations](components/xetafs-direct/PROTOCOL.md) |
| `/dev/xetafs` | `xetafsd` and `xetafs.ko` | Binary records | [Device ABI](components/xetafs-sync/PROTOCOL.md#device-abi-1) |
| ioctl on the base root | `xetafs-direct-receiver` and `fuse.ko` | Binary command | [Local ABI](components/xetafs-direct/PROTOCOL.md#semantic-local-abi-v1) |

Both listeners check for the host vsock CID. A CID identifies an endpoint,
not an individual host process. The host must control who can use its end.

The examples run without a guest and do not open a vsock port:

- The [example broker](components/xetafs-sync/examples/README.md) reads requests
  on standard input and replies on standard output. It can reserve names in
  memory or in a directory.
- The [example peer](components/xetafs-direct/README.md#receiver) makes and reads
  observations through files, pipes or a local socket pair.

## Trust

| Party | Authority |
| --- | --- |
| Host | Decides which directories a guest can use and applies its own permissions |
| Guest administrator | Loads modules, mounts directories and starts the guest programs |
| Guest application | Uses the mounted views under ordinary permission checks |

Names, paths and IDs from a guest are untrusted input. A broker must check each
one against its own grants before it touches a host file. An observation grants no
access in the guest.

## Limits

- The supported kernel is Linux `7.3.11-xetaplex.2` on `aarch64` and `x86_64`.
- The modules must be built for that exact kernel. `fuse.ko` and `virtiofs.ko`
  work only as a pair from one build.
- Arbitration covers matching exclusive creates. It does not cover other writes,
  renames or file contents.
- Observations can be lost, repeated or combined. A program that needs a complete
  listing must read the directory again.
- xetafs does not synchronize files. A separate program must do that.
- xetafs Direct does not support DAX or ID-mapped mounts.
- The checks in this repository compare files with their records. They do not show
  that a module loads or works in a guest.
