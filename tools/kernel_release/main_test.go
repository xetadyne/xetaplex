// SPDX-License-Identifier: MIT

// Package main tests releases with small synthetic images and archives.
package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// fixture is a valid manifest that other verifiers can also use.
const fixture = "testdata/release.json"

// testRelease is the kernel release of all synthetic images.
const testRelease = "7.3.11-xetaplex.1"

// testCommit is the source commit of all synthetic builds.
const testCommit = "0123456789abcdef0123456789abcdef01234567"

// proofs groups the three evidence files of a release.
type proofs struct {
	build         buildProof
	sources       sourceProof
	qualification qualificationProof
}

// readFile returns the content of a file that must exist.
func readFile(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// writeFile replaces a file.
func writeFile(t *testing.T, path string, data []byte) {
	t.Helper()
	if err := os.WriteFile(path, data, 0o644); err != nil {
		t.Fatal(err)
	}
}

// requirePrograms skips a test that needs missing external programs.
func requirePrograms(t *testing.T, names ...string) {
	t.Helper()
	for _, name := range names {
		if _, err := exec.LookPath(name); err != nil {
			t.Skipf("%s is not installed", name)
		}
	}
}

// testSeeds returns the stdin of the sign command for two private keys. Their
// seeds repeat one byte each, so nobody can mistake them for real secrets.
func testSeeds(ed, ml byte) []byte {
	return pair{
		bytes.Repeat([]byte{ed}, ed25519.SeedSize),
		bytes.Repeat([]byte{ml}, mlSeedSize),
	}.encode()
}

// writeKeys creates the public key file for some seeds with the real command.
func writeKeys(t *testing.T, seeds []byte) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "trusted.pub")
	if err := run([]string{"public", "-out", path}, bytes.NewReader(seeds), io.Discard); err != nil {
		t.Fatal(err)
	}
	return path
}

// signPair signs some data and returns the two raw signatures.
func signPair(t *testing.T, seeds, data []byte) pair {
	t.Helper()
	s, err := readSigner(bytes.NewReader(seeds))
	if err != nil {
		t.Fatal(err)
	}
	signature, err := s.sign(data)
	if err != nil {
		t.Fatal(err)
	}
	p, err := decodePair(signature, ed25519.SignatureSize, mlSignatureSize)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

// testProofs returns valid evidence for a set of images. The caller adds the
// digests of the source archives.
func testProofs(images []image) proofs {
	p := proofs{
		build:         buildProof{Schema: 1, SourceCommit: testCommit, Clean: true},
		sources:       sourceProof{Schema: 1},
		qualification: qualificationProof{Schema: 1, GuestABI: 1},
	}
	for _, img := range images {
		s := subject{img.Name, img.SHA256}
		p.build.Images = append(p.build.Images, s)
		p.sources.Images = append(p.sources.Images, s)
		p.qualification.Images = append(p.qualification.Images, imageResult{s, []checkResult{{"boot", "passed"}}})
	}

	// Map one directory in each archive to all images that use the set.
	for _, id := range sourceIDs {
		p.sources.Sets = append(p.sources.Sets, setProof{
			ID:         id,
			Licenses:   "docs/LICENSES.txt",
			Provenance: "docs/PROVENANCE.md",
			Rebuild:    "docs/REBUILD.md",
		})
		c := component{Name: id, Version: "1", Set: id, Path: "src/" + id}
		for _, img := range images {
			if slices.Contains(img.SourceSets, id) {
				c.Images = append(c.Images, img.Name)
			}
		}
		p.sources.Components = append(p.sources.Components, c)
	}
	return p
}

// write stores the evidence under its fixed file names.
func (p proofs) write(t *testing.T, dir string) {
	t.Helper()
	for name, proof := range map[string]any{
		"build.json":         p.build,
		"sources.json":       p.sources,
		"qualification.json": p.qualification,
	} {
		data, err := encode(proof)
		if err != nil {
			t.Fatal(err)
		}
		writeFile(t, filepath.Join(dir, name), data)
	}
}

// sourceTar returns the uncompressed archive that testProofs describes.
func sourceTar(t *testing.T, id string) []byte {
	t.Helper()
	var data bytes.Buffer
	archive := tar.NewWriter(&data)
	for _, name := range []string{
		"docs/LICENSES.txt", "docs/PROVENANCE.md", "docs/REBUILD.md",
		"./src/" + id + "/main.c",
	} {
		header := &tar.Header{Name: name, Mode: 0o644, Size: int64(len(name))}
		if err := archive.WriteHeader(header); err != nil {
			t.Fatal(err)
		}
		if _, err := io.WriteString(archive, name); err != nil {
			t.Fatal(err)
		}
	}
	if err := archive.Close(); err != nil {
		t.Fatal(err)
	}
	return data.Bytes()
}

// writeArchive compresses a source archive through the zstd program and gives
// it the file name that assemble expects.
func writeArchive(t *testing.T, dir, id string) {
	t.Helper()
	cmd := exec.Command("zstd", "-q", "-c")
	cmd.Stdin = bytes.NewReader(sourceTar(t, id))
	compressed, err := cmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, filepath.Join(dir, sourceName(id)), compressed)
}

// writeBootInputs creates the smallest files that kernel_disk accepts and
// returns its flags for one kind and CPU.
func writeBootInputs(t *testing.T, dir string, k kind, cpu string) []string {
	t.Helper()
	kernel := make([]byte, 100_001)
	if cpu == "amd64" {
		copy(kernel[0x202:], "HdrS")
		binary.LittleEndian.PutUint16(kernel[0x20e:], 0x300)
		copy(kernel[0x500:], testRelease+" (builder)")
	} else {
		copy(kernel[56:], "ARM\x64")
		copy(kernel[0x500:], "Linux version "+testRelease+" (builder)")
	}

	// The initramfs only needs to resemble a newc archive with modules.
	var initramfs bytes.Buffer
	gz := gzip.NewWriter(&initramfs)
	if _, err := io.WriteString(gz, "070701 lib/modules/"+testRelease+"/fuse.ko"); err != nil {
		t.Fatal(err)
	}
	if err := gz.Close(); err != nil {
		t.Fatal(err)
	}
	args := []string{
		"-kernel", filepath.Join(dir, "kernel"),
		"-initramfs", filepath.Join(dir, "initramfs"),
	}
	writeFile(t, args[1], kernel)
	writeFile(t, args[3], initramfs.Bytes())

	// The root consists of an ext4 superblock for a clean filesystem.
	if k.root != 0 {
		root := make([]byte, 1<<20)
		super := root[1024:]
		binary.LittleEndian.PutUint32(super[4:], uint32(len(root)/4096))
		binary.LittleEndian.PutUint32(super[24:], 2)
		binary.LittleEndian.PutUint16(super[56:], 0xef53)
		binary.LittleEndian.PutUint16(super[58:], 1)
		binary.LittleEndian.PutUint32(super[96:], 0x40)
		path := filepath.Join(dir, "root")
		writeFile(t, path, root)
		args = append(args, "-root", path)
	}
	if k.runtime {
		args = append(args, "-runtime-version", "1.0")
	}
	return args
}

// buildInputs compiles the real kernel_disk and creates a complete input
// directory with it. It returns the program, the directory and the evidence.
func buildInputs(t *testing.T) (string, string, proofs) {
	t.Helper()
	tool := filepath.Join(t.TempDir(), "kernel_disk")
	args := []string{"build", "-o", tool}
	for _, name := range []string{"main.go", "gpt.go", "inputs.go", "record.go"} {
		args = append(args, filepath.Join("..", "kernel_disk", name))
	}
	if output, err := exec.Command("go", args...).CombinedOutput(); err != nil {
		t.Fatalf("build kernel_disk: %v\n%s", err, output)
	}

	// Build one image of every kind for every CPU.
	in := t.TempDir()
	for _, k := range kinds {
		for _, cpu := range cpus {
			args := append([]string{
				"build", "-kind", k.name, "-cpu", cpu, "-release", testRelease,
				"-distro", k.distro, "-distro-version", "1.0", "-out", in,
			}, writeBootInputs(t, t.TempDir(), k, cpu)...)
			if output, err := exec.Command(tool, args...).CombinedOutput(); err != nil {
				t.Fatalf("build %s for %s: %v\n%s", k.name, cpu, err, output)
			}
		}
	}

	// Give one image a source set that its kind does not require.
	images, err := readRecords(in)
	if err != nil {
		t.Fatal(err)
	}
	images[0].SourceSets = []string{"kernel", "alpine", "debian"}
	record, err := encode(images[0])
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, filepath.Join(in, images[0].Name+".json"), record)

	// Derive the evidence from the finished files.
	p := testProofs(images)
	for i, id := range sourceIDs {
		writeArchive(t, in, id)
		p.sources.Sets[i].SHA256 = digest(readFile(t, filepath.Join(in, sourceName(id))))
	}
	return tool, in, p
}

// TestFixture keeps the public example and some valid variants of it valid.
func TestFixture(t *testing.T) {
	valid := string(readFile(t, fixture))
	if _, err := decodeManifest([]byte(valid)); err != nil {
		t.Fatal(err)
	}
	for name, change := range map[string][2]string{
		// The withdrawals must stay readable for hosts with another ABI.
		"future guest ABI": {`"guestAbi": 1`, `"guestAbi": 9999`},

		// Tag 7.3.9 is older than 7.3.11 although it sorts after it as text.
		"older tag": {`"kernel-7.3.10-xetaplex.2"`, `"kernel-7.3.9-xetaplex.1"`},

		// An image can use more source sets than its kind requires.
		"additional source set": {"        \"alpine\"\n", "        \"alpine\",\n        \"debian\"\n"},
	} {
		changed := strings.Replace(valid, change[0], change[1], 1)
		if changed == valid {
			t.Errorf("%s: change does not match the fixture", name)
		}
		if _, err := decodeManifest([]byte(changed)); err != nil {
			t.Errorf("rejected %s: %v", name, err)
		}
	}
}

// TestBootLimits accepts boot files of exactly the largest size and rejects
// one more byte. The disk always fits the files, so only the limit can fail.
func TestBootLimits(t *testing.T) {
	m, err := decodeManifest(readFile(t, fixture))
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		kernel    int64
		initramfs int64
		valid     bool
	}{
		{256 << 20, 1 << 30, true},
		{256<<20 + 1, 1, false},
		{1, 1<<30 + 1, false},
	} {
		img := m.Images[0]
		img.Kernel.Size, img.Initramfs.Size = c.kernel, c.initramfs
		img.Initramfs.Offset = alignUp(alignment + c.kernel)
		img.RawSize = alignUp(img.Initramfs.Offset+c.initramfs) + alignment
		err := img.check(kinds[0], cpus[0], testRelease, digests{})
		if (err == nil) != c.valid {
			t.Errorf("kernel %d, initramfs %d: %v", c.kernel, c.initramfs, err)
		}
	}
}

// TestInvalid applies each negative example to the valid fixture.
func TestInvalid(t *testing.T) {
	valid := string(readFile(t, fixture))
	var examples []struct {
		Name    string
		Find    string
		Replace string
	}
	if err := json.Unmarshal(readFile(t, "testdata/invalid.json"), &examples); err != nil {
		t.Fatal(err)
	}
	if len(examples) == 0 {
		t.Fatal("no examples")
	}
	for _, e := range examples {
		// An example that no longer matches the fixture would test nothing.
		if !strings.Contains(valid, e.Find) || e.Find == e.Replace {
			t.Errorf("%s: example does not change the fixture", e.Name)
			continue
		}
		if _, err := decodeManifest([]byte(strings.Replace(valid, e.Find, e.Replace, 1))); err == nil {
			t.Errorf("accepted %s", e.Name)
		}
	}
}

// TestSchema keeps the field names of the public schema equal to the fixture.
// The container image has every optional field.
func TestSchema(t *testing.T) {
	type object struct {
		Properties map[string]any
	}
	var schema struct {
		object
		Defs map[string]object `json:"$defs"`
	}
	if err := json.Unmarshal(readFile(t, "release.schema.json"), &schema); err != nil {
		t.Fatal(err)
	}
	var top map[string]any
	if err := json.Unmarshal(readFile(t, fixture), &top); err != nil {
		t.Fatal(err)
	}
	img := top["images"].([]any)[2].(map[string]any)
	set := top["sources"].([]any)[0].(map[string]any)
	for name, pair := range map[string][2]map[string]any{
		"manifest":   {top, schema.Properties},
		"image":      {img, schema.Defs["image"].Properties},
		"extent":     {img["kernel"].(map[string]any), schema.Defs["extent"].Properties},
		"source set": {set, schema.Defs["sourceSet"].Properties},
		"part":       {set["parts"].([]any)[0].(map[string]any), schema.Defs["part"].Properties},
	} {
		got, want := slices.Sorted(maps.Keys(pair[0])), slices.Sorted(maps.Keys(pair[1]))
		if !slices.Equal(got, want) {
			t.Errorf("%s has fields %v, schema has %v", name, got, want)
		}
	}
}

// TestWithdrawals repeats earlier withdrawals and never emits JSON null.
func TestWithdrawals(t *testing.T) {
	got, err := withdrawals(fixture, []string{"kernel-7.3.9-xetaplex.1", "kernel-7.3.10-xetaplex.2"})
	want := []string{"kernel-7.3.10-xetaplex.1", "kernel-7.3.10-xetaplex.2", "kernel-7.3.9-xetaplex.1"}
	if err != nil || !slices.Equal(got, want) {
		t.Fatalf("got %v, %v", got, err)
	}
	if got, err := withdrawals("none", nil); err != nil || got == nil || len(got) != 0 {
		t.Fatalf("got %v, %v for a first release", got, err)
	}
	if _, err := withdrawals("", nil); err == nil {
		t.Fatal("accepted a forgotten previous release")
	}
}

// TestProofs changes one statement at a time in otherwise valid evidence.
func TestProofs(t *testing.T) {
	m, err := decodeManifest(readFile(t, fixture))
	if err != nil {
		t.Fatal(err)
	}
	for name, change := range map[string]func(*proofs){
		"":                    func(*proofs) {},
		"build schema":        func(p *proofs) { p.build.Schema = 2 },
		"commit":              func(p *proofs) { p.build.SourceCommit = strings.Repeat("0", 40) },
		"dirty build":         func(p *proofs) { p.build.Clean = false },
		"built image":         func(p *proofs) { p.build.Images[3].SHA256 = "other" },
		"missing build":       func(p *proofs) { p.build.Images = p.build.Images[1:] },
		"repeated build":      func(p *proofs) { p.build.Images[0] = p.build.Images[1] },
		"mapped image":        func(p *proofs) { p.sources.Images[0].SHA256 = "other" },
		"missing set":         func(p *proofs) { p.sources.Sets = p.sources.Sets[1:] },
		"no licenses":         func(p *proofs) { p.sources.Sets[0].Licenses = "" },
		"absolute path":       func(p *proofs) { p.sources.Sets[0].Rebuild = "/REBUILD.md" },
		"parent path":         func(p *proofs) { p.sources.Components[0].Path = "../src" },
		"no component":        func(p *proofs) { p.sources.Components = p.sources.Components[1:] },
		"uncovered image":     func(p *proofs) { p.sources.Components[1].Images = p.sources.Components[1].Images[1:] },
		"set of other image":  func(p *proofs) { p.sources.Components[3].Images = p.sources.Components[2].Images },
		"unknown set":         func(p *proofs) { p.sources.Components[0].Set = "other" },
		"guest ABI":           func(p *proofs) { p.qualification.GuestABI = 2 },
		"qualified image":     func(p *proofs) { p.qualification.Images[0].SHA256 = "other" },
		"missing result":      func(p *proofs) { p.qualification.Images = p.qualification.Images[1:] },
		"no checks":           func(p *proofs) { p.qualification.Images[0].Checks = nil },
		"skipped check":       func(p *proofs) { p.qualification.Images[0].Checks[0].Result = "skipped" },
		"check without name":  func(p *proofs) { p.qualification.Images[0].Checks[0].Name = "" },
		"wrong result schema": func(p *proofs) { p.qualification.Schema = 0 },
	} {
		p := testProofs(m.Images)
		change(&p)
		dir := t.TempDir()
		p.write(t, dir)
		if _, err := checkProofs(dir, m); (err == nil) != (name == "") {
			t.Errorf("%q: unexpected result: %v", name, err)
		}
	}

	// A misspelled field or a second object must not be ignored.
	dir := t.TempDir()
	testProofs(m.Images).write(t, dir)
	path := filepath.Join(dir, "build.json")
	valid := string(readFile(t, path))
	for _, changed := range []string{strings.Replace(valid, `"clean"`, `"cleaned"`, 1), valid + "{}"} {
		writeFile(t, path, []byte(changed))
		if _, err := checkProofs(dir, m); err == nil {
			t.Errorf("accepted build.json:\n%s", changed)
		}
	}
}

// TestTarEnd accepts any amount of zero padding after a tar archive and no
// other data, which common tar programs would silently ignore.
func TestTarEnd(t *testing.T) {
	archive := sourceTar(t, "kernel")
	padding := make([]byte, 10_240)
	paths := map[string]bool{"src/kernel": true}
	for name, c := range map[string]struct {
		tail  []byte
		valid bool
	}{
		"no padding":         {nil, true},
		"padding":            {padding, true},
		"text":               {[]byte("text"), false},
		"second archive":     {archive, false},
		"data after padding": {append(slices.Clone(padding), 1), false},
	} {
		err := findPaths(bytes.NewReader(slices.Concat(archive, c.tail)), paths)
		if (err == nil) != c.valid {
			t.Errorf("%s: unexpected result: %v", name, err)
		}
	}
}

// TestSources splits an archive and reads it back through all of its parts.
func TestSources(t *testing.T) {
	requirePrograms(t, "zstd")
	in := t.TempDir()
	writeArchive(t, in, "kernel")
	archive := readFile(t, filepath.Join(in, sourceName("kernel")))

	// An archive of exactly the maximum size stays in one file.
	set, err := copySources("kernel", in, t.TempDir(), int64(len(archive)))
	if err != nil || len(set.Parts) != 1 || set.check("kernel", digests{}) != nil {
		t.Fatalf("got %+v, %v", set, err)
	}

	// An archive of slightly less than twice the limit needs two parts.
	out := t.TempDir()
	set, err = copySources("kernel", in, out, int64(len(archive)/2+1))
	if err != nil || len(set.Parts) != 2 || set.SHA256 != digest(archive) {
		t.Fatalf("got %+v, %v", set, err)
	}
	if err := set.check("kernel", digests{}); err != nil {
		t.Fatal(err)
	}
	if err := checkSourceFiles(out, set); err != nil {
		t.Fatal(err)
	}
	found := map[string]bool{"docs/REBUILD.md": true, "src/kernel": true}
	if err := readSources(out, set, found); err != nil {
		t.Fatal(err)
	}
	if readSources(out, set, map[string]bool{"src/ker": true}) == nil {
		t.Fatal("accepted a missing path")
	}

	// A missing last part must fail in both checks.
	set.Parts = set.Parts[:1]
	if checkSourceFiles(out, set) == nil || readSources(out, set, nil) == nil {
		t.Fatal("accepted a truncated archive")
	}
}

// TestPair accepts one exact text for a pair of values. Other verifiers must
// be able to rely on the same strict format.
func TestPair(t *testing.T) {
	valid := string(testSeeds(1, 2))
	if _, err := decodePair([]byte(valid), ed25519.SeedSize, mlSeedSize); err != nil {
		t.Fatal(err)
	}
	edLine, mlLine, _ := strings.Cut(valid, "\n")
	for name, changed := range map[string]string{
		"empty text":          "",
		"missing ed25519":     mlLine,
		"missing ml-dsa-65":   edLine + "\n",
		"reversed lines":      mlLine + edLine + "\n",
		"missing last LF":     strings.TrimSuffix(valid, "\n"),
		"additional LF":       valid + "\n",
		"additional record":   valid + edLine + "\n",
		"CRLF":                strings.ReplaceAll(valid, "\n", "\r\n"),
		"leading space":       " " + valid,
		"space after label":   strings.Replace(valid, ":", ": ", 1),
		"trailing space":      edLine + " \n" + mlLine,
		"uppercase label":     strings.Replace(valid, "ed25519", "Ed25519", 1),
		"missing label":       strings.TrimPrefix(valid, edLabel),
		"missing padding":     strings.Replace(valid, "=", "", 1),
		"nonzero unused bits": strings.Replace(valid, "AQE=", "AQF=", 1),
		"divided base64":      strings.Replace(valid, "AgIC", "AgIC\n", 1),
		"byte order mark":     "\ufeff" + valid,
	} {
		if changed == valid {
			t.Errorf("%s: change does not match the text", name)
		}
		if _, err := decodePair([]byte(changed), ed25519.SeedSize, mlSeedSize); err == nil {
			t.Errorf("accepted %s", name)
		}
	}

	// The sizes distinguish seeds, public keys and signatures.
	for _, sizes := range [][2]int{
		{ed25519.SeedSize + 1, mlSeedSize},
		{ed25519.SeedSize, mlSeedSize - 1},
		{ed25519.PublicKeySize, mlPublicKeySize},
		{ed25519.SignatureSize, mlSignatureSize},
	} {
		if _, err := decodePair([]byte(valid), sizes[0], sizes[1]); err == nil {
			t.Errorf("accepted seeds as values of %d and %d bytes", sizes[0], sizes[1])
		}
	}
}

// TestSignature requires both signatures and authenticates a manifest before
// parsing it. One broken algorithm must not be enough to forge a release.
func TestSignature(t *testing.T) {
	requirePrograms(t, "zstd")
	keys, err := readPublicKeys(writeKeys(t, testSeeds(1, 2)))
	if err != nil {
		t.Fatal(err)
	}

	// The manifest is malformed, so any parser would report another error.
	data := []byte("{")
	good := signPair(t, testSeeds(1, 2), data)
	other := signPair(t, testSeeds(3, 4), data)
	if err := keys.verify(data, good.encode()); err != nil {
		t.Fatal(err)
	}
	if keys.verify([]byte("}"), good.encode()) == nil {
		t.Fatal("accepted signatures of other data")
	}

	// Each case replaces the signature file and names the expected error.
	dir := t.TempDir()
	writeFile(t, filepath.Join(dir, manifestName), data)
	check := func(want string) {
		t.Helper()
		err := verify(dir, keys, "zstd", sourceProof{}, io.Discard)
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Fatalf("expected %q, got %v", want, err)
		}
	}
	check(signatureName)
	path := filepath.Join(dir, signatureName)
	for _, c := range []struct {
		signature []byte
		want      string
	}{
		{nil, "exactly two lines"},
		{pair{good.ed, nil}.encode(), "exactly two lines"},
		{pair{nil, good.ml}.encode(), "exactly two lines"},
		{pair{other.ed, good.ml}.encode(), "invalid Ed25519 signature"},
		{pair{good.ed, other.ml}.encode(), "verify signature: ML-DSA-65"},
		{make([]byte, maxPairSize+1), "at most"},
	} {
		writeFile(t, path, c.signature)
		check(c.want)
	}

	// Valid signatures let the parser see the malformed manifest.
	writeFile(t, path, good.encode())
	check(manifestName + ": ")
}

// TestSign signs only an approved valid manifest with the expected keys. Any
// refusal must leave no signature file behind.
func TestSign(t *testing.T) {
	seeds := testSeeds(1, 2)
	key := writeKeys(t, seeds)
	valid := readFile(t, fixture)
	invalid := bytes.Replace(valid, []byte(`"schema": 1`), []byte(`"schema": 2`), 1)
	dir := t.TempDir()
	document := filepath.Join(dir, manifestName)
	path := filepath.Join(dir, signatureName)

	// A key file or pair of seeds with only one right half must also fail.
	for name, c := range map[string]struct {
		data   []byte
		dir    string
		key    string
		sha256 string
		seeds  []byte
	}{
		"no directory":       {valid, "", key, digest(valid), seeds},
		"no public key":      {valid, dir, "", digest(valid), seeds},
		"no digest":          {valid, dir, key, "", seeds},
		"other digest":       {valid, dir, key, digest(invalid), seeds},
		"uppercase digest":   {valid, dir, key, strings.ToUpper(digest(valid)), seeds},
		"invalid manifest":   {invalid, dir, key, digest(invalid), seeds},
		"missing key file":   {valid, dir, key + ".other", digest(valid), seeds},
		"other key file":     {valid, dir, writeKeys(t, testSeeds(3, 4)), digest(valid), seeds},
		"other Ed25519 seed": {valid, dir, key, digest(valid), testSeeds(3, 2)},
		"other ML-DSA seed":  {valid, dir, key, digest(valid), testSeeds(1, 3)},
		"no seeds":           {valid, dir, key, digest(valid), nil},
		"more than seeds":    {valid, dir, key, digest(valid), append(slices.Clone(seeds), seeds...)},
	} {
		writeFile(t, document, c.data)
		args := []string{"sign", "-dir", c.dir, "-public-key", c.key, "-sha256", c.sha256}
		if run(args, bytes.NewReader(c.seeds), io.Discard) == nil {
			t.Errorf("accepted %s", name)
		}
		if _, err := os.Lstat(path); !os.IsNotExist(err) {
			t.Fatalf("%s left a signature: %v", name, err)
		}
	}

	// The result must verify over the exact file content.
	writeFile(t, document, valid)
	args := []string{"sign", "-dir", dir, "-public-key", key, "-sha256", digest(valid)}
	if err := run(args, bytes.NewReader(seeds), io.Discard); err != nil {
		t.Fatal(err)
	}
	keys, err := readPublicKeys(key)
	if err != nil {
		t.Fatal(err)
	}
	signature := readFile(t, path)
	if err := keys.verify(valid, signature); err != nil {
		t.Fatal(err)
	}

	// Source-only checks need both keys and return the signed bytes unchanged.
	verifyArgs := []string{"verify-manifest", "-dir", dir, "-public-key", key}
	var authenticated bytes.Buffer
	if err := run(verifyArgs, nil, &authenticated); err != nil || !bytes.Equal(authenticated.Bytes(), valid) {
		t.Fatalf("verify manifest: %v", err)
	}
	if run(verifyArgs[:3], nil, io.Discard) == nil {
		t.Error("accepted a missing key")
	}
	writeFile(t, document, append(bytes.Clone(valid), '\n'))
	if run(verifyArgs, nil, io.Discard) == nil {
		t.Error("accepted a changed manifest")
	}
	writeFile(t, document, valid)

	// Neither command replaces its output.
	if run(args, bytes.NewReader(seeds), io.Discard) == nil {
		t.Error("replaced a signature")
	}
	if !bytes.Equal(readFile(t, path), signature) {
		t.Error("changed an existing signature")
	}
	public := readFile(t, key)
	if run([]string{"public", "-out", key}, bytes.NewReader(testSeeds(3, 4)), io.Discard) == nil {
		t.Error("replaced a public key file")
	}
	if !bytes.Equal(readFile(t, key), public) {
		t.Error("changed an existing public key file")
	}
	if run([]string{"public"}, bytes.NewReader(seeds), io.Discard) == nil {
		t.Error("accepted a missing output file")
	}
}

// TestCommands runs a release from kernel_disk images to signature checks.
func TestCommands(t *testing.T) {
	requirePrograms(t, "zstd", "go")
	seeds := testSeeds(1, 2)
	key := writeKeys(t, seeds)
	tool, in, p := buildInputs(t)
	out := filepath.Join(t.TempDir(), "release")
	assembleArgs := []string{
		"assemble", "-tag", "kernel-" + testRelease,
		"-source-commit", testCommit, "-created-at", "2026-12-28T12:00:00Z",
		"-guest-abi", "1", "-previous", "none", "-withdraw", "kernel-7.3.10-xetaplex.1",
		"-kernel-disk", tool, "-in", in, "-out", out,
	}

	// Each failure must leave no release directory behind.
	images, err := readRecords(in)
	if err != nil {
		t.Fatal(err)
	}
	for name, change := range map[string]func(*proofs){
		"failed check":    func(p *proofs) { p.qualification.Images[0].Checks[0].Result = "failed" },
		"other archive":   func(p *proofs) { p.sources.Sets[0].SHA256 = p.sources.Sets[1].SHA256 },
		"missing source":  func(p *proofs) { p.sources.Components[0].Path = "src/other" },
		"missing license": func(p *proofs) { p.sources.Sets[2].Licenses = "docs/COPYING" },
	} {
		changed := testProofs(images)
		for i := range changed.sources.Sets {
			changed.sources.Sets[i].SHA256 = p.sources.Sets[i].SHA256
		}
		change(&changed)
		changed.write(t, in)
		if run(assembleArgs, nil, io.Discard) == nil {
			t.Fatalf("accepted %s", name)
		}
		if _, err := os.Stat(out); !os.IsNotExist(err) {
			t.Fatalf("%s left a release directory: %v", name, err)
		}
	}

	// A valid release lists every file once.
	p.write(t, in)
	var inventory bytes.Buffer
	if err := run(assembleArgs, nil, &inventory); err != nil {
		t.Fatal(err)
	}
	checkInventory(t, out, inventory.String(), 13)

	// The manifest keeps the additional set of the first image. Debian images
	// name the Alpine sources of their initramfs without any help.
	m, err := decodeManifest(readFile(t, filepath.Join(out, manifestName)))
	if err != nil {
		t.Fatal(err)
	}
	for _, i := range []int{0, 6, 7} {
		if !slices.Equal(m.Images[i].SourceSets, []string{"kernel", "alpine", "debian"}) {
			t.Errorf("%s has source sets %q", m.Images[i].Name, m.Images[i].SourceSets)
		}
	}
	if run(assembleArgs, nil, io.Discard) == nil {
		t.Fatal("replaced an existing release")
	}

	// The refused second run must leave the first release intact. It has no
	// signature yet, which matters only if the caller asks for one. An empty key
	// path must not turn a signature check into an unsigned inspection.
	verifyArgs := []string{"verify", "-dir", out, "-kernel-disk", tool}
	signedArgs := append(slices.Clone(verifyArgs), "-public-key", key)
	if err := run(verifyArgs, nil, io.Discard); err != nil {
		t.Fatal(err)
	}
	if run(append(slices.Clone(verifyArgs), "-public-key", ""), nil, io.Discard) == nil {
		t.Fatal("accepted an empty public key path")
	}
	if run(signedArgs, nil, io.Discard) == nil {
		t.Fatal("accepted a missing signature")
	}

	// Sign the approved manifest and check the complete release.
	signArgs := []string{
		"sign", "-dir", out, "-public-key", key,
		"-sha256", digest(readFile(t, filepath.Join(out, manifestName))),
	}
	if err := run(signArgs, bytes.NewReader(seeds), io.Discard); err != nil {
		t.Fatal(err)
	}
	inventory.Reset()
	if err := run(signedArgs, nil, &inventory); err != nil {
		t.Fatal(err)
	}
	checkInventory(t, out, inventory.String(), 14)

	// A directory cannot bring its own key or any other file.
	extra := filepath.Join(out, "trusted.pub")
	writeFile(t, extra, readFile(t, key))
	if run(signedArgs, nil, io.Discard) == nil {
		t.Fatal("accepted an extra file")
	}
	if err := os.Remove(extra); err != nil {
		t.Fatal(err)
	}

	// Damage to a source archive or an image must be found.
	for _, name := range []string{"sources-debian.tar.zst", "xetaplex-debian-arm64.img.zst"} {
		path := filepath.Join(out, name)
		data := readFile(t, path)
		damaged := bytes.Clone(data)
		damaged[len(damaged)/2] ^= 1
		writeFile(t, path, damaged)
		if run(signedArgs, nil, io.Discard) == nil {
			t.Fatalf("accepted damaged %s", name)
		}
		writeFile(t, path, data)
	}
	if err := run(signedArgs, nil, io.Discard); err != nil {
		t.Fatal(err)
	}
}

// digest returns the lowercase SHA-256 of a byte slice.
func digest(data []byte) string {
	return fmt.Sprintf("%x", sha256.Sum256(data))
}

// checkInventory compares each printed line with the file in the release.
func checkInventory(t *testing.T, dir, inventory string, count int) {
	t.Helper()
	lines := strings.Split(strings.TrimSuffix(inventory, "\n"), "\n")
	if len(lines) != count {
		t.Fatalf("expected %d lines:\n%s", count, inventory)
	}
	for _, line := range lines {
		sum, name, ok := strings.Cut(line, "  ")
		if !ok || sum != digest(readFile(t, filepath.Join(dir, name))) {
			t.Fatalf("wrong inventory line %q", line)
		}
	}
}
