// SPDX-License-Identifier: MIT

// Command kernel_release assembles, signs and verifies the files of one guest
// image release. It uses local files only and never uses the network. It reads
// private seeds from stdin only and never creates or stores them.
package main

import (
	"crypto/sha256"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
)

// usage names the commands. Each command prints its own flags with -h.
const usage = "usage: kernel_release assemble|public|sign|verify|verify-manifest [flags]"

// manifestName is the file name of the release manifest.
const manifestName = "release.json"

// maxManifestSize bounds release.json before it is authenticated.
const maxManifestSize = 1 << 20

// readSmall reads a regular file of limited size into memory.
func readSmall(path string, limit int64) ([]byte, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() || info.Size() > limit {
		return nil, fmt.Errorf("%s is not a regular file of at most %d bytes", path, limit)
	}
	return os.ReadFile(path)
}

// checkPrograms finds the external programs before any long step.
func checkPrograms(kernelDisk string) error {
	for _, program := range []string{kernelDisk, "zstd"} {
		if _, err := exec.LookPath(program); err != nil {
			return fmt.Errorf("find program %q: %w", program, err)
		}
	}
	return nil
}

// checkListing requires the directory to hold exactly the release files. This
// also rejects a public key that came with the release.
func checkListing(dir string, m manifest, signed bool) error {
	// Collect the expected names from the validated manifest.
	expected := map[string]bool{manifestName: true}
	if signed {
		expected[signatureName] = true
	}
	for _, img := range m.Images {
		expected[img.Name] = true
	}
	for _, set := range m.Sources {
		for _, p := range set.Parts {
			expected[p.Name] = true
		}
	}

	// Directory entries are unique, so an equal count means that none is missing.
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if !expected[entry.Name()] || !entry.Type().IsRegular() {
			return fmt.Errorf("unexpected entry %q in %s", entry.Name(), dir)
		}
	}
	if len(entries) != len(expected) {
		return fmt.Errorf("found %d files in %s, expected %d", len(entries), dir, len(expected))
	}
	return nil
}

// checkImage runs kernel_disk on one image. That program expects a record
// beside the image, so give it one from the manifest in a temporary directory.
func checkImage(kernelDisk, dir string, img image) error {
	target, err := filepath.Abs(filepath.Join(dir, img.Name))
	if err != nil {
		return err
	}
	record, err := encode(img)
	if err != nil {
		return err
	}
	temporary, err := os.MkdirTemp("", "kernel-release-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(temporary)
	link := filepath.Join(temporary, img.Name)
	err = errors.Join(os.Symlink(target, link), os.WriteFile(link+".json", record, 0o600))
	if err != nil {
		return err
	}

	// This checks the compressed file, the disk and both boot files. Keep
	// stdout free for the inventory.
	cmd := exec.Command(kernelDisk, "verify", "-image", link)
	cmd.Stdout = os.Stderr
	cmd.Stderr = os.Stderr
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("verify %s: %w", img.Name, err)
	}
	return nil
}

// writeInventory lists all release files in the format of sha256sum.
func writeInventory(w io.Writer, m manifest, data, signature []byte) error {
	var files []part
	for _, img := range m.Images {
		files = append(files, part{Name: img.Name, SHA256: img.SHA256})
	}
	for _, set := range m.Sources {
		files = append(files, set.Parts...)
	}

	// The manifest cannot list itself or its signature.
	files = append(files, part{Name: manifestName, SHA256: fmt.Sprintf("%x", sha256.Sum256(data))})
	if signature != nil {
		files = append(files, part{Name: signatureName, SHA256: fmt.Sprintf("%x", sha256.Sum256(signature))})
	}
	for _, f := range files {
		if _, err := fmt.Fprintf(w, "%s  %s\n", f.SHA256, f.Name); err != nil {
			return err
		}
	}
	return nil
}

// verify checks a complete release directory and prints its inventory. Without
// keys it skips the signature check. The source mapping is known only during
// assembly and is empty otherwise.
func verify(dir string, keys *publicKeys, kernelDisk string, sources sourceProof, stdout io.Writer) error {
	if err := checkPrograms(kernelDisk); err != nil {
		return err
	}

	// A missing signature is acceptable only if nobody asked to check it.
	data, err := readSmall(filepath.Join(dir, manifestName), maxManifestSize)
	if err != nil {
		return err
	}
	signature, err := readSmall(filepath.Join(dir, signatureName), maxPairSize)
	if err != nil && (keys != nil || !errors.Is(err, fs.ErrNotExist)) {
		return err
	}

	// Authenticate the exact bytes before parsing them.
	if keys != nil {
		if err := keys.verify(data, signature); err != nil {
			return err
		}
	}
	m, err := decodeManifest(data)
	if err != nil {
		return fmt.Errorf("%s: %w", manifestName, err)
	}
	if err := checkListing(dir, m, signature != nil); err != nil {
		return err
	}

	// Check digests before giving any file to a decompressor.
	for _, set := range m.Sources {
		if err := checkSourceFiles(dir, set); err != nil {
			return err
		}
		if err := readSources(dir, set, sources.paths(set.ID)); err != nil {
			return err
		}
	}
	for i, img := range m.Images {
		// kernel_disk accepts only the required source sets of a kind. The sets
		// do not depend on disk bytes, and decodeManifest has checked them.
		img.SourceSets = kinds[i/len(cpus)].sources
		if err := checkImage(kernelDisk, dir, img); err != nil {
			return err
		}
	}
	return writeInventory(stdout, m, data, signature)
}

// readRecords returns the kernel_disk records of all images in manifest order.
func readRecords(dir string) ([]image, error) {
	var images []image
	for _, k := range kinds {
		for _, cpu := range cpus {
			path := filepath.Join(dir, imageName(k.name, cpu)+".json")
			data, err := readSmall(path, maxManifestSize)
			if err != nil {
				return nil, err
			}
			img, err := decode[image](data)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", path, err)
			}
			images = append(images, img)
		}
	}
	return images, nil
}

// fill copies all files to a new release directory and writes the manifest
// last, so an interrupted copy never looks complete.
func fill(m manifest, sources sourceProof, in, out string) error {
	// The mapping must describe these exact source archives.
	for _, proof := range sources.Sets {
		set, err := copySources(proof.ID, in, out, partSize)
		if err != nil {
			return err
		}
		if set.SHA256 != proof.SHA256 {
			return fmt.Errorf("sources.json describes a different %s", sourceName(set.ID))
		}
		m.Sources = append(m.Sources, set)
	}
	for _, img := range m.Images {
		if err := copyImage(img.Name, in, out); err != nil {
			return err
		}
	}
	data, err := encode(m)
	if err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(out, manifestName), data, 0o644)
}

// assemble creates and verifies a release directory from the caller's release
// fields and an input directory.
func assemble(m manifest, in, out, kernelDisk string, stdout io.Writer) error {
	// Check all metadata and evidence before copying large files.
	if err := checkPrograms(kernelDisk); err != nil {
		return err
	}
	images, err := readRecords(in)
	if err != nil {
		return err
	}
	m.Images = images
	if err := m.checkRelease(); err != nil {
		return err
	}
	if err := m.checkImages(digests{}); err != nil {
		return err
	}
	sources, err := checkProofs(in, m)
	if err != nil {
		return err
	}

	// Mkdir fails if the directory exists, so cleanup removes only new files.
	if err := os.Mkdir(out, 0o755); err != nil {
		return err
	}
	err = fill(m, sources, in, out)
	if err == nil {
		err = verify(out, nil, kernelDisk, sources, stdout)
	}
	if err != nil {
		return errors.Join(err, os.RemoveAll(out))
	}
	return nil
}

// withdrawals adds new tags to those of the previous release, because each
// release must repeat all earlier withdrawals. The path none means that there
// is no previous release.
func withdrawals(previous string, added []string) ([]string, error) {
	// Start with an empty list, which JSON distinguishes from a missing one.
	tags := append([]string{}, added...)
	switch previous {
	case "":
		return nil, errors.New("-previous is required, use none for the first release")
	case "none":
	default:
		data, err := readSmall(previous, maxManifestSize)
		if err != nil {
			return nil, err
		}
		m, err := decodeManifest(data)
		if err != nil {
			return nil, fmt.Errorf("%s: %w", previous, err)
		}
		tags = append(tags, m.WithdrawnTags...)
	}
	slices.Sort(tags)
	return slices.Compact(tags), nil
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

// runAssemble turns the assemble flags into the release fields.
func runAssemble(args []string, stdout io.Writer) error {
	m := manifest{Schema: 1, Repository: repository}
	var in, out, kernelDisk, previous string
	var added []string
	flags := flag.NewFlagSet("assemble", flag.ExitOnError)
	flags.StringVar(&m.Tag, "tag", "", "release tag, such as kernel-7.3.11-xetaplex.1")
	flags.StringVar(&m.SourceCommit, "source-commit", "", "full ID of the commit that the images were built from")
	flags.StringVar(&m.CreatedAt, "created-at", "", "release time, such as 2026-12-28T12:00:00Z")
	flags.Int64Var(&m.GuestABI, "guest-abi", 0, "version of the interface between host and guest")
	flags.StringVar(&previous, "previous", "", "verified release.json of the previous release, or none")
	flags.StringVar(&in, "in", "", "directory with images, records, source archives and evidence")
	flags.StringVar(&out, "out", "", "release directory to create")
	flags.StringVar(&kernelDisk, "kernel-disk", "", "kernel_disk program")
	flags.Func("withdraw", "tag of an older release to withdraw, can be repeated", func(tag string) error {
		added = append(added, tag)
		return nil
	})
	if err := parseFlags(flags, args); err != nil {
		return err
	}

	// The tag determines both version fields.
	var err error
	if m.KernelVersion, m.Revision, err = parseTag(m.Tag); err != nil {
		return err
	}
	if m.WithdrawnTags, err = withdrawals(previous, added); err != nil {
		return err
	}
	return assemble(m, in, out, kernelDisk, stdout)
}

// runPublic writes the public key file for the private seeds on stdin.
func runPublic(args []string, stdin io.Reader) error {
	var out string
	flags := flag.NewFlagSet("public", flag.ExitOnError)
	flags.StringVar(&out, "out", "", "public key file to create")
	if err := parseFlags(flags, args); err != nil {
		return err
	}
	if out == "" {
		return errors.New("public requires -out")
	}
	return writePublic(out, stdin)
}

// runSign signs an approved release with the private seeds on stdin.
func runSign(args []string, stdin io.Reader) error {
	var dir, key, approved string
	flags := flag.NewFlagSet("sign", flag.ExitOnError)
	flags.StringVar(&dir, "dir", "", "directory with release.json, receives the signature file")
	flags.StringVar(&key, "public-key", "", "trusted public key file that the private seeds must match")
	flags.StringVar(&approved, "sha256", "", "approved digest of release.json in lowercase hexadecimal")
	if err := parseFlags(flags, args); err != nil {
		return err
	}
	if dir == "" || key == "" || approved == "" {
		return errors.New("sign requires -dir, -public-key and -sha256")
	}
	return signRelease(dir, key, approved, stdin)
}

// runVerify checks an existing release directory.
func runVerify(args []string, stdout io.Writer) error {
	var dir, key, kernelDisk string
	flags := flag.NewFlagSet("verify", flag.ExitOnError)
	flags.StringVar(&dir, "dir", "", "release directory")
	flags.StringVar(&key, "public-key", "", "trusted public key file, checks both signatures")
	flags.StringVar(&kernelDisk, "kernel-disk", "", "kernel_disk program")
	if err := parseFlags(flags, args); err != nil {
		return err
	}

	// Only a missing flag skips the signature check. An empty value is an
	// error, because it usually comes from an unset variable in a script.
	signed := false
	flags.Visit(func(f *flag.Flag) { signed = signed || f.Name == "public-key" })
	var keys *publicKeys
	if signed {
		var err error
		if keys, err = readPublicKeys(key); err != nil {
			return err
		}
	}
	if err := verify(dir, keys, kernelDisk, sourceProof{}, stdout); err != nil {
		return err
	}

	// Do not let a successful run suggest that the release is authentic.
	if !signed {
		fmt.Fprintln(os.Stderr, "warning: signature not checked, use -public-key")
	}
	return nil
}

// runVerifyManifest authenticates just the metadata. Source recipients and
// withdrawal checks do not need to download unrelated disk images.
func runVerifyManifest(args []string, stdout io.Writer) error {
	flags := flag.NewFlagSet("verify-manifest", flag.ContinueOnError)
	dir := flags.String("dir", "", "directory containing release.json and release.json.sig")
	key := flags.String("public-key", "", "independently trusted public keys")
	if err := parseFlags(flags, args); err != nil {
		return err
	}
	if *dir == "" {
		return errors.New("-dir is required")
	}

	// Return only authenticated, structurally valid bytes to the caller.
	keys, err := readPublicKeys(*key)
	if err != nil {
		return err
	}
	data, err := readSmall(filepath.Join(*dir, manifestName), maxManifestSize)
	if err != nil {
		return err
	}
	sig, err := readSmall(filepath.Join(*dir, signatureName), maxPairSize)
	if err != nil {
		return err
	}
	if err := keys.verify(data, sig); err != nil {
		return err
	}
	if _, err := decodeManifest(data); err != nil {
		return err
	}
	_, err = stdout.Write(data)
	return err
}

// run selects a command. Only public and sign read stdin.
func run(args []string, stdin io.Reader, stdout io.Writer) error {
	if len(args) == 0 {
		return errors.New(usage)
	}
	switch args[0] {
	case "assemble":
		return runAssemble(args[1:], stdout)
	case "public":
		return runPublic(args[1:], stdin)
	case "sign":
		return runSign(args[1:], stdin)
	case "verify-manifest":
		return runVerifyManifest(args[1:], stdout)
	case "verify":
		return runVerify(args[1:], stdout)
	}
	return errors.New(usage)
}

// main reports a failed command on stderr.
func main() {
	if err := run(os.Args[1:], os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
