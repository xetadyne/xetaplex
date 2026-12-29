// SPDX-License-Identifier: MIT

// Command kernel_disk builds, verifies and extracts bootable guest disks. It
// streams local files through the zstd program and never uses the network,
// mounts a filesystem or needs root.
package main

import (
	"crypto/sha256"
	"errors"
	"flag"
	"fmt"
	"hash"
	"io"
	"os"
	"os/exec"
	"path/filepath"
)

// usage names the commands. Each command prints its own flags with -h.
const usage = "usage: kernel_disk build|verify|extract [flags]"

// zeros is an endless stream of zero bytes for padding.
type zeros struct{}

// Read fills the buffer with zeros.
func (zeros) Read(p []byte) (int, error) {
	clear(p)
	return len(p), nil
}

// hexSum formats a finished digest in lowercase hexadecimal.
func hexSum(h hash.Hash) string { return fmt.Sprintf("%x", h.Sum(nil)) }

// imageID ties the disk identifier to one image of one kernel release.
func imageID(r record) guid { return deriveID(r.KernelRelease, r.Name) }

// createFile creates a new file and removes it again if writing fails. It
// never replaces an existing file.
func createFile(path string, write func(*os.File) error) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o644)
	if err != nil {
		return err
	}
	if err := errors.Join(write(f), f.Close()); err != nil {
		return errors.Join(err, os.Remove(path))
	}
	return nil
}

// createOutputs creates an image and then its record beside it. A failure in
// either one removes both, but never a file that existed before the call.
func createOutputs(path string, writeImage, writeRecord func(*os.File) error) error {
	// Opening the record first makes an old record fail before the long step.
	created := false
	err := createFile(path+".json", func(f *os.File) error {
		if err := createFile(path, writeImage); err != nil {
			return err
		}
		created = true
		return writeRecord(f)
	})

	// The image is already complete if only its record failed, which includes
	// a failure to close the record.
	if err != nil && created {
		return errors.Join(err, os.Remove(path))
	}
	return err
}

// writeRaw streams a complete disk and returns the extent of each partition.
func writeRaw(w io.Writer, l layout, contents []io.Reader) ([]extent, error) {
	if _, err := w.Write(l.head()); err != nil {
		return nil, err
	}

	// Hash each content while copying it, then pad to the next partition.
	position := int64(alignment)
	var extents []extent
	for i, p := range l.parts {
		if _, err := io.CopyN(w, zeros{}, p.offset-position); err != nil {
			return nil, err
		}
		sum := sha256.New()
		if _, err := io.CopyN(io.MultiWriter(w, sum), contents[i], p.size); err != nil {
			return nil, fmt.Errorf("copy %s: %w", p.name, err)
		}
		position = p.offset + p.size
		extents = append(extents, extent{p.offset, p.size, hexSum(sum)})
	}

	// Place the backup table at the very end of the disk.
	if _, err := io.CopyN(w, zeros{}, l.size-tailSize-position); err != nil {
		return nil, err
	}
	_, err := w.Write(l.tail())
	return extents, err
}

// verifyRaw reads a disk once and checks it against its record.
func verifyRaw(r io.Reader, rec record) error {
	// Allow one extra byte so that trailing data is noticed but not consumed.
	sum := sha256.New()
	raw := io.TeeReader(io.LimitReader(r, rec.RawSize+1), sum)
	head := make([]byte, alignment)
	if _, err := io.ReadFull(raw, head); err != nil {
		return fmt.Errorf("read partition table: %w", err)
	}
	l, err := parseLayout(head, rec.RawSize)
	if err != nil {
		return err
	}
	if l.id != imageID(rec) || (len(l.parts) == rootPartition) != (rec.RootPartition != 0) {
		return errors.New("partition table belongs to a different image")
	}

	// Hash the boot contents separately. The disk digest covers the root.
	position := int64(alignment)
	want := []extent{rec.Kernel, rec.Initramfs}
	for i, p := range l.parts {
		if _, err := io.CopyN(io.Discard, raw, p.offset-position); err != nil {
			return fmt.Errorf("read padding: %w", err)
		}
		content := sha256.New()
		if _, err := io.CopyN(content, raw, p.size); err != nil {
			return fmt.Errorf("read %s: %w", p.name, err)
		}
		position = p.offset + p.size
		if i < len(want) && want[i] != (extent{p.offset, p.size, hexSum(content)}) {
			return fmt.Errorf("%s does not match its extent", p.name)
		}
	}

	// Check the backup table, the exact length and the digest of all bytes.
	if _, err := io.CopyN(io.Discard, raw, l.size-tailSize-position); err != nil {
		return fmt.Errorf("read padding: %w", err)
	}
	tail := make([]byte, tailSize)
	if _, err := io.ReadFull(raw, tail); err != nil {
		return fmt.Errorf("read backup partition table: %w", err)
	}
	if err := l.checkTail(tail); err != nil {
		return err
	}
	extra, err := io.Copy(io.Discard, raw)
	if err != nil {
		return err
	}
	if extra != 0 {
		return errors.New("trailing data after the disk")
	}
	if hexSum(sum) != rec.RawSHA256 {
		return errors.New("disk checksum mismatch")
	}
	return nil
}

// compress runs zstd on everything that write produces.
func compress(dst io.Writer, write func(io.Writer) error) error {
	cmd := exec.Command("zstd", "-q", "-19", "-T0", "-c")
	cmd.Stdout = dst
	cmd.Stderr = os.Stderr
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return err
	}

	// Closing the pipe ends the stream, so zstd exits on every path.
	return errors.Join(write(stdin), stdin.Close(), cmd.Wait())
}

// writeImage streams a compressed disk to a file and completes its record.
func writeImage(f *os.File, rec *record, l layout, contents []io.Reader) error {
	// Hash both sides of the compressor in the same pass.
	imageSum, rawSum := sha256.New(), sha256.New()
	var extents []extent
	err := compress(io.MultiWriter(f, imageSum), func(w io.Writer) error {
		var err error
		extents, err = writeRaw(io.MultiWriter(w, rawSum), l, contents)
		return err
	})
	if err != nil {
		return err
	}
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if info.Size() >= maxImageSize {
		return fmt.Errorf("%s has %d bytes, the limit is %d", rec.Name, info.Size(), maxImageSize-1)
	}

	// Record only values measured from the bytes that were written.
	rec.Size, rec.SHA256 = info.Size(), hexSum(imageSum)
	rec.RawSize, rec.RawSHA256 = l.size, hexSum(rawSum)
	rec.Kernel, rec.Initramfs = extents[0], extents[1]
	return nil
}

// build checks the inputs and creates an image and its record in a directory.
// The paths are the kernel, the initramfs and, for workloads, the root.
func build(rec record, paths []string, out string) error {
	// Open every input and check its format before starting to compress.
	var files []*os.File
	var contents []io.Reader
	var sizes []int64
	for _, path := range paths {
		f, size, err := openInput(path)
		if err != nil {
			return err
		}
		defer f.Close()
		files = append(files, f)
		contents = append(contents, f)
		sizes = append(sizes, size)
	}
	if err := checkKernel(files[0], sizes[0], rec.CPU, rec.KernelRelease); err != nil {
		return err
	}
	if err := checkInitramfs(io.NewSectionReader(files[1], 0, sizes[1]), rec.KernelRelease); err != nil {
		return err
	}
	if len(files) == rootPartition {
		if err := checkRoot(files[2], sizes[2]); err != nil {
			return err
		}
	}

	// Writing the image completes the record, which is then encoded beside it.
	l := newLayout(imageID(rec), sizes)
	if err := os.MkdirAll(out, 0o755); err != nil {
		return err
	}
	return createOutputs(filepath.Join(out, rec.Name), func(f *os.File) error {
		return writeImage(f, &rec, l, contents)
	}, func(f *os.File) error {
		data, err := rec.encode()
		if err != nil {
			return err
		}
		_, err = f.Write(data)
		return err
	})
}

// verify checks a compressed image against the record beside it.
func verify(path string) error {
	data, err := os.ReadFile(path + ".json")
	if err != nil {
		return err
	}
	rec, err := decodeRecord(data)
	if err != nil {
		return err
	}
	if err := rec.checkIdentity(); err != nil {
		return err
	}
	if rec.Name != filepath.Base(path) {
		return fmt.Errorf("record describes %s", rec.Name)
	}

	// Check the compressed bytes before giving them to the decompressor.
	f, size, err := openInput(path)
	if err != nil {
		return err
	}
	defer f.Close()
	if size != rec.Size || size >= maxImageSize {
		return fmt.Errorf("unexpected image size %d", size)
	}
	sum := sha256.New()
	if _, err := io.Copy(sum, f); err != nil {
		return err
	}
	if hexSum(sum) != rec.SHA256 {
		return errors.New("image checksum mismatch")
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return err
	}

	// Closing the pipe early stops zstd if the disk is invalid or too long.
	cmd := exec.Command("zstd", "-dc")
	cmd.Stdin = f
	cmd.Stderr = os.Stderr
	stream, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return err
	}
	verifyErr := verifyRaw(stream, rec)
	stream.Close()
	err = cmd.Wait()
	if verifyErr != nil {
		return verifyErr
	}
	return err
}

// extract writes the exact kernel and initramfs of an uncompressed disk to a
// directory. The disk needs no record because its GPT holds the sizes.
func extract(path, out string) error {
	f, size, err := openInput(path)
	if err != nil {
		return err
	}
	defer f.Close()

	// Check both partition tables before trusting any offset.
	head := make([]byte, alignment)
	if _, err := io.ReadFull(f, head); err != nil {
		return fmt.Errorf("read partition table: %w", err)
	}
	l, err := parseLayout(head, size)
	if err != nil {
		return err
	}
	tail := make([]byte, tailSize)
	if _, err := f.ReadAt(tail, size-tailSize); err != nil {
		return fmt.Errorf("read backup partition table: %w", err)
	}
	if err := l.checkTail(tail); err != nil {
		return err
	}

	// The root stays in the disk, where the guest uses it.
	if err := os.MkdirAll(out, 0o755); err != nil {
		return err
	}
	for _, p := range l.parts[:2] {
		err := createFile(filepath.Join(out, p.name), func(dst *os.File) error {
			_, err := io.CopyN(dst, io.NewSectionReader(f, p.offset, p.size), p.size)
			return err
		})
		if err != nil {
			return fmt.Errorf("extract %s: %w", p.name, err)
		}
	}
	return nil
}

// parseFlags parses command flags and rejects positional arguments.
func parseFlags(flags *flag.FlagSet, args []string) error {
	if err := flags.Parse(args); err != nil {
		return err
	}
	if flags.NArg() != 0 {
		return fmt.Errorf("unexpected argument %q", flags.Arg(0))
	}
	return nil
}

// runBuild turns the build flags into a record and a list of inputs.
func runBuild(args []string) error {
	var rec record
	var kernel, initramfs, root, out string
	flags := flag.NewFlagSet("build", flag.ExitOnError)
	flags.StringVar(&rec.Kind, "kind", "", "utility, container, kubernetes or debian")
	flags.StringVar(&rec.CPU, "cpu", "", "amd64 or arm64")
	flags.StringVar(&rec.KernelRelease, "release", "", "kernel release, such as 7.3.11-xetaplex.1")
	flags.StringVar(&rec.Distro, "distro", "", "alpine or debian")
	flags.StringVar(&rec.DistroVersion, "distro-version", "", "distribution version")
	flags.StringVar(&rec.RuntimeVersion, "runtime-version", "", "runtime version, for container and kubernetes only")
	flags.StringVar(&kernel, "kernel", "", "bzImage for amd64 or uncompressed Image for arm64")
	flags.StringVar(&initramfs, "initramfs", "", "gzip-compressed newc archive")
	flags.StringVar(&root, "root", "", "raw ext4 filesystem, for all kinds except utility")
	flags.StringVar(&out, "out", ".", "output directory")
	if err := parseFlags(flags, args); err != nil {
		return err
	}

	// Only workloads have a root partition, and they always need one.
	rec.setDerived()
	if err := rec.checkIdentity(); err != nil {
		return err
	}
	paths := []string{kernel, initramfs}
	if root != "" {
		paths = append(paths, root)
	}
	if (root != "") != kinds[rec.Kind].root {
		return errors.New("-root is required for every kind except utility, which has none")
	}
	return build(rec, paths, out)
}

// run selects a command and parses its flags.
func run(args []string) error {
	if len(args) == 0 {
		return errors.New(usage)
	}
	var image, out string
	switch args[0] {
	case "build":
		return runBuild(args[1:])
	case "verify":
		flags := flag.NewFlagSet("verify", flag.ExitOnError)
		flags.StringVar(&image, "image", "", "compressed .img.zst file with its .json record beside it")
		if err := parseFlags(flags, args[1:]); err != nil {
			return err
		}
		return verify(image)
	case "extract":
		flags := flag.NewFlagSet("extract", flag.ExitOnError)
		flags.StringVar(&image, "image", "", "uncompressed .img file")
		flags.StringVar(&out, "out", ".", "output directory")
		if err := parseFlags(flags, args[1:]); err != nil {
			return err
		}
		return extract(image, out)
	}
	return errors.New(usage)
}

// main reports a failed command on stderr.
func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
