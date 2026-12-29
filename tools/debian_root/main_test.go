// SPDX-License-Identifier: MIT

// Package main tests locking, fetching and root configuration with synthetic
// archive data. No test uses the network or root access. Tests that run xz or
// e2fsprogs are skipped if the programs are missing.
package main

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"
	"testing"
	"time"
)

// testSnapshot is the archive time used by all fixtures.
const testSnapshot = "20261220T000000Z"

// transport replaces the network with a function.
type transport func(*http.Request) (*http.Response, error)

// RoundTrip passes a request to the function.
func (t transport) RoundTrip(r *http.Request) (*http.Response, error) { return t(r) }

// respond creates a response with a body and an optional redirect target.
func respond(r *http.Request, status int, body, location string) *http.Response {
	header := http.Header{}
	if location != "" {
		header.Set("Location", location)
	}
	return &http.Response{
		StatusCode: status,
		Status:     fmt.Sprintf("%d test", status),
		Header:     header,
		Body:       io.NopCloser(strings.NewReader(body)),
		Request:    r,
	}
}

// testClient returns the real client policy on top of a fake network and
// removes the delay between attempts.
func testClient(t *testing.T, network transport) *http.Client {
	t.Helper()
	delay := retryDelay
	retryDelay = 0
	t.Cleanup(func() { retryDelay = delay })
	client := newClient()
	client.Transport = network
	return client
}

// describe returns the identity of some file content.
func describe(path, content string) file {
	return file{path, int64(len(content)), fmt.Sprintf("%x", sha256.Sum256([]byte(content)))}
}

// writeFile creates a fixture file and its parent directories.
func writeFile(t *testing.T, dir, name, content string) {
	t.Helper()
	path := filepath.Join(dir, filepath.FromSlash(name))
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

// readFile returns the content of a file that must exist.
func readFile(t *testing.T, dir, name string) string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(dir, filepath.FromSlash(name)))
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

// wantError requires an error that mentions some text.
func wantError(t *testing.T, err error, text string) {
	t.Helper()
	if err == nil || !strings.Contains(err.Error(), text) {
		t.Fatalf("got error %v, want one with %q", err, text)
	}
}

// checksumLine formats one entry of a checksum field.
func checksumLine(f file) string {
	return fmt.Sprintf(" %s %d %s\n", f.SHA256, f.Size, f.Path)
}

// testLock returns a small valid lock with one package and its source.
func testLock() lock {
	return lock{
		Architecture: "arm64",
		Snapshot:     testSnapshot,
		Packages:     []binary{{"bash", "5.2-2+b5", "arm64", "bash", "5.2-2"}},
		Sources:      []source{{"bash", "5.2-2", "debian/pool/main/b/bash/bash_5.2-2.dsc"}},
		Files: []file{
			describe("debian/pool/main/b/bash/bash_5.2-2+b5_arm64.deb", "deb"),
			describe("debian/pool/main/b/bash/bash_5.2-2.dsc", "dsc"),
		},
	}
}

// TestStanzas checks folded fields and the frame of a signed file, because
// both decide which checksums belong to a source.
func TestStanzas(t *testing.T) {
	text := "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n" +
		"Source: a\nFiles:\n x 1\n y 2\n\n-----BEGIN PGP SIGNATURE-----\n\nabc=\n-----END PGP SIGNATURE-----\n"
	var got []map[string]string
	err := stanzas(strings.NewReader(text), func(fields map[string]string) error {
		got = append(got, fields)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	want := []map[string]string{{"Hash": "SHA512"}, {"Source": "a", "Files": "\n x 1\n y 2"}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %q, want %q", got, want)
	}

	// An error from the visitor must stop the parser.
	stop := errors.New("stop")
	if err := stanzas(strings.NewReader(text), func(map[string]string) error { return stop }); err != stop {
		t.Fatalf("got %v", err)
	}
}

// TestSourceMapping checks implicit sources, renamed sources and rebuilt
// binaries. A wrong version here would ship the wrong source.
func TestSourceMapping(t *testing.T) {
	for _, test := range []struct{ source, name, version string }{
		{"", "tool", "1:2-3+b1"},
		{"suite", "suite", "1:2-3+b1"},
		{"tool (1:2-3)", "tool", "1:2-3"},
	} {
		b := parseBinary(map[string]string{"Package": "tool", "Version": "1:2-3+b1", "Source": test.source})
		if b.Source != test.name || b.SourceVersion != test.version {
			t.Errorf("%q maps to %s %s", test.source, b.Source, b.SourceVersion)
		}
	}
}

// TestEmbeddedSources checks both fields that name sources of included code.
func TestEmbeddedSources(t *testing.T) {
	got, err := embeddedSources(map[string]string{
		"Built-Using":        "glibc (= 2.41-12), gcc-14 (= 14.2.0-19)",
		"Static-Built-Using": "rust-anyhow (= 1.0.95-1),\n rustc (= 1.85.0+dfsg3-1)",
	})
	want := []sourceID{
		{"glibc", "2.41-12"},
		{"gcc-14", "14.2.0-19"},
		{"rust-anyhow", "1.0.95-1"},
		{"rustc", "1.85.0+dfsg3-1"},
	}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v, %v", got, err)
	}
	for _, field := range []string{"Built-Using", "Static-Built-Using"} {
		_, err := embeddedSources(map[string]string{field: "glibc"})
		wantError(t, err, "invalid "+field)
	}
}

// TestParseURIs checks escaped names and both spellings of a local address.
func TestParseURIs(t *testing.T) {
	output := "Reading...\n" +
		"'copy:/w/repo/debian/pool/a_1%2bb1_arm64.deb' a_1+b1_arm64.deb 3 SHA256:00\n" +
		"'copy:///w/repo/debian-security/pool/b_1%7edeb_all.deb' b_1~deb_all.deb 3 SHA256:00\n"
	got, err := parseURIs(output, "/w/repo")
	want := []string{"debian/pool/a_1+b1_arm64.deb", "debian-security/pool/b_1~deb_all.deb"}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("got %q, %v", got, err)
	}
	_, err = parseURIs("'copy:/other/a.deb' a.deb 3 SHA256:00\n", "/w/repo")
	wantError(t, err, "outside the repository")
	_, err = parseURIs("", "/w/repo")
	wantError(t, err, "no packages")
}

// TestReleaseIndexes checks that a signed file of another suite or an expired
// one cannot stand in for the requested suite.
func TestReleaseIndexes(t *testing.T) {
	release := func(name, until string) []byte {
		return []byte("Codename: " + name + "\nValid-Until: " + until + "\nSHA256:\n" +
			" aa 1 main/binary-amd64/Packages.xz\n" +
			" bb 2 main/binary-arm64/Packages.xz\n" +
			" cc 3 main/source/Sources.xz\n")
	}
	valid := "Sun, 27 Dec 2026 00:00:00 UTC"
	got, err := releaseIndexes(release("trixie-updates", valid), "trixie-updates", "arm64", testSnapshot)
	want := []file{{"main/binary-arm64/Packages.xz", 2, "bb"}, {"main/source/Sources.xz", 3, "cc"}}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v, %v", got, err)
	}
	_, err = releaseIndexes(release("bookworm-updates", valid), "trixie-updates", "arm64", testSnapshot)
	wantError(t, err, "names")
	_, err = releaseIndexes(release("trixie-updates", "Sat, 19 Dec 2026 00:00:00 UTC"), "trixie-updates", "arm64", testSnapshot)
	wantError(t, err, "expired")
	_, err = releaseIndexes([]byte("Codename: trixie\n"), "trixie", "arm64", testSnapshot)
	wantError(t, err, "lacks an index")
}

// TestCollect joins package and source indexes. It covers a rebuilt binary, a
// source found in another suite and code copied from a further source.
func TestCollect(t *testing.T) {
	deb := describe("debian/pool/b_1-1+b2_arm64.deb", "deb")
	packages := "Package: b\nVersion: 1-1+b2\nArchitecture: arm64\nSource: src (1-1)\nBuilt-Using: lib (= 3)\nStatic-Built-Using: crate (= 4)\n" +
		"Filename: pool/b_1-1+b2_arm64.deb\nSize: 3\nSHA256: " + deb.SHA256 + "\n\n" +
		"Package: unused\nVersion: 1\nFilename: pool/unused.deb\nSize: 1\nSHA256: 00\n"
	stanza := func(name, version string) string {
		text := "Package: " + name + "\nVersion: " + version + "\nDirectory: pool/" + name + "\nChecksums-Sha256:\n"
		for _, suffix := range []string{".dsc", ".orig.tar.xz", ".debian.tar.xz"} {
			text += checksumLine(describe(name+"_"+version+suffix, name+suffix))
		}
		return text + "\n"
	}
	c := newCollector("arm64", testSnapshot)
	wanted := map[string]bool{deb.Path: true}
	if err := c.takePackages(strings.NewReader(packages), "debian", wanted); err != nil {
		t.Fatal(err)
	}
	if len(wanted) != 0 {
		t.Fatalf("not found: %v", wanted)
	}

	// Another version of a source does not satisfy the package.
	if err := c.takeSources(strings.NewReader(stanza("src", "1-2")+stanza("lib", "3")), "debian"); err != nil {
		t.Fatal(err)
	}
	_, err := c.finish()
	wantError(t, err, "crate 4, src 1-1")
	if err := c.takeSources(strings.NewReader(stanza("src", "1-1")+stanza("crate", "4")), "debian-security"); err != nil {
		t.Fatal(err)
	}
	l, err := c.finish()
	if err != nil {
		t.Fatal(err)
	}
	wantSources := []source{
		{"crate", "4", "debian-security/pool/crate/crate_4.dsc"},
		{"lib", "3", "debian/pool/lib/lib_3.dsc"},
		{"src", "1-1", "debian-security/pool/src/src_1-1.dsc"},
	}
	if !reflect.DeepEqual(l.Packages, []binary{{"b", "1-1+b2", "arm64", "src", "1-1"}}) ||
		!reflect.DeepEqual(l.Sources, wantSources) || len(l.Files) != 10 {
		t.Fatalf("unexpected lock %+v", l)
	}

	// One path must never stand for two different contents.
	wantError(t, c.addFile(describe(deb.Path, "other")), "conflicting")
}

// TestLock checks that a written lock reads back unchanged and that unsafe or
// incomplete locks are refused.
func TestLock(t *testing.T) {
	path := filepath.Join(t.TempDir(), "lock.json")
	if err := writeJSON(path, testLock()); err != nil {
		t.Fatal(err)
	}
	got, _, err := readLock(path)
	if err != nil || !reflect.DeepEqual(got, testLock()) {
		t.Fatalf("got %+v, %v", got, err)
	}
	for name, change := range map[string]func(*lock){
		"cpu":      func(l *lock) { l.Architecture = "riscv64" },
		"snapshot": func(l *lock) { l.Snapshot = "../20261220" },
		"escape":   func(l *lock) { l.Files[0].Path = "debian/../../file" },
		"archive":  func(l *lock) { l.Files[0].Path = "other/file" },
		"digest":   func(l *lock) { l.Files[0].SHA256 = "" },
		"twice":    func(l *lock) { l.Files = append(l.Files, l.Files[0]) },
		"dsc":      func(l *lock) { l.Files = l.Files[:1] },
		"source":   func(l *lock) { l.Packages[0].SourceVersion = "5.2-1" },
		"empty":    func(l *lock) { l.Packages = nil },
	} {
		l := testLock()
		change(&l)
		if l.check() == nil {
			t.Errorf("accepted lock with bad %s", name)
		}
	}
}

// TestDownload checks the address, redirects within the archive and retries
// after throttling.
func TestDownload(t *testing.T) {
	const canonical = "https://snapshot.debian.org/archive/debian/20261219T203012Z/pool/a+b.deb"
	want := describe("debian/pool/a+b.deb", "content")
	var requests []string
	client := testClient(t, func(r *http.Request) (*http.Response, error) {
		requests = append(requests, r.URL.String())
		switch len(requests) {
		case 1:
			return respond(r, http.StatusTooManyRequests, "", ""), nil
		case 2:
			return respond(r, http.StatusFound, "", canonical), nil
		}
		return respond(r, http.StatusOK, "content", ""), nil
	})
	dir := t.TempDir()
	if _, err := download(client, testSnapshot, dir, want); err != nil {
		t.Fatal(err)
	}
	first := "https://snapshot.debian.org/archive/debian/" + testSnapshot + "/pool/a+b.deb"
	if !reflect.DeepEqual(requests, []string{first, first, canonical}) {
		t.Fatalf("requests: %q", requests)
	}
	if readFile(t, dir, want.Path) != "content" {
		t.Fatal("wrong content")
	}
}

// TestDownloadRefused checks that a foreign redirect is never followed, that
// a missing file is not retried and that wrong bytes are not kept.
func TestDownloadRefused(t *testing.T) {
	want := describe("debian/pool/a.deb", "content")
	for _, test := range []struct {
		name, body, location string
		status, requests     int
		message              string
	}{
		{"host", "", "https://example.org/a.deb", http.StatusFound, 1, "refused"},
		{"scheme", "", "http://snapshot.debian.org/a.deb", http.StatusFound, 1, "refused"},
		{"missing", "", "", http.StatusNotFound, 1, "404"},
		{"changed", "CONTENT", "", http.StatusOK, maxAttempts, "unexpected size or checksum"},
		{"long", "content+", "", http.StatusOK, maxAttempts, "unexpected size or checksum"},
	} {
		t.Run(test.name, func(t *testing.T) {
			requests := 0
			client := testClient(t, func(r *http.Request) (*http.Response, error) {
				requests++
				return respond(r, test.status, test.body, test.location), nil
			})
			dir := t.TempDir()
			_, err := download(client, testSnapshot, dir, want)
			wantError(t, err, test.message)
			if requests != test.requests {
				t.Errorf("made %d requests, want %d", requests, test.requests)
			}
			files, err := filepath.Glob(filepath.Join(dir, "debian/pool/*"))
			if err != nil || len(files) != 0 {
				t.Errorf("left %v, %v", files, err)
			}
		})
	}
}

// TestFetch checks that an interrupted fetch continues with missing files and
// that it reports a changed file instead of replacing it.
func TestFetch(t *testing.T) {
	l, dir := testLock(), t.TempDir()
	writeFile(t, dir, l.Files[0].Path, "deb")
	requests := 0
	client := testClient(t, func(r *http.Request) (*http.Response, error) {
		requests++
		return respond(r, http.StatusOK, "dsc", ""), nil
	})
	for range 2 {
		if err := fetch(client, l, dir); err != nil {
			t.Fatal(err)
		}
	}
	if requests != 1 {
		t.Fatalf("made %d requests", requests)
	}
	writeFile(t, dir, l.Files[0].Path, "bad")
	wantError(t, fetch(client, l, dir), "does not match the lock")
	if readFile(t, dir, l.Files[0].Path) != "bad" {
		t.Fatal("replaced an input")
	}
}

// TestPrepareInputs checks which files reach the package repository and the
// source set, and that a .dsc file must agree with the lock.
func TestPrepareInputs(t *testing.T) {
	const pool = "debian/pool/main/b/bash/"
	orig := describe("bash_5.2.orig.tar.xz", "orig")
	contents := map[string]string{
		"debian/dists/trixie/InRelease":  "release",
		pool + "bash_5.2-2+b5_arm64.deb": "deb",
		pool + "bash_5.2-2.dsc":          "Source: bash\nVersion: 5.2-2\nChecksums-Sha256:\n" + checksumLine(orig),
		pool + orig.Path:                 "orig",
	}
	inputs, l := t.TempDir(), testLock()
	l.Files = nil
	for name, content := range contents {
		writeFile(t, inputs, name, content)
		l.Files = append(l.Files, describe(name, content))
	}
	repo, sources := t.TempDir(), t.TempDir()
	if err := prepareInputs(l, []byte("lock"), inputs, repo, sources); err != nil {
		t.Fatal(err)
	}

	// The set holds all sources and evidence, but no binary package.
	for name, content := range contents {
		if strings.HasSuffix(name, ".deb") {
			if _, err := os.Stat(filepath.Join(sources, name)); !errors.Is(err, os.ErrNotExist) {
				t.Errorf("source set has %s", name)
			}
			readFile(t, repo, name)
		} else if readFile(t, sources, name) != content {
			t.Errorf("wrong content in %s", name)
		}
	}
	readFile(t, repo, "debian/dists/trixie/InRelease")
	if readFile(t, sources, "lock.json") != "lock" || !strings.Contains(readFile(t, sources, "tool/build.go"), "package main") {
		t.Error("source set lacks the lock or the tool")
	}

	// A digest that differs between the two records is an error.
	files := l.index()
	files[pool+orig.Path] = describe(pool+orig.Path, "other")
	wantError(t, checkSource(sources, l.Sources[0], files), "disagrees")
	l.Sources[0].Version = "5.2-3"
	wantError(t, checkSource(sources, l.Sources[0], files), "another source")

	// A damaged input must not reach either output.
	writeFile(t, inputs, pool+orig.Path, "ORIG")
	wantError(t, prepareInputs(l, nil, inputs, t.TempDir(), t.TempDir()), "unexpected size or checksum")
}

// TestCheckInstalled compares a dpkg status file with the lock in both
// directions, including the source and the package state.
func TestCheckInstalled(t *testing.T) {
	const bash = "Package: bash\nStatus: install ok installed\nVersion: 5.2-2+b5\nArchitecture: arm64\nSource: bash (5.2-2)\n"
	l := testLock()
	if err := checkInstalled(strings.NewReader(bash+"Static-Built-Using: bash (= 5.2-2)\n"), l); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct{ status, message string }{
		{"", "missing bash"},
		{bash + "\nPackage: extra\nVersion: 1\n", "unexpected extra"},
		{strings.Replace(bash, "(5.2-2)", "(5.2-1)", 1), "unexpected bash"},
		{strings.Replace(bash, "ok installed", "ok unpacked", 1), "unexpected bash"},
		{bash + "Static-Built-Using: crate (= 4)\n", "unlocked source crate 4"},
	} {
		wantError(t, checkInstalled(strings.NewReader(test.status), l), test.message)
	}
}

// TestAptPath rejects paths that would change the meaning of a source line.
func TestAptPath(t *testing.T) {
	if got, err := aptPath("/w/out-1"); err != nil || got != "/w/out-1" {
		t.Fatalf("got %q, %v", got, err)
	}
	for _, name := range []string{"/w/a b", "/w/a]"} {
		_, err := aptPath(name)
		wantError(t, err, "may contain only")
	}
}

// TestTimeCommands checks which times are replaced and how names are quoted.
// The modification time of a packaged file must survive.
func TestTimeCommands(t *testing.T) {
	dir := t.TempDir()
	writeFile(t, dir, `a "b"`, "")
	writeFile(t, dir, "new", "")
	for name, seconds := range map[string]int64{`a "b"`: 50, "new": 150, ".": 150} {
		at := time.Unix(seconds, 0)
		if err := os.Chtimes(filepath.Join(dir, name), at, at); err != nil {
			t.Fatal(err)
		}
	}
	var got strings.Builder
	if err := timeCommands(&got, dir, 100); err != nil {
		t.Fatal(err)
	}
	want := `set_current_time @100
set_inode_field "/" atime @100
set_inode_field "/" ctime @100
set_inode_field "/" mtime @100
set_inode_field "/a ""b""" atime @100
set_inode_field "/a ""b""" ctime @100
set_inode_field "/new" atime @100
set_inode_field "/new" ctime @100
set_inode_field "/new" mtime @100
`
	if got.String() != want {
		t.Fatalf("got %s", got.String())
	}
}

// TestCheckTimes checks that a superblock with a build time is refused.
func TestCheckTimes(t *testing.T) {
	image := make([]byte, 2048)
	wantError(t, checkTimes(bytes.NewReader(image[:1024]), 100), "read superblock")
	for _, offset := range []int{0x30, 0x40, 0x108} {
		wantError(t, checkTimes(bytes.NewReader(image), 100), "time is 0 instead of 100")
		image[1024+offset] = 100
	}
	if err := checkTimes(bytes.NewReader(image), 100); err != nil {
		t.Fatal(err)
	}
}

// TestWriteFilesystem runs the installed e2fsprogs on a small directory. It
// checks that the image keeps owners, modes and package times, and that no
// other time comes from the builder.
func TestWriteFilesystem(t *testing.T) {
	for _, name := range []string{"mkfs.ext4", "debugfs", "e2fsck"} {
		if _, err := exec.LookPath(name); err != nil {
			t.Skipf("%s is not installed", name)
		}
	}
	const epoch, packaged = 1700000000, 1600000000
	dir, out := t.TempDir(), t.TempDir()
	writeFile(t, dir, `sub/a "b"`, "content")
	old := filepath.Join(dir, `sub/a "b"`)
	if err := os.Chmod(old, os.ModeSetuid|0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(old, time.Now(), time.Unix(packaged, 0)); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("sub", filepath.Join(dir, "link")); err != nil {
		t.Fatal(err)
	}

	// The directories and the link are newer than the fixed time, so all of
	// their times must be replaced. Inode 11 is lost+found from mkfs.ext4.
	image := filepath.Join(out, "root.ext4")
	uuid := rootUUID(sha256.Sum256(nil))
	if err := writeFilesystem(epoch, dir, filepath.Join(out, "times"), image, uuid, 64<<20); err != nil {
		t.Fatal(err)
	}
	fixed := fmt.Sprintf(`\bmtime: 0x%08x`, epoch)
	for _, test := range []struct {
		name     string
		patterns []string
	}{
		{"/", []string{`Type: directory`, fixed}},
		{"/link", []string{`Type: symlink`, fixed}},
		{"/sub", []string{`Type: directory`, fixed}},
		{"<11>", []string{`Type: directory`, fixed}},
		{`"/sub/a ""b"""`, []string{
			`Mode:\s+0?4755\b`,
			fmt.Sprintf(`User:\s+%d\b`, os.Getuid()),
			fmt.Sprintf(`\bmtime: 0x%08x`, packaged),
		}},
	} {
		output, err := exec.Command("debugfs", "-R", "stat "+test.name, image).Output()
		if err != nil {
			t.Fatal(err)
		}
		patterns := test.patterns
		for _, field := range []string{"atime", "ctime", "crtime"} {
			patterns = append(patterns, fmt.Sprintf(`\b%s: 0x%08x`, field, epoch))
		}
		for _, pattern := range patterns {
			if !regexp.MustCompile(pattern).Match(output) {
				t.Errorf("%s does not match %s:\n%s", test.name, pattern, output)
			}
		}
	}
}

// TestCompleteRoot checks the final configuration of a small root. A link to
// a file outside must be replaced without touching its target.
func TestCompleteRoot(t *testing.T) {
	outside, dir, licenses := t.TempDir(), t.TempDir(), t.TempDir()
	writeFile(t, outside, "resolv.conf", "builder")
	for name, content := range map[string]string{
		"etc/apt/apt.conf.d/99mmdebstrap":       "builder",
		"etc/apt/sources.list":                  "builder",
		"etc/apt/sources.list.d/builder.list":   "builder",
		"etc/debian_version":                    "13.3\n",
		"etc/hostname":                          "builder\n",
		"etc/machine-id":                        "uninitialized\n",
		"etc/systemd/system/keep":               "",
		"usr/share/common-licenses/GPL-3":       "GPL text",
		"usr/share/doc/bash-common/copyright":   "bash notice",
		"var/lib/dpkg/status":                   "Package: bash\nStatus: install ok installed\nVersion: 5.2-2+b5\nArchitecture: arm64\nSource: bash (5.2-2)\n",
		"var/lib/systemd/credential.secret":     "secret",
		"var/lib/unrelated/file-that-must-stay": "",
	} {
		writeFile(t, dir, name, content)
	}
	for name, target := range map[string]string{
		"etc/resolv.conf":               filepath.Join(outside, "resolv.conf"),
		"etc/hosts":                     filepath.Join(outside, "resolv.conf"),
		"usr/share/common-licenses/GPL": "GPL-3",
		"usr/share/doc/bash":            "bash-common",
	} {
		if err := os.Symlink(target, filepath.Join(dir, name)); err != nil {
			t.Fatal(err)
		}
	}
	version, err := completeRoot(testLock(), dir, licenses, "test-uuid")
	if err != nil || version != "13.3" {
		t.Fatalf("got %q, %v", version, err)
	}

	// Check replaced and removed files, then the masked timers.
	for name, want := range map[string]string{
		"etc/apt/sources.list.d/debian.sources": aptSources,
		"etc/fstab":                             "UUID=test-uuid / ext4 defaults 0 1\n",
		"etc/hostname":                          "debian\n",
		"etc/hosts":                             hosts,
		"etc/machine-id":                        "",
		"var/lib/unrelated/file-that-must-stay": "",
	} {
		if got := readFile(t, dir, name); got != want {
			t.Errorf("%s has %q", name, got)
		}
	}
	for _, name := range append([]string{"etc/apt/sources.list.d/builder.list"}, machineFiles...) {
		if name == "etc/apt/sources.list.d" {
			continue
		}
		if _, err := os.Lstat(filepath.Join(dir, name)); !errors.Is(err, os.ErrNotExist) {
			t.Errorf("%s remains", name)
		}
	}
	for _, unit := range maskedUnits {
		if target, err := os.Readlink(filepath.Join(dir, "etc/systemd/system", unit)); err != nil || target != "/dev/null" {
			t.Errorf("%s links to %q, %v", unit, target, err)
		}
	}
	if readFile(t, outside, "resolv.conf") != "builder" {
		t.Error("changed a file outside the root")
	}

	// Linked notices are stored as complete files.
	if readFile(t, licenses, "bash/copyright") != "bash notice" || readFile(t, licenses, "common-licenses/GPL") != "GPL text" {
		t.Error("wrong license files")
	}
}

// TestReadXZ checks the pipe to xz and its behavior with damaged data.
func TestReadXZ(t *testing.T) {
	if _, err := exec.LookPath("xz"); err != nil {
		t.Skip("xz is not installed")
	}
	cmd := exec.Command("xz", "-c")
	cmd.Stdin = strings.NewReader("Package: a\n")
	data, err := cmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	writeFile(t, dir, "good.xz", string(data))
	writeFile(t, dir, "bad.xz", string(data[:len(data)-8]))
	var got bytes.Buffer
	read := func(r io.Reader) error {
		_, err := io.Copy(&got, r)
		return err
	}
	if err := readXZ(filepath.Join(dir, "good.xz"), read); err != nil || got.String() != "Package: a\n" {
		t.Fatalf("got %q, %v", got.String(), err)
	}
	if err := readXZ(filepath.Join(dir, "bad.xz"), read); err == nil {
		t.Fatal("accepted a truncated index")
	}
}

// TestRootUUID checks that the identifier depends only on the lock and has
// the version and variant bits of a valid UUID.
func TestRootUUID(t *testing.T) {
	var sum [sha256.Size]byte
	for i := range sum {
		sum[i] = 0xff
	}
	if got := rootUUID(sum); got != "ffffffff-ffff-8fff-bfff-ffffffffffff" {
		t.Fatalf("got %s", got)
	}
}

// TestUsage checks that missing values fail before any work starts.
func TestUsage(t *testing.T) {
	wantError(t, run(nil), "usage")
	wantError(t, run([]string{"other"}), "usage")
	wantError(t, run([]string{"fetch", "-lock", "x"}), "-inputs is required")
	wantError(t, run([]string{"build", "extra"}), "unexpected argument")
}
