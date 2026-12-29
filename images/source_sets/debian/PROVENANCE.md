# Origin of the Debian sources

This set belongs to the Debian disks. It covers every package in their root
filesystem. Their kernel and initramfs are covered by the `kernel` and `alpine`
source sets.

| Path | Origin |
| --- | --- |
| `xetaplex.tar` | Complete tree of <https://github.com/xetadyne/xetaplex> at the commit in `records/commit` |
| `debian/pool/`, `debian-security/pool/` | Original source, Debian changes and `.dsc` files |
| `debian/dists/`, `debian-security/dists/` | Signed indexes of the archive |
| `records/amd64.json`, `records/arm64.json` | Exact packages, sources and digests for each CPU |
| `LICENSES/CPU/` | Copyright file of each installed package and the common license texts |
| `LICENSES/debian*/pool/` | Debian copyright files for sources embedded in installed packages |
| `additions/` | Material that a person added, if present |

All Debian files come from `snapshot.debian.org` at the `snapshot` time in the
records. They were checked against the digests there when this set was
assembled. The signature in each `InRelease` file covers the indexes, and these
cover every `.dsc` file and package.

`records/components.json` maps each package to its `.dsc` file, which names its
other files. It also lists sources whose code is built into other packages.
`records/review.json`, if present, explains the additions.
