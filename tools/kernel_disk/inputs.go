// SPDX-License-Identifier: MIT

package main

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
)

// openInput opens a regular file and returns its size.
func openInput(path string) (*os.File, int64, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, 0, err
	}
	info, err := f.Stat()
	if err == nil && !info.Mode().IsRegular() {
		err = fmt.Errorf("%s is not a regular file", path)
	}
	if err != nil {
		f.Close()
		return nil, 0, err
	}
	return f, info.Size(), nil
}

// contains searches a stream for a short byte string in constant memory.
func contains(r io.Reader, want []byte) (bool, error) {
	buf := make([]byte, 64<<10+len(want))
	kept := 0
	for {
		n, err := r.Read(buf[kept:])
		data := buf[:kept+n]
		if bytes.Contains(data, want) {
			return true, nil
		}
		if err == io.EOF {
			return false, nil
		}
		if err != nil {
			return false, err
		}

		// Keep enough bytes to find a match that spans two reads.
		kept = copy(buf, data[max(0, len(data)-len(want)+1):])
	}
}

// checkKernel requires an x86 bzImage or an uncompressed arm64 Image that was
// built as the given release. It catches a kernel for the wrong CPU and one
// left over from another build.
func checkKernel(r io.ReaderAt, size int64, cpu, release string) error {
	header := make([]byte, 0x210)
	if _, err := r.ReadAt(header, 0); err != nil {
		return fmt.Errorf("read kernel header: %w", err)
	}

	// The x86 setup header points to the version string, less 0x200 bytes.
	if cpu == "amd64" {
		if string(header[0x202:0x206]) != "HdrS" {
			return errors.New("kernel is not an x86 bzImage")
		}
		version := make([]byte, len(release)+1)
		offset := int64(binary.LittleEndian.Uint16(header[0x20e:])) + 0x200
		if _, err := r.ReadAt(version, offset); err != nil {
			return fmt.Errorf("read kernel version: %w", err)
		}
		if string(version) != release+" " {
			return fmt.Errorf("kernel was not built as %s", release)
		}
		return nil
	}

	// The arm64 header has no version, so find the banner in the plain Image.
	if string(header[56:60]) != "ARM\x64" {
		return errors.New("kernel is not an uncompressed arm64 Image")
	}
	banner := []byte("Linux version " + release + " ")
	found, err := contains(io.NewSectionReader(r, 0, size), banner)
	if err != nil {
		return fmt.Errorf("read kernel: %w", err)
	}
	if !found {
		return fmt.Errorf("kernel was not built as %s", release)
	}
	return nil
}

// checkInitramfs requires an intact gzip stream with a newc archive that
// carries modules for the given release.
func checkInitramfs(r io.Reader, release string) error {
	gz, err := gzip.NewReader(r)
	if err != nil {
		return fmt.Errorf("read initramfs: %w", err)
	}
	defer gz.Close()
	content := bufio.NewReader(gz)
	magic, err := content.Peek(6)
	if err != nil {
		return fmt.Errorf("read initramfs: %w", err)
	}
	if string(magic) != "070701" {
		return errors.New("initramfs is not a newc archive")
	}

	// Archive member names are stored as plain text in the newc format.
	directory := "lib/modules/" + release + "/"
	found, err := contains(content, []byte(directory))
	if err != nil {
		return fmt.Errorf("read initramfs: %w", err)
	}
	if !found {
		return fmt.Errorf("initramfs has no files in %s", directory)
	}

	// Reading to the end checks the gzip length and checksum.
	if _, err := io.Copy(io.Discard, content); err != nil {
		return fmt.Errorf("read initramfs: %w", err)
	}
	return nil
}

// checkRoot requires a cleanly unmounted ext4 filesystem that fills its file
// exactly.
func checkRoot(r io.ReaderAt, size int64) error {
	super := make([]byte, 1024)
	if _, err := r.ReadAt(super, 1024); err != nil {
		return fmt.Errorf("read root superblock: %w", err)
	}

	// The extents feature distinguishes ext4 from ext2 and ext3.
	incompatible := binary.LittleEndian.Uint32(super[96:])
	if binary.LittleEndian.Uint16(super[56:]) != 0xef53 || incompatible&0x40 == 0 {
		return errors.New("root is not an ext4 filesystem")
	}

	// A journal that needs recovery means that the builder left it mounted.
	if binary.LittleEndian.Uint16(super[58:]) != 1 || incompatible&0x4 != 0 {
		return errors.New("root filesystem was not cleanly unmounted")
	}

	// The upper half of the block count is valid only with the 64bit feature.
	blocks := uint64(binary.LittleEndian.Uint32(super[4:]))
	if incompatible&0x80 != 0 {
		blocks |= uint64(binary.LittleEndian.Uint32(super[336:])) << 32
	}
	shift := binary.LittleEndian.Uint32(super[24:])
	if shift > 6 || size%(1024<<shift) != 0 || blocks != uint64(size)/(1024<<shift) {
		return errors.New("root filesystem size does not match its file")
	}
	return nil
}
