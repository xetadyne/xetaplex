// SPDX-License-Identifier: MIT

package main

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// snapshotHost is the only server this tool contacts. Unlike the regular
// mirrors, the Debian snapshot archive keeps superseded packages, so an old
// lock can still be fetched.
const snapshotHost = "snapshot.debian.org"

// maxAttempts limits how often a failing download is tried.
const maxAttempts = 5

// retryDelay is doubled after each failed attempt. The snapshot archive
// throttles busy clients. Tests set the delay to zero.
var retryDelay = 5 * time.Second

// errRedirect marks a redirect that leaves the snapshot archive.
var errRedirect = errors.New("redirect outside " + snapshotHost + " refused")

// file identifies the exact bytes of one archive file. The path starts with
// the archive name, such as debian/pool/main/b/bash/bash_5.2.37-2.dsc.
type file struct {
	Path   string `json:"path"`
	Size   int64  `json:"size"`
	SHA256 string `json:"sha256"`
}

// checkRedirect keeps every request on HTTPS and on the snapshot archive. The
// archive redirects a requested time to the exact time of its last import.
func checkRedirect(request *http.Request, via []*http.Request) error {
	if request.URL.Scheme != "https" || request.URL.Host != snapshotHost {
		return errRedirect
	}
	if len(via) >= 10 {
		return errors.New("too many redirects")
	}
	return nil
}

// newClient returns a client that delivers file bytes unchanged and gives up
// on a stalled transfer.
func newClient() *http.Client {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.DisableCompression = true
	transport.ResponseHeaderTimeout = time.Minute
	return &http.Client{
		Transport:     transport,
		CheckRedirect: checkRedirect,
		Timeout:       time.Hour,
	}
}

// fileURL locates a file in the snapshot archive at a point in time.
func fileURL(snapshot, path string) string {
	archive, rest, _ := strings.Cut(path, "/")
	u := url.URL{Scheme: "https", Host: snapshotHost, Path: "/archive/" + archive + "/" + snapshot + "/" + rest}
	return u.String()
}

// store writes a stream below a directory and returns its measured identity.
// The file appears under its final name only if its size and digest match.
// Without a wanted digest, the wanted size is an upper limit.
func store(r io.Reader, dir string, want file) (file, error) {
	path := filepath.Join(dir, filepath.FromSlash(want.Path))
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return file{}, err
	}
	partial := path + ".partial"
	f, err := os.Create(partial)
	if err != nil {
		return file{}, err
	}

	// Read one extra byte to notice a stream that is too long.
	sum := sha256.New()
	size, err := io.Copy(io.MultiWriter(f, sum), io.LimitReader(r, want.Size+1))
	err = errors.Join(err, f.Close())
	got := file{want.Path, size, fmt.Sprintf("%x", sum.Sum(nil))}
	if err == nil && (size > want.Size || want.SHA256 != "" && got != want) {
		err = fmt.Errorf("%s has an unexpected size or checksum", want.Path)
	}
	if err != nil {
		return file{}, errors.Join(err, os.Remove(partial))
	}
	return got, os.Rename(partial, path)
}

// try makes one download attempt and reports whether another could succeed.
func try(client *http.Client, address, dir string, want file) (file, bool, error) {
	response, err := client.Get(address)
	if err != nil {
		return file{}, !errors.Is(err, errRedirect), err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		retry := response.StatusCode == http.StatusTooManyRequests || response.StatusCode >= 500
		return file{}, retry, fmt.Errorf("%s: %s", address, response.Status)
	}
	got, err := store(response.Body, dir, want)
	return got, true, err
}

// download stores one file from the snapshot archive below a directory.
func download(client *http.Client, snapshot, dir string, want file) (file, error) {
	address := fileURL(snapshot, want.Path)
	for attempt := 1; ; attempt++ {
		got, retry, err := try(client, address, dir, want)
		if err == nil || !retry || attempt == maxAttempts {
			return got, err
		}
		fmt.Fprintf(os.Stderr, "retrying after: %v\n", err)
		time.Sleep(retryDelay << (attempt - 1))
	}
}

// present reports whether a directory already holds a locked file. A file
// with other contents is an error, so no input is ever replaced.
func present(dir string, want file) (bool, error) {
	f, err := os.Open(filepath.Join(dir, filepath.FromSlash(want.Path)))
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	defer f.Close()
	sum := sha256.New()
	size, err := io.Copy(sum, f)
	if err != nil {
		return false, err
	}
	if (file{want.Path, size, fmt.Sprintf("%x", sum.Sum(nil))}) != want {
		return false, fmt.Errorf("%s does not match the lock, use a new input directory", f.Name())
	}
	return true, nil
}

// fetch downloads the locked files that are missing from a directory. The
// lock alone decides which bytes are accepted.
func fetch(client *http.Client, l lock, dir string) error {
	for i, want := range l.Files {
		found, err := present(dir, want)
		if err != nil {
			return err
		}
		if found {
			continue
		}
		fmt.Fprintf(os.Stderr, "%d/%d %s\n", i+1, len(l.Files), want.Path)
		if _, err := download(client, l.Snapshot, dir, want); err != nil {
			return err
		}
	}
	return nil
}
