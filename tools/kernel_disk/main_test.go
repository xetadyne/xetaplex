// SPDX-License-Identifier: MIT

// Package main tests guest disks with small synthetic inputs.
package main

import (
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/binary"
	"fmt"
	"hash/crc32"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// testRelease is the kernel release of all synthetic inputs.
const testRelease = "7.3.11-xetaplex.1"

// digest returns the lowercase SHA-256 of a byte slice.
func digest(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }

// testKernel returns a header and version string for one CPU. Its odd size
// needs padding. The arm64 banner spans two reads of the search buffer.
func testKernel(cpu string) []byte {
	data := make([]byte, 100_001)
	if cpu == "amd64" {
		copy(data[0x202:], "HdrS")
		binary.LittleEndian.PutUint16(data[0x20e:], 0x300)
		copy(data[0x500:], testRelease+" (builder)")
	} else {
		copy(data[56:], "ARM\x64")
		copy(data[64<<10+10:], "Linux version "+testRelease+" (builder)")
	}
	return data
}

// testInitramfs compresses text that resembles a newc archive.
func testInitramfs(t *testing.T, content string) []byte {
	t.Helper()
	var data bytes.Buffer
	gz := gzip.NewWriter(&data)
	if _, err := io.WriteString(gz, content); err != nil {
		t.Fatal(err)
	}
	if err := gz.Close(); err != nil {
		t.Fatal(err)
	}
	return data.Bytes()
}

// testRoot returns an ext4 superblock in a file that is not a whole number of
// alignment blocks.
func testRoot() []byte {
	data := make([]byte, 2<<20+4096)
	super := data[1024:]
	binary.LittleEndian.PutUint32(super[4:], uint32(len(data)/4096))
	binary.LittleEndian.PutUint32(super[24:], 2)
	binary.LittleEndian.PutUint16(super[56:], 0xef53)
	binary.LittleEndian.PutUint16(super[58:], 1)
	binary.LittleEndian.PutUint32(super[96:], 0x40|0x80)
	return data
}

// testRecord returns a record with a valid identity for any supported kind.
func testRecord(name, cpu string) record {
	rec := record{
		Kind:          name,
		CPU:           cpu,
		KernelRelease: testRelease,
		Distro:        kinds[name].distro,
		DistroVersion: "3.24.1",
	}
	if kinds[name].runtime {
		rec.RuntimeVersion = "v1.35.11+k3s1"
	}
	rec.setDerived()
	return rec
}

// testContents returns the synthetic partition contents for a kind.
func testContents(t *testing.T, name, cpu string) [][]byte {
	t.Helper()
	contents := [][]byte{
		testKernel(cpu),
		testInitramfs(t, "070701 lib/modules/"+testRelease+"/fuse.ko"),
	}
	if kinds[name].root {
		contents = append(contents, testRoot())
	}
	return contents
}

// testDisk writes an uncompressed disk to memory and completes its record.
func testDisk(t *testing.T, name, cpu string) (record, []byte) {
	t.Helper()
	rec := testRecord(name, cpu)
	var readers []io.Reader
	var sizes []int64
	for _, content := range testContents(t, name, cpu) {
		readers = append(readers, bytes.NewReader(content))
		sizes = append(sizes, int64(len(content)))
	}
	l := newLayout(imageID(rec), sizes)
	var raw bytes.Buffer
	extents, err := writeRaw(&raw, l, readers)
	if err != nil {
		t.Fatal(err)
	}
	rec.RawSize, rec.RawSHA256 = l.size, digest(raw.Bytes())
	rec.Kernel, rec.Initramfs = extents[0], extents[1]
	return rec, raw.Bytes()
}

// checkHeader reads a GPT header at the offsets in the UEFI specification,
// independently of the code that renders it.
func checkHeader(t *testing.T, raw []byte, self, other, table uint64) {
	t.Helper()
	header := bytes.Clone(raw[self*512:][:92])
	sum := binary.LittleEndian.Uint32(header[16:])
	clear(header[16:20])
	if string(header[:8]) != "EFI PART" || crc32.ChecksumIEEE(header) != sum {
		t.Fatalf("bad signature or checksum in sector %d", self)
	}
	for offset, want := range map[int]uint64{24: self, 32: other, 40: 34, 48: uint64(len(raw)/512) - 34, 72: table} {
		if got := binary.LittleEndian.Uint64(header[offset:]); got != want {
			t.Fatalf("header field %d is %d, expected %d", offset, got, want)
		}
	}
	entries := crc32.ChecksumIEEE(raw[table*512:][:128*128])
	if binary.LittleEndian.Uint32(header[88:]) != entries {
		t.Fatalf("bad entry checksum in sector %d", self)
	}
}

// TestDisk checks the table and contents at fixed offsets, because the
// verifier shares its rendering code with the builder.
func TestDisk(t *testing.T) {
	for _, cpu := range []string{"amd64", "arm64"} {
		for name := range kinds {
			rec, raw := testDisk(t, name, cpu)
			if err := verifyRaw(bytes.NewReader(raw), rec); err != nil {
				t.Fatalf("%s: %v", rec.Name, err)
			}
			total := uint64(len(raw) / 512)
			checkHeader(t, raw, 1, total-1, 2)
			checkHeader(t, raw, total-1, 1, total-33)

			// Read each partition using only the documented size encoding.
			for i, content := range testContents(t, name, cpu) {
				entry := raw[1024+128*i:][:128]
				first := binary.LittleEndian.Uint64(entry[32:])
				last := binary.LittleEndian.Uint64(entry[40:])
				padding := binary.LittleEndian.Uint64(entry[48:]) >> 48
				got := raw[first*512 : (last+1)*512-padding]
				if first%2048 != 0 || !bytes.Equal(got, content) {
					t.Fatalf("%s: wrong content in partition %d", rec.Name, i+1)
				}
				label := strings.ReplaceAll(string(entry[56:]), "\x00", "")
				if label != []string{"kernel", "initramfs", "root"}[i] {
					t.Fatalf("%s: wrong partition name %q", rec.Name, label)
				}
			}
		}
	}
}

// TestDamage changes one part at a time. Structural damage must fail even if
// the record has the digest of the damaged disk.
func TestDamage(t *testing.T) {
	rec, raw := testDisk(t, "debian", "arm64")
	for name, offset := range map[string]int{
		"MBR":            510,
		"primary header": 512 + 40,
		"primary entry":  1024 + 48,
		"table padding":  1<<20 - 1,
		"kernel":         1 << 20,
		"initramfs":      int(rec.Initramfs.Offset),
		"backup entry":   len(raw) - tailSize,
		"backup header":  len(raw) - 512,
	} {
		damaged := bytes.Clone(raw)
		damaged[offset] ^= 1
		changed := rec
		changed.RawSHA256 = digest(damaged)
		if verifyRaw(bytes.NewReader(damaged), changed) == nil {
			t.Errorf("accepted damaged %s", name)
		}
	}

	// The disk digest covers the root and the gaps between partitions.
	for _, offset := range []int{int(rec.Kernel.Offset + rec.Kernel.Size), len(raw) - 2<<20} {
		damaged := bytes.Clone(raw)
		damaged[offset] ^= 1
		if verifyRaw(bytes.NewReader(damaged), rec) == nil {
			t.Errorf("accepted changed byte %d", offset)
		}
	}

	// The stream must end exactly where the record says.
	if verifyRaw(bytes.NewReader(raw[:len(raw)-1]), rec) == nil {
		t.Error("accepted a truncated disk")
	}
	if verifyRaw(io.MultiReader(bytes.NewReader(raw), strings.NewReader("x")), rec) == nil {
		t.Error("accepted trailing data")
	}
}

// TestExtract recovers exact boot files without a record and refuses to
// replace existing files or to read a damaged disk.
func TestExtract(t *testing.T) {
	dir := t.TempDir()
	image := filepath.Join(dir, "disk.img")
	_, raw := testDisk(t, "container", "amd64")
	if err := os.WriteFile(image, raw, 0o644); err != nil {
		t.Fatal(err)
	}
	out := filepath.Join(dir, "boot")
	if err := run([]string{"extract", "-image", image, "-out", out}); err != nil {
		t.Fatal(err)
	}
	for i, content := range testContents(t, "container", "amd64")[:2] {
		got, err := os.ReadFile(filepath.Join(out, partitionNames[i]))
		if err != nil || !bytes.Equal(got, content) {
			t.Fatalf("wrong %s: %v", partitionNames[i], err)
		}
	}
	if extract(image, out) == nil {
		t.Fatal("replaced existing files")
	}

	// Damage to the backup table alone must also stop extraction.
	raw[len(raw)-512] ^= 1
	if err := os.WriteFile(image, raw, 0o644); err != nil {
		t.Fatal(err)
	}
	if extract(image, filepath.Join(dir, "other")) == nil {
		t.Fatal("accepted a damaged backup table")
	}
}

// TestInputs rejects the mixed or unfinished inputs that a build could leave.
func TestInputs(t *testing.T) {
	for _, cpu := range []string{"amd64", "arm64"} {
		data := testKernel(cpu)
		check := func(cpu, release string) error {
			return checkKernel(bytes.NewReader(data), int64(len(data)), cpu, release)
		}
		if err := check(cpu, testRelease); err != nil {
			t.Error(err)
		}
		if check(cpu, "7.3.11-xetaplex.2") == nil {
			t.Errorf("accepted another %s kernel release", cpu)
		}
		if check(map[string]string{"amd64": "arm64", "arm64": "amd64"}[cpu], testRelease) == nil {
			t.Errorf("accepted an %s kernel for the other CPU", cpu)
		}
	}

	// The initramfs must be complete, use newc and match the kernel.
	good := testInitramfs(t, "070701 lib/modules/"+testRelease+"/fuse.ko")
	if err := checkInitramfs(bytes.NewReader(good), testRelease); err != nil {
		t.Error(err)
	}
	for name, data := range map[string][]byte{
		"truncated":     good[:len(good)-1],
		"uncompressed":  []byte("070701"),
		"other format":  testInitramfs(t, "070707 lib/modules/"+testRelease+"/"),
		"other modules": testInitramfs(t, "070701 lib/modules/7.3.10-0-virt/"),
	} {
		if checkInitramfs(bytes.NewReader(data), testRelease) == nil {
			t.Errorf("accepted initramfs: %s", name)
		}
	}

	// Each change below affects one field of an otherwise valid superblock.
	root := testRoot()
	if err := checkRoot(bytes.NewReader(root), int64(len(root))); err != nil {
		t.Error(err)
	}
	for name, change := range map[string]struct {
		offset int
		value  byte
	}{
		"block count":      {4, 2},
		"high block count": {336, 1},
		"block size":       {24, 200},
		"magic":            {56, 0},
		"mounted":          {58, 0},
		"ext2":             {96, 0x80},
		"needs recovery":   {96, 0x40 | 0x80 | 0x4},
	} {
		damaged := bytes.Clone(root)
		damaged[1024+change.offset] = change.value
		if checkRoot(bytes.NewReader(damaged), int64(len(damaged))) == nil {
			t.Errorf("accepted root: %s", name)
		}
	}
}

// TestIdentity covers the rules that tie versions and sources to each kind.
func TestIdentity(t *testing.T) {
	for name, change := range map[string]func(*record){
		"kind":            func(r *record) { r.Kind = "other" },
		"CPU":             func(r *record) { r.CPU = "aarch64" },
		"file name":       func(r *record) { r.Name = "../" + r.Name },
		"release":         func(r *record) { r.KernelRelease = "7.3.11" },
		"distro":          func(r *record) { r.Distro = "debian" },
		"distro version":  func(r *record) { r.DistroVersion = "" },
		"runtime version": func(r *record) { r.RuntimeVersion = "" },
		"root partition":  func(r *record) { r.RootPartition = 0 },
		"source sets":     func(r *record) { r.SourceSets = r.SourceSets[:1] },
	} {
		rec := testRecord("container", "arm64")
		if err := rec.checkIdentity(); err != nil {
			t.Fatal(err)
		}
		change(&rec)
		if rec.checkIdentity() == nil {
			t.Errorf("accepted wrong %s", name)
		}
	}
	rec := testRecord("utility", "amd64")
	rec.RuntimeVersion = "1"
	if rec.checkIdentity() == nil {
		t.Error("accepted a runtime version for utility")
	}
}

// TestRecord fixes the published field order and the omitted fields, which the
// release manifest depends on.
func TestRecord(t *testing.T) {
	rec := testRecord("utility", "arm64")
	rec.Size, rec.SHA256 = 1, "a"
	rec.RawSize, rec.RawSHA256 = 2, "b"
	rec.Kernel = extent{3, 4, "c"}
	rec.Initramfs = extent{5, 6, "d"}
	data, err := rec.encode()
	if err != nil {
		t.Fatal(err)
	}
	want := `{
  "kind": "utility",
  "cpu": "arm64",
  "name": "xetaplex-utility-arm64.img.zst",
  "size": 1,
  "sha256": "a",
  "rawSize": 2,
  "rawSha256": "b",
  "kernelRelease": "7.3.11-xetaplex.1",
  "distro": "alpine",
  "distroVersion": "3.24.1",
  "kernel": {
    "offset": 3,
    "size": 4,
    "sha256": "c"
  },
  "initramfs": {
    "offset": 5,
    "size": 6,
    "sha256": "d"
  },
  "sourceSets": [
    "kernel",
    "alpine"
  ]
}
`
	if string(data) != want {
		t.Fatalf("unexpected record:\n%s", data)
	}

	// Any other spelling of the same record is rejected.
	if _, err := decodeRecord(data); err != nil {
		t.Fatal(err)
	}
	for _, changed := range []string{
		want + "{}",
		strings.Replace(want, "{\n", "{\n  \"extra\": 1,\n", 1),
		strings.Replace(want, "{\n", "{\n  \"kind\": \"debian\",\n", 1),
	} {
		if _, err := decodeRecord([]byte(changed)); err == nil {
			t.Errorf("accepted record:\n%s", changed)
		}
	}
}

// TestCommands runs the whole path through the external zstd program.
func TestCommands(t *testing.T) {
	if _, err := exec.LookPath("zstd"); err != nil {
		t.Skip("zstd is not installed")
	}
	dir := t.TempDir()
	args := []string{
		"build", "-kind", "kubernetes", "-cpu", "arm64",
		"-release", testRelease, "-distro", "alpine",
		"-distro-version", "3.24.1", "-out", dir,
	}
	contents := testContents(t, "kubernetes", "arm64")
	for i, content := range contents {
		path := filepath.Join(dir, partitionNames[i])
		if err := os.WriteFile(path, content, 0o644); err != nil {
			t.Fatal(err)
		}
		args = append(args, "-"+partitionNames[i], path)
	}

	// A missing runtime version fails before any output exists.
	if run(args) == nil {
		t.Fatal("accepted a missing runtime version")
	}
	args = append(args, "-runtime-version", "v1.35.11+k3s1")
	if err := run(args); err != nil {
		t.Fatal(err)
	}
	image := filepath.Join(dir, "xetaplex-kubernetes-arm64.img.zst")
	if err := run([]string{"verify", "-image", image}); err != nil {
		t.Fatal(err)
	}

	// A second build must leave the first one intact.
	if run(args) == nil {
		t.Fatal("replaced an existing image")
	}
	if err := verify(image); err != nil {
		t.Fatal(err)
	}

	// The compressed file is an ordinary zstd stream of the raw disk.
	raw, err := exec.Command("zstd", "-dc", image).Output()
	if err != nil {
		t.Fatal(err)
	}
	if _, want := testDisk(t, "kubernetes", "arm64"); !bytes.Equal(raw, want) {
		t.Fatal("unexpected uncompressed disk")
	}

	// A changed download fails its checksum.
	data, err := os.ReadFile(image)
	if err != nil {
		t.Fatal(err)
	}
	data[len(data)/2] ^= 1
	if err := os.WriteFile(image, data, 0o644); err != nil {
		t.Fatal(err)
	}
	if verify(image) == nil {
		t.Fatal("accepted a changed image")
	}
}

// TestFailedRecord removes a finished image whose record fails, because the
// leftover would block the next build. Files from before the call must stay.
func TestFailedRecord(t *testing.T) {
	writeImage := func(f *os.File) error {
		_, err := f.WriteString("new")
		return err
	}
	for name, writeRecord := range map[string]func(*os.File) error{
		"write": func(*os.File) error { return io.ErrShortWrite },

		// Closing the file here makes the later close fail on its own.
		"close": func(f *os.File) error { return f.Close() },
	} {
		path := filepath.Join(t.TempDir(), "image")
		if createOutputs(path, writeImage, writeRecord) == nil {
			t.Errorf("%s: ignored a failed record", name)
		}
		for _, output := range []string{path, path + ".json"} {
			if _, err := os.Stat(output); !os.IsNotExist(err) {
				t.Errorf("%s: left %s: %v", name, filepath.Base(output), err)
			}
		}
	}

	// Either old output stops the call and keeps its content. The other name
	// must not be left behind.
	for old, other := range map[string]string{"image": "image.json", "image.json": "image"} {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, old), []byte("old"), 0o644); err != nil {
			t.Fatal(err)
		}
		if createOutputs(filepath.Join(dir, "image"), writeImage, writeImage) == nil {
			t.Errorf("replaced existing %s", old)
		}
		data, err := os.ReadFile(filepath.Join(dir, old))
		if err != nil || string(data) != "old" {
			t.Errorf("changed existing %s: %q, %v", old, data, err)
		}
		if _, err := os.Stat(filepath.Join(dir, other)); !os.IsNotExist(err) {
			t.Errorf("left %s: %v", other, err)
		}
	}
}

// TestFailedWrite leaves no partial file that could pass for finished output.
func TestFailedWrite(t *testing.T) {
	path := filepath.Join(t.TempDir(), "image")
	err := createFile(path, func(f *os.File) error {
		_, err := io.CopyN(f, strings.NewReader("short"), 6)
		return err
	})
	if err == nil {
		t.Fatal("ignored a failed write")
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("left a partial file: %v", err)
	}
}
