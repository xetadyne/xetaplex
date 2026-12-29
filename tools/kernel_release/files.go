// SPDX-License-Identifier: MIT

package main

import (
	"archive/tar"
	"bytes"
	"crypto/sha256"
	"errors"
	"fmt"
	"hash"
	"io"
	"maps"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"slices"
)

// partSize is the largest source file that assemble writes. It leaves some
// room below the limit for one GitHub release file.
const partSize = 2000 << 20

// hexSum formats a finished digest in lowercase hexadecimal.
func hexSum(h hash.Hash) string { return fmt.Sprintf("%x", h.Sum(nil)) }

// openInput opens a regular file and returns its size.
func openInput(name string) (*os.File, int64, error) {
	f, err := os.Open(name)
	if err != nil {
		return nil, 0, err
	}
	info, err := f.Stat()
	if err == nil && !info.Mode().IsRegular() {
		err = fmt.Errorf("%s is not a regular file", name)
	}
	if err != nil {
		f.Close()
		return nil, 0, err
	}
	return f, info.Size(), nil
}

// copyNew copies a number of bytes to a new file and returns their digest. It
// never replaces an existing file.
func copyNew(name string, r io.Reader, size int64) (string, error) {
	f, err := os.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o644)
	if err != nil {
		return "", err
	}
	sum := sha256.New()
	_, err = io.CopyN(io.MultiWriter(f, sum), r, size)
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return "", fmt.Errorf("write %s: %w", name, err)
	}
	return hexSum(sum), nil
}

// copyImage copies one compressed image. The caller checks the copy.
func copyImage(name, in, out string) error {
	f, size, err := openInput(filepath.Join(in, name))
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = copyNew(filepath.Join(out, name), f, size)
	return err
}

// copySources copies one source archive and splits it if it is larger than
// limit. The digests describe the bytes that were written.
func copySources(id, in, out string, limit int64) (sourceSet, error) {
	set := sourceSet{ID: id}
	f, size, err := openInput(filepath.Join(in, sourceName(id)))
	if err != nil {
		return set, err
	}
	defer f.Close()

	// All parts except the last one have the maximum size.
	whole := sha256.New()
	archive := io.TeeReader(f, whole)
	count := int((size + limit - 1) / limit)
	for i := range count {
		p := part{Name: partName(id, i, count), Size: min(limit, size-int64(i)*limit)}
		p.SHA256, err = copyNew(filepath.Join(out, p.Name), archive, p.Size)
		if err != nil {
			return set, err
		}
		set.Parts = append(set.Parts, p)
	}
	set.Size, set.SHA256 = size, hexSum(whole)
	return set, nil
}

// checkSourceFiles compares the files of a source set with the manifest, first
// one by one and then as a complete archive.
func checkSourceFiles(dir string, set sourceSet) error {
	whole := sha256.New()
	for _, p := range set.Parts {
		f, size, err := openInput(filepath.Join(dir, p.Name))
		if err != nil {
			return err
		}
		sum := sha256.New()
		_, err = io.Copy(io.MultiWriter(sum, whole), f)
		f.Close()
		if err != nil {
			return err
		}
		if size != p.Size || hexSum(sum) != p.SHA256 {
			return fmt.Errorf("%s does not match release.json", p.Name)
		}
	}
	if hexSum(whole) != set.SHA256 {
		return fmt.Errorf("source set %s does not match release.json", set.ID)
	}
	return nil
}

// readSources reads a source archive to its end without unpacking it and
// requires the given paths. Call it only after checkSourceFiles.
func readSources(dir string, set sourceSet, paths map[string]bool) error {
	// Join the parts in order, as a user does before unpacking them.
	var files []io.Reader
	for _, p := range set.Parts {
		f, _, err := openInput(filepath.Join(dir, p.Name))
		if err != nil {
			return err
		}
		defer f.Close()
		files = append(files, f)
	}
	cmd := exec.Command("zstd", "-dc")
	cmd.Stdin = io.MultiReader(files...)
	cmd.Stderr = os.Stderr
	stream, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return err
	}

	// Closing the pipe early stops zstd if the archive is invalid.
	readErr := findPaths(stream, paths)
	stream.Close()
	err = cmd.Wait()
	if readErr != nil {
		err = readErr
	}
	if err != nil {
		return fmt.Errorf("source set %s: %w", set.ID, err)
	}
	return nil
}

// tarPadding accepts the zero bytes that tar programs write after the end
// marker. Unpacking would silently ignore any other data there.
type tarPadding struct{}

// Write fails on the first block that contains anything but zeros.
func (tarPadding) Write(p []byte) (int, error) {
	if len(bytes.TrimLeft(p, "\x00")) != 0 {
		return 0, errors.New("unexpected data after the tar archive")
	}
	return len(p), nil
}

// findPaths reads a complete tar stream and requires each path to be a regular
// file or a directory that contains one.
func findPaths(r io.Reader, paths map[string]bool) error {
	missing := maps.Clone(paths)
	archive := tar.NewReader(r)
	for {
		header, err := archive.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return fmt.Errorf("read tar archive: %w", err)
		}
		if header.Typeflag != tar.TypeReg {
			continue
		}

		// A file also proves the presence of all its parent directories.
		for name := path.Clean(header.Name); name != "." && name != "/"; name = path.Dir(name) {
			delete(missing, name)
		}
	}

	// Read to the end, so that zstd also checks the rest of its stream.
	if _, err := io.Copy(tarPadding{}, r); err != nil {
		return err
	}
	if len(missing) != 0 {
		return fmt.Errorf("archive has no file at %q", slices.Sorted(maps.Keys(missing)))
	}
	return nil
}
