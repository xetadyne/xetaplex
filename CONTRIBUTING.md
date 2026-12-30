# Contributing to xetafs

Follow the [code style guidelines](AGENTS.md). Keep kernel diffs small so
maintainers can compare changes with the
[Linux FUSE sources](components/xetafs-direct/ORIGIN.md)
and the [shiftfs base](components/xetafs-sync/module/PROVENANCE).

For Direct changes, [prepare an editable tree and refresh a patch](components/xetafs-direct/patches/README.md).
Keep the upstream snapshot pristine. Synchronized changes go directly in
`components/xetafs-sync/module/`.

## Local checks

Run `task --list` from the repository root to see the optional
[Task](https://taskfile.dev/) commands. We use Task 3.55. The build and
test commands use cached Cargo dependencies. Run `task fetch` once to
download the locked crates, or run `cargo fetch --locked` in each package.

| Command | What it does |
| --- | --- |
| `task fmt` | Format the three Rust packages and the Go tools |
| `task lint` | Check formatting, run Clippy and run Go vet |
| `task test` | Run the Rust and Go tests, Direct patch tests, build checker self-tests and observation vectors |

For all checks, install Rust with rustfmt and Clippy, Go 1.27 or newer, jq,
Python 3.12 or newer as `python3`, and Git. The
[build shortcuts](components/xetafs-sync/BUILDING.md#task-shortcuts)
work without Go. No check requires root or starts a VM.

Run the following in each Rust package you change. The bridge, examples and
Direct receiver build independently. The offline commands need the locked
dependencies in the local Cargo cache.

```sh
cargo fmt --check
cargo clippy --locked --offline --all-targets -- -D warnings
cargo test --locked --offline
```

To check the formatter separately from the repository root, run
`go test ./tools/format_commit_message/*.go` in a shell that expands
wildcards. To test the Direct patch workflow, run
`python3 components/xetafs-direct/scripts/test_source.py`.

For changes to a protocol, run the
[source checks](components/xetafs-sync/BUILDING.md#test-the-source-without-a-guest)
and update its examples and test vectors together. For kernel changes, follow
the [build guide](components/xetafs-sync/BUILDING.md) and test the affected
operation in a guest. Include the kernel release, architecture and test results
in your change description.

## Commits

Use a Conventional Commits subject, for example
`fix: preserve exclusive creation after reconnect`. Explain why the change
is needed in the body. Wrap prose at 80 columns and sign off with
`git commit -s`.

### Pull requests

Sign your commits with a key that GitHub can verify. Signing and signing
off are separate steps. Rebase your branch onto the latest `main` and sign
each new commit. The `pr-ff-only` check verifies the entire chain.

A designated maintainer reviews the change and comments `/merge` on the
pull request. Only accounts on the [workflow allowlist](.github/workflows/merge.yml)
with current write access can invoke the bot.
The merge bot checks the proposed commits again and fast-forwards `main`.
It preserves each commit and signature. For a contribution from a fork,
a maintainer first brings the reviewed work to a branch in this repository
and opens a pull request from that branch.

### Optional commit hook

To wrap body paragraphs automatically, install Go and run
`task hooks:install` once per clone. Without Task, run
`sh tools/install-hooks.sh` from the root. On Windows use Git Bash.
The hook runs the [formatter](tools/format_commit_message/) with
`go run` at commit time. Keep Go on your Git client's PATH.

The installer sets `core.hooksPath` locally to `tools/git_hooks`. It stops
if you already use another hooks directory or executable Git hooks. In
that case, keep your configuration and call
`sh tools/git_hooks/commit-msg "$1"` from your own commit-msg hook if desired.
Only enable this in a trusted clone. All linked worktrees share the setting
and each uses the hook and formatter from its current checkout.

The formatter removes Git comment lines, wraps prose and preserves a final
block of trailers such as `Signed-off-by`. It rejects subjects and individual
words longer than 80 characters. It assumes plain paragraphs and reflows
manual line breaks. It honors a fixed Git comment prefix and drops the
diff from verbose commit buffers. With `core.commentChar=auto` the hook
leaves the message to Git and prints a reminder to wrap it manually.

To undo the installation, run
`git config --local --unset core.hooksPath` if it still points to
`tools/git_hooks`.

## Inspect K3s inputs

Download the inventory inputs from the [K3s release](https://github.com/k3s-io/k3s/releases/tag/v1.35.11%2Bk3s1)
with the GitHub CLI. This example uses an empty directory of your choice.
The inventory step runs offline with Go and zstd on PATH.

```sh
input=$(mktemp -d)
gh release download 'v1.35.11+k3s1' --repo k3s-io/k3s \
  --pattern k3s-images.txt --pattern k3s-airgap-images-amd64.tar.zst \
  --pattern k3s --dir "$input"
task kernel:k3s:inventory CPU=amd64 INPUT="$input" > k3s-amd64.json
```

For ARM64, replace `amd64` with `arm64` and use `--pattern k3s-arm64`
instead of `--pattern k3s`. See [the executable inventory](tools/k3s_inventory/README.md)
to inspect the launcher and the archive inside it. Without Task, run
`go run tools/k3s_inventory/main.go CPU ARCHIVE IMAGE_LIST`.
The manual GitHub Actions workflow runs both inspections and saves the
reports. Neither path pulls from a registry or runs the images.

The tool checks the exact release hashes before decompression, matches each
image to the release list and verifies its configuration and ordered layers.
Follow the layer digests to find files, link targets, Alpine and Debian
package records, including content replaced in later layers. Source labels
and package metadata are starting points for investigation. The inventory
alone cannot establish source completeness or redistribution rights.

### Collect the guest programs' sources

Run these from the repository root with Python 3.12 or later. Keep the cache
outside the checkout. The first command needs network access. The second
checks the saved archives offline and emits the same inventory.

```sh
python3 -B images/program_sources.py fetch "$CACHE/programs" > programs.json
python3 -B images/program_sources.py verify "$CACHE/programs" | cmp programs.json -
```

The inventory maps each program to its locked crates, the complete Rust
source distribution, musl, and the additional musl cross-toolchain patches.
It lists notice paths inside the checksum-verified archives. It covers the
Linux musl builds in `images/programs.sh`. A toolchain update needs a review
of the standard library's bundled dependencies, runtime objects and musl
patches. This inventory alone does not verify the compiler binaries, the
rest of the disk or the final distribution notices.
