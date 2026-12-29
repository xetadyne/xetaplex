// SPDX-License-Identifier: MIT

package main

import (
	"crypto/md5"
	"crypto/sha256"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// elfText is enough content to be recognized as a compiled program.
const elfText = "\x7fELF program"

// md5Line formats one line of a dpkg md5sums file.
func md5Line(content, name string) string {
	return fmt.Sprintf("%x  %s\n", md5.Sum([]byte(content)), name)
}

// inventoryRoot creates a small installed root with a merged /usr. It has
// packaged, changed, diverted, generated and unknown files.
func inventoryRoot(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	paths := "/.\n/bin\n/bin/bash\n/etc/bash.bashrc\n/etc/bash.logout\n/usr/bin/rbash\n/usr/bin/sh\n"
	status := "Package: bash\nConffiles:\n" +
		fmt.Sprintf(" /etc/bash.bashrc %x\n", md5.Sum([]byte("original"))) +
		fmt.Sprintf(" /etc/bash.logout %x\n", md5.Sum([]byte("logout")))
	for name, content := range map[string]string{
		"etc/bash.bashrc":                      "edited",
		"etc/bash.logout":                      "logout",
		"etc/ld.so.cache":                      "cache",
		"opt/data":                             "data",
		"usr/bin/bash":                         elfText,
		"usr/bin/planted":                      elfText,
		"usr/bin/sh":                           "dash",
		"usr/lib/libplanted.so.1":              "text",
		"var/lib/dpkg/info/bash.list":          paths,
		"var/lib/dpkg/info/bash.md5sums":       md5Line(elfText, "bin/bash") + md5Line("bash", "usr/bin/sh"),
		"var/lib/dpkg/info/bash.postinst":      "#!/bin/sh\n",
		"var/lib/dpkg/info/dash:arm64.list":    "/usr/bin/sh\n",
		"var/lib/dpkg/info/dash:arm64.md5sums": md5Line("dash", "usr/bin/sh"),
		"var/lib/dpkg/info/other.postinst":     "#!/bin/sh\n",
		"var/lib/dpkg/status":                  status,
		"var/log/planted":                      elfText,
	} {
		writeFile(t, dir, name, content)
	}
	for name, mode := range map[string]fs.FileMode{
		"usr/bin/bash":                     fs.ModeSetuid | 0o755,
		"var/lib/dpkg/info/bash.postinst":  0o755,
		"var/lib/dpkg/info/other.postinst": 0o755,
	} {
		if err := os.Chmod(filepath.Join(dir, name), mode); err != nil {
			t.Fatal(err)
		}
	}

	// The last link leads to a directory outside, which must not be listed.
	for name, target := range map[string]string{
		"bin":           "usr/bin",
		"usr/bin/pager": "/etc/alternatives/pager",
		"usr/bin/rbash": "bash",
		"opt/outside":   t.TempDir(),
	} {
		if err := os.Symlink(target, filepath.Join(dir, name)); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

// TestTakeInventory checks the origin of every kind of file. A wrong origin
// would hide code that has no source.
func TestTakeInventory(t *testing.T) {
	list, err := takeInventory(testLock(), sha256.Sum256(nil), inventoryRoot(t))
	if err != nil {
		t.Fatal(err)
	}
	got, entries := map[string]string{}, map[string]rootEntry{}
	for _, e := range list.Files {
		got[e.Path] = strings.TrimSpace(e.Origin + " " + e.Package + e.Writer)
		entries[e.Path] = e
	}
	want := map[string]string{
		"bin":                                  "package bash",
		"etc/bash.bashrc":                      "changed bash",
		"etc/bash.logout":                      "package bash",
		"etc/ld.so.cache":                      "generated ldconfig",
		"opt/data":                             "unknown",
		"opt/outside":                          "unknown",
		"usr/bin/bash":                         "package bash",
		"usr/bin/pager":                        "generated update-alternatives",
		"usr/bin/planted":                      "unknown",
		"usr/bin/rbash":                        "package bash",
		"usr/bin/sh":                           "package dash",
		"usr/lib/libplanted.so.1":              "unknown",
		"var/lib/dpkg/info/bash.list":          "control bash",
		"var/lib/dpkg/info/bash.md5sums":       "control bash",
		"var/lib/dpkg/info/bash.postinst":      "control bash",
		"var/lib/dpkg/info/dash:arm64.list":    "generated dpkg",
		"var/lib/dpkg/info/dash:arm64.md5sums": "generated dpkg",
		"var/lib/dpkg/info/other.postinst":     "generated dpkg",
		"var/lib/dpkg/status":                  "generated dpkg",
		"var/log/planted":                      "generated package installation",
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("got origins %v", got)
	}

	// Code needs a review even where generated files are expected.
	review := []string{"usr/bin/planted", "usr/lib/libplanted.so.1", "var/lib/dpkg/info/other.postinst", "var/log/planted"}
	if !reflect.DeepEqual(list.Review, review) {
		t.Errorf("got review %q", list.Review)
	}

	// Check the measured fields of a file and the unresolved link target.
	bash := entries["usr/bin/bash"]
	if bash.Type != "file" || bash.Mode != "4755" || !bash.ELF || *bash.Size != int64(len(elfText)) ||
		bash.SHA256 != describeSum(elfText) {
		t.Errorf("got %+v", bash)
	}
	if link := entries["usr/bin/pager"]; link.Type != "link" || link.Target != "/etc/alternatives/pager" || link.Size != nil {
		t.Errorf("got %+v", link)
	}
}

// describeSum returns the expected SHA-256 digest of some content.
func describeSum(content string) string {
	return fmt.Sprintf("%x", sha256.Sum256([]byte(content)))
}

// TestWithoutPath checks that an error keeps its cause but not a file name,
// because the names in a root filesystem are untrusted.
func TestWithoutPath(t *testing.T) {
	_, err := takeInventory(testLock(), sha256.Sum256(nil), t.TempDir())
	if !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("got %v", err)
	}
	if err = withoutPath(err); !errors.Is(err, fs.ErrNotExist) || strings.Contains(err.Error(), "dpkg") {
		t.Fatalf("got %v", err)
	}
}
