# Build and boot Linux guest images

Use a fresh native Ubuntu 24.04 builder for each CPU. The
[workflow](../.github/workflows/images.yml) lists the distribution packages.
Install Go 1.25 or newer (tested with 1.27), Python 3.12, rustup, the
GitHub CLI and optionally Task.
Authenticate the CLI for read access to public releases during fetch.
Building runs distribution package scripts as root via noninteractive
sudo inside a separate network namespace. Use a disposable machine and
a reviewed checkout, with private writable directories outside the tree.
Allow ample space for Linux objects, distribution caches and disk copies.

Run at the repository root. Use `arm64` on ARM and `amd64` on x86-64.

```sh
cpu=amd64
cache="$PWD/../cache-$cpu"
out="$PWD/../out-$cpu"
task kernel:fetch CPU="$cpu" CACHE="$cache" OUT="$out"
task kernel:build CPU="$cpu" CACHE="$cache" OUT="$out"
task kernel:test CPU="$cpu" CACHE="$cache" OUT="$out"
```

Check the expected kernel release with `python3 -IB kernel/build.py release`.
For a refresh on the same upstream kernel, increment `REVISION` in
[`kernel/build.py`](../kernel/build.py) and rebuild both CPUs, even if only
userspace changed. Start at revision 1 for a new upstream kernel version.
Search the documentation for the previous release string and update the
examples, including the guest checks in the filesystem guides.

Without Task, use the same script as the hosted runner for each phase.

```sh
bash images/native.sh fetch "$cpu" "$cache" "$out"
bash images/native.sh build "$cpu" "$cache" "$out"
bash images/native.sh test "$cpu" "$cache" "$out"
```

Fetch checks the signed Linux inputs, collects distribution packages and
downloads the K3s executable and air-gap archive directly from GitHub.
It also populates the current user's Cargo and rustup caches. Keep those
caches for offline builds. Build uses a new output directory. It compiles
the kernel and matching modules once, then writes four compressed disks
and their inventory records under `$out/images`. Test boots a separate
kernel probe and each disk with QEMU, using no network device.

Each disk contains a kernel and an initial filesystem. Container and
Kubernetes include an Alpine root with the engine or K3s. Debian has
a Debian 13 root. Utility runs entirely from memory and provides disk
tools. The public console is a local root shell, without networking or
login authentication. Run it only in an isolated VM you control.
For interactive use follow [the QEMU invocation](boot/test.sh), remove
the timeout and `guest.selftest=1`, and connect a serial terminal.
Keep the snapshot option for a disposable session.

The hosted disk job retains [file inventories](inventory/README.md),
Debian sources and build records. Review the [source sets](source_sets/README.md)
against those inputs. By default it does not save disk images. After all
reviews, its `candidate` option saves an [unsigned candidate](EVIDENCE.md#hosted-candidate)
with the tested disks and their complete sources.
Before distribution, review [the guest program sources](../CONTRIBUTING.md#collect-the-guest-programs-sources),
[Alpine](alpine/SOURCES.md), [Debian](../tools/debian_root/README.md)
and [Kubernetes](kubernetes/README.md), including all embedded software.
The [release tool](../tools/kernel_release/README.md) needs Go 1.27 or newer
and requires separate source and qualification evidence for the complete set.
