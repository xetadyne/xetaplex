# Inventory the Kubernetes inputs

Use the program for both architectures. Place the official K3s
`v1.35.11+k3s1` files in one directory. The program verifies the upstream
release hashes before parsing them. It needs Go and `zstd` on the host.

```sh
task kernel:k3s:inventory CPU=amd64 INPUT=/inputs > k3s-amd64.json
go run tools/k3s_inventory/main.go --binary amd64 /inputs/k3s > executable-amd64.json
task kernel:k3s:inventory CPU=arm64 INPUT=/inputs > k3s-arm64.json
go run tools/k3s_inventory/main.go --binary arm64 /inputs/k3s-arm64 > executable-arm64.json
```

The first report covers all layers, including files overwritten or deleted
by later layers. Registry names are labels only. The second report covers
the launcher and its embedded archive, including the actual server and
runtime binaries. Neither operation runs any of the inspected files.
The parser uses one temporary file at a time to read ELF build metadata.

When updating the executable pins, use the upstream `scripts/package-cli`
recipe. It embeds a Zstandard frame named for its SHA-256 digest. Locate
the complete frame within each verified launcher and check its digest
against the embedded file name before recording its offset, size and hash.
The parser verifies the entire file and the exact frame separately.

Use these reports to locate upstream recipes, module replacements, package
sources and notices. A version string or label alone cannot establish an
exact source match. A missing Go record does not imply a file has no
source or notice obligations.

The inner `bin/k3s` record includes the offsets, lengths and hashes of
the embedded Traefik and Traefik CRD chart archives. On a version change,
locate the full chart archives from the matching k3s-charts commit in
each CPU's inner executable and update the byte ranges. The Kubernetes
source collector compares both copies with the original archives. See
[the source collection guide](../../images/kubernetes/README.md).
