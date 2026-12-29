// SPDX-License-Identifier: MIT

// Package main tests archive accounting independently of upstream downloads.
package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"strings"
	"testing"
)

// TestLayer retains hardlink provenance and distinct package records.
func TestLayer(t *testing.T) {
	var data bytes.Buffer
	gz := gzip.NewWriter(&data)
	w := tar.NewWriter(gz)
	for _, item := range []struct{ name, body string }{
		{"bin/[", "abc"},
		{"lib/apk/db/installed", "P:tool\nV:1-r1\no:tool-src\nc:deadbeef\n"},
		{"var/lib/dpkg/status.d/util", "Package: util\nSource: suite (2)\nVersion: 2+b1\n"},
	} {
		if err := w.WriteHeader(&tar.Header{Name: item.name, Size: int64(len(item.body)), Typeflag: tar.TypeReg}); err != nil {
			t.Fatal(err)
		}
		if _, err := w.Write([]byte(item.body)); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.WriteHeader(&tar.Header{Name: "bin/tool", Typeflag: tar.TypeLink, Linkname: "bin/["}); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	if err := gz.Close(); err != nil {
		t.Fatal(err)
	}

	l, err := inspectLayer(&data)
	if err != nil {
		t.Fatal(err)
	}
	if len(l.Files) != 4 || !l.Files[3].HardLink || l.Files[3].Target != l.Files[0].Path || l.Files[0].SHA256 != "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad" {
		t.Fatalf("bad files: %+v", l.Files)
	}
	if len(l.Packages) != 2 || l.Packages[0]["source"] != "tool-src" || l.Packages[0]["commit"] != "deadbeef" || l.Packages[1]["source"] != "suite (2)" {
		t.Fatalf("bad packages: %+v", l.Packages)
	}
}

// TestJoin checks that tags, CPU, compressed and plain identities all agree.
func TestJoin(t *testing.T) {
	entries := []entry{{Config: "config", RepoTags: []string{"test:v1"}, Layers: []string{"blob"}}}
	c := config{OS: "linux", Architecture: "arm64"}
	c.RootFS.DiffIDs = []string{"plain"}
	report := inventory{CPU: "arm64", Layers: map[string]layer{"blob": {DiffID: "plain"}}}
	names := []string{"docker.io/test:v1"}
	check := func(wantOK bool) {
		t.Helper()
		_, err := outWithImages(report, entries, map[string]config{"config": c}, names)
		if (err == nil) != wantOK {
			t.Fatalf("expected success %v, got %v", wantOK, err)
		}
	}
	check(true)
	c.Architecture = "amd64"
	check(false)
	c.Architecture = "arm64"
	c.RootFS.DiffIDs[0] = "other"
	check(false)
	c.RootFS.DiffIDs[0] = "plain"
	report.Layers["orphan"] = layer{}
	check(false)
	delete(report.Layers, "orphan")
	names = append(names, "other")
	check(false)
}

// TestIncomplete refuses empty archives and malformed compressed layers.
func TestIncomplete(t *testing.T) {
	if _, err := inspect(strings.NewReader(""), "amd64", nil); err == nil {
		t.Fatal("accepted missing images")
	}
	if _, err := inspectLayer(strings.NewReader("bad gzip")); err == nil {
		t.Fatal("accepted corrupt layer")
	}
}

// TestBinaryHints keeps non-Go ELF files visible even in hidden layers.
func TestBinaryHints(t *testing.T) {
	for _, body := range []string{"", "ELF", "plain text", "\x7fELFother"} {
		f := file{Size: int64(len(body))}
		if err := binaryHints(strings.NewReader(body), &f, ""); err != nil {
			t.Fatal(err)
		}
		if f.ELF != strings.HasPrefix(body, "\x7fELF") || f.Go != nil {
			t.Fatalf("unexpected hints for %q: %+v", body, f)
		}
	}
}

// TestEmbeddedPayload verifies the precise span and rejects corruption.
func TestEmbeddedPayload(t *testing.T) {
	pin := binaryPin{Offset: 2, Size: 3, DataSHA256: "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}
	r, err := pin.payload(strings.NewReader("xxabcxx"))
	if err != nil {
		t.Fatal(err)
	}
	var span bytes.Buffer
	if _, err := span.ReadFrom(r); err != nil || span.String() != "abc" {
		t.Fatal("wrong payload")
	}
	for _, bad := range []string{"xxab", "xxabdxx"} {
		if _, err := pin.payload(strings.NewReader(bad)); err == nil {
			t.Fatal("accepted bad embedded payload")
		}
	}
}

// TestTruncatedChart prevents a short read from becoming a chart digest.
func TestTruncatedChart(t *testing.T) {
	for _, cpu := range []string{"amd64", "arm64"} {
		if _, err := charts(cpu, strings.NewReader("short")); err == nil {
			t.Fatalf("%s accepted missing chart bytes", cpu)
		}
	}
}
