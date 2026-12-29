// SPDX-License-Identifier: MIT

package main

import (
	"bufio"
	"bytes"
	endian "encoding/binary"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"strings"
)

// fixedTime returns the environment that replaces the current time in package
// scripts and in e2fsprogs. Versions of e2fsprogs before 1.47.1, such as the
// one in Ubuntu 24.04, know only E2FSPROGS_FAKE_TIME.
func fixedTime(epoch int64) []string {
	return []string{
		fmt.Sprintf("SOURCE_DATE_EPOCH=%d", epoch),
		fmt.Sprintf("E2FSPROGS_FAKE_TIME=%d", epoch),
	}
}

// timeCommands writes a debugfs script that removes build times from an
// image of a directory. mkfs.ext4 copies access and change times from the
// builder, and no program can set a change time there. Modification times
// from packages are kept. Later ones were made by the build.
func timeCommands(w io.Writer, dir string, epoch int64) error {
	if _, err := fmt.Fprintf(w, "set_current_time @%d\n", epoch); err != nil {
		return err
	}
	return filepath.WalkDir(dir, func(name string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		relative, err := filepath.Rel(dir, name)
		if err != nil {
			return err
		}
		if strings.ContainsAny(relative, "\r\n") {
			return fmt.Errorf("file name %q contains a line break", relative)
		}

		// A quote inside a quoted debugfs argument is written twice.
		target := path.Join("/", filepath.ToSlash(relative))
		target = `"` + strings.ReplaceAll(target, `"`, `""`) + `"`
		fields := []string{"atime", "ctime"}
		if info.ModTime().Unix() > epoch {
			fields = append(fields, "mtime")
		}
		for _, field := range fields {
			if _, err := fmt.Fprintf(w, "set_inode_field %s %s @%d\n", target, field, epoch); err != nil {
				return err
			}
		}
		return nil
	})
}

// setTimes applies the fixed times to all files of an image.
func setTimes(epoch int64, dir, script, image string) error {
	f, err := os.Create(script)
	if err != nil {
		return err
	}
	w := bufio.NewWriter(f)
	if err := errors.Join(timeCommands(w, dir, epoch), w.Flush(), f.Close()); err != nil {
		return err
	}

	// The standard output only repeats the commands.
	var messages bytes.Buffer
	cmd := command(fixedTime(epoch), "debugfs", "-w", "-f", script, image)
	cmd.Stdout, cmd.Stderr = nil, &messages
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("set file times: %w", err)
	}

	// debugfs exits with success even if a command fails. Any message after
	// its version line reports such a failure.
	for line := range strings.Lines(messages.String()) {
		if line = strings.TrimSpace(line); line != "" && !strings.HasPrefix(line, "debugfs 1.") {
			return fmt.Errorf("set file times: %s", line)
		}
	}
	return nil
}

// checkTimes requires the superblock to carry the fixed time. This fails if
// the installed e2fsprogs ignored the environment.
func checkTimes(r io.ReaderAt, epoch int64) error {
	super := make([]byte, 1024)
	if _, err := r.ReadAt(super, 1024); err != nil {
		return fmt.Errorf("read superblock: %w", err)
	}
	for _, field := range []struct {
		name   string
		offset int
	}{{"write", 0x30}, {"check", 0x40}, {"creation", 0x108}} {
		if got := endian.LittleEndian.Uint32(super[field.offset:]); got != uint32(epoch) {
			return fmt.Errorf("filesystem %s time is %d instead of %d", field.name, got, epoch)
		}
	}
	return nil
}

// writeFilesystem copies a directory into a new ext4 image. mkfs.ext4 reads
// owners, modes, links, device nodes and extended attributes from the files.
func writeFilesystem(epoch int64, dir, script, image, uuid string, size int64) error {
	// Create the sparse file first to give it exactly the requested size.
	f, err := os.OpenFile(image, os.O_RDWR|os.O_CREATE|os.O_EXCL, 0o644)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := f.Truncate(size); err != nil {
		return err
	}
	env := fixedTime(epoch)
	err = command(env, "mkfs.ext4", "-q", "-b", "4096", "-m", "1", "-U", uuid,
		"-E", "hash_seed="+uuid+",lazy_itable_init=0,lazy_journal_init=0",
		"-d", dir, image).Run()
	if err != nil {
		return fmt.Errorf("create filesystem: %w", err)
	}

	// Check the result after the last change to it.
	if err := setTimes(epoch, dir, script, image); err != nil {
		return err
	}
	if err := command(env, "e2fsck", "-f", "-n", image).Run(); err != nil {
		return fmt.Errorf("check filesystem: %w", err)
	}
	return checkTimes(f, epoch)
}
