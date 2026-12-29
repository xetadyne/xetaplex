# Alpine build inputs

Use the manual **Resolve Alpine image inputs** workflow in `resolve` mode when
updating the package selection. It proposes one lock per architecture. It never publishes
packages or edits the repository. On native Ubuntu 24.04 the equivalent is

```sh
python3 images/alpine/packages.py resolve "$new_cache" "$new_lock"
```

Use a clean disposable machine. Resolution runs the signed Alpine bootstrap's
package manager as root in a networkless chroot via `sudo -n` and `unshare`.
No package installation runs during resolution. Curl on the host fetches
the mini root, signature, public key, indexes and selected package files
over HTTPS. The lock records the sha256 and size of each index and package,
the package origins, source revisions, declared licenses and groups.
Review both proposals before selecting them. A lock identifies inputs only.
Separate source and notice checks are needed before redistribution.

Retain the resolved cache. If the exact files are still available, populate
a fresh cache with `fetch`. Use `verify` offline to check a retained copy.

```sh
python3 images/alpine/packages.py fetch "$cache" "$lock"
python3 images/alpine/packages.py verify "$cache" "$lock"
```

Both commands reject changes to the pinned package bytes. Index hashes
record the original solve. Replay uses signed packages directly, so a new
index alone never invalidates the lock. If the mirror retires a package,
use the retained cache or resolve and review a new lock.

## Build the root directories

Use a disposable native Ubuntu runner with no credentials. Package scripts
run as root. A network namespace blocks network access during installation,
but a chroot alone does not isolate the builder from those scripts.

```sh
cpu=$(dpkg --print-architecture)
python3 images/alpine/packages.py fetch "$cache" "images/alpine/locks/$cpu.json"
sudo -n unshare --net python3 -B images/alpine/install.py "$cache" "$out" \
    boot utility container kubernetes
```

Use a new output directory. Each selected group gets its own directory.
The installed database has to match every version, architecture and control
checksum in the lock. These roots still need the boot files and workload
configuration before they can be used as images.
