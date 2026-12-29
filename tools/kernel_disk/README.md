# Guest disk images

`kernel_disk` packs a kernel, an initramfs and an optional ext4 root into one
bootable disk image. It also verifies images and extracts their boot files.
It reads local files only. It needs no root access, mounts or network.

You need Go (tested with 1.27) and `zstd` on PATH. `extract` does not use
`zstd`. Build the tool from the repository root:

```sh
go build -o kernel_disk tools/kernel_disk/main.go tools/kernel_disk/gpt.go \
  tools/kernel_disk/inputs.go tools/kernel_disk/record.go
```

You can pass the same four files to `go run`. `go run` rejects a `*.go`
wildcard here because it also matches the tests. The tests do use it:

```sh
go vet ./tools/kernel_disk/*.go
go test ./tools/kernel_disk/*.go
```

The full command test is skipped if `zstd` is missing.

## Build an image

```sh
./kernel_disk build -kind container -cpu arm64 -release 7.3.11-xetaplex.2 \
  -distro alpine -distro-version VERSION -runtime-version VERSION \
  -kernel Image -initramfs initramfs.gz -root root.ext4 -out dist
```

| Flag | Value |
| --- | --- |
| `-kind` | `utility`, `container`, `kubernetes` or `debian` |
| `-cpu` | `amd64` or `arm64` |
| `-release` | Kernel release, such as `7.3.11-xetaplex.2` |
| `-distro` | `debian` for the `debian` kind and `alpine` for all others |
| `-distro-version` | Version of the distribution |
| `-runtime-version` | Required for `container` and `kubernetes`, rejected for others |
| `-kernel` | bzImage for amd64, uncompressed `Image` for arm64 |
| `-initramfs` | gzip-compressed newc archive |
| `-root` | Raw ext4 filesystem, required except for `utility`, which has none |
| `-out` | Output directory, created if missing (default `.`) |

Versions have at most 64 letters, digits and `.+~-` characters and start with
a letter or digit.

The command checks that:

- the kernel is for the chosen CPU and was built as the given release
- the initramfs is intact and has files in `lib/modules/RELEASE/`
- the root is ext4, was cleanly unmounted and fills its file exactly

It then writes two files and prints nothing:

- `xetaplex-KIND-CPU.img.zst`, the compressed disk
- `xetaplex-KIND-CPU.img.zst.json`, its record

It streams the disk to `zstd -19`, so it needs no space for an uncompressed
copy. Existing outputs are never replaced. If a build fails, it removes its
outputs. If you interrupt one, delete both files before you retry. An image
of 2 GiB or more is an error, because GitHub releases do not accept it.

The same inputs, flags and `zstd` version give the same image.

## Verify an image

```sh
./kernel_disk verify -image dist/xetaplex-container-arm64.img.zst
```

The record must be in the same directory. The command checks the compressed
size and digest before decompression. It then checks the disk size and digest,
both partition tables and the kernel and initramfs extents.

A record is not signed. This check finds damage and build mistakes. It does
not show who made the image.

## Extract the boot files

```sh
zstd -d dist/xetaplex-container-arm64.img.zst -o disk.img
./kernel_disk extract -image disk.img -out boot
```

This writes the exact original files to `boot/kernel` and `boot/initramfs`.
It needs no record and does not replace existing files. The disk must have its
original size, because growing a disk moves the backup partition table.

## Record

The record is one entry for the `images` array of a release manifest. It is
UTF-8 JSON with two-space indentation, a final newline and this field order:

| Field | Meaning |
| --- | --- |
| `kind`, `cpu` | As given to `build` |
| `name` | File name of the compressed image |
| `size`, `sha256` | Compressed file |
| `rawSize`, `rawSha256` | Uncompressed disk |
| `kernelRelease` | As given to `-release` |
| `distro`, `distroVersion` | As given to `build` |
| `runtimeVersion` | Absent for `utility` and `debian` |
| `kernel`, `initramfs` | `offset`, `size` and `sha256` in the uncompressed disk |
| `rootPartition` | `3`, absent for `utility` |
| `sourceSets` | Source archives for the image, listed below |

Sizes and offsets are in bytes. Digests are lowercase hexadecimal SHA-256.

| Kind | Source sets |
| --- | --- |
| `utility`, `container` | `kernel`, `alpine` |
| `kubernetes` | `kernel`, `alpine`, `kubernetes` |
| `debian` | `kernel`, `alpine`, `debian` |

## Disk format

The disk has 512-byte sectors, a protective MBR and a GPT with 128 entries.
Partitions start at 1 MiB, follow this order and are aligned to 1 MiB:

| Number | Name | Type GUID | Content |
| --- | --- | --- | --- |
| 1 | `kernel` | `b5c1e3f4-7a0d-4c62-9e1b-58d3a6f2c947` | Kernel file |
| 2 | `initramfs` | `b5c1e3f4-7a0d-4c62-9e1b-58d3a6f2c947` | Initramfs file |
| 3 | `root` | `0fc63daf-8483-4772-8e79-3d69d8477de4` | ext4, absent for `utility` |

The last 1 MiB holds no partition. The backup GPT is in its last 33 sectors.
All unused space is zero. The disk contains no boot loader. The virtual
machine must load the kernel and initramfs directly.

Boot files rarely fill their last sector. Attribute bits 48 to 56 of each
partition count the zero bytes after the content in that sector, from 0 to
511. The exact size in bytes is:

```text
(last LBA - first LBA + 1) * 512 - padding
```

All other attribute bits are zero. A root always fills its last sector, so its
padding is 0.

The disk and partition GUIDs are version 8 UUIDs made from the first 16 bytes
of a SHA-256 digest. The input for the disk is the kernel release, a zero byte
and the image file name. The input for a partition is the 16 disk GUID bytes as
stored on disk, a zero byte and the partition name. Copies of an image share
these GUIDs.
