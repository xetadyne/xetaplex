// SPDX-License-Identifier: MIT

package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"regexp"
	"slices"
	"strconv"
	"time"
)

// repository is the only repository that a release can name.
const repository = "xetadyne/xetaplex"

// maxFileSize is the exclusive size limit for one GitHub release file.
const maxFileSize = 1 << 31

// maxRawSize bounds an uncompressed disk.
const maxRawSize = 64 << 30

// maxKernelSize is the largest kernel that hosts accept.
const maxKernelSize = 256 << 20

// maxInitramfsSize is the largest compressed initramfs that hosts accept.
const maxInitramfsSize = 1 << 30

// maxParts is the largest count that a three-digit part suffix can hold.
const maxParts = 999

// alignment is the partition alignment. The first and last blocks of a disk
// are also this large and hold only partition tables.
const alignment = 1 << 20

// timeLayout is RFC 3339 in UTC with whole seconds.
const timeLayout = "2006-01-02T15:04:05Z"

// tagPattern captures the kernel version and the revision of a release tag.
var tagPattern = regexp.MustCompile(`^kernel-((?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2})-xetaplex\.([1-9][0-9]{0,8})$`)

// commitPattern matches a full Git commit ID.
var commitPattern = regexp.MustCompile(`^[0-9a-f]{40}$`)

// digestPattern matches a lowercase SHA-256 digest.
var digestPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)

// versionPattern matches distribution and runtime versions.
var versionPattern = regexp.MustCompile(`^[0-9A-Za-z][0-9A-Za-z.+~-]{0,63}$`)

// kind holds the properties that all images of one kind share.
type kind struct {
	name    string
	distro  string
	runtime bool
	root    int
	sources []string
}

// kinds lists the image kinds in manifest order with the source sets that each
// one needs. Debian images boot with the shared Alpine initramfs.
var kinds = []kind{
	{"utility", "alpine", false, 0, []string{"kernel", "alpine"}},
	{"container", "alpine", true, 3, []string{"kernel", "alpine"}},
	{"kubernetes", "alpine", true, 3, []string{"kernel", "alpine", "kubernetes"}},
	{"debian", "debian", false, 3, []string{"kernel", "alpine", "debian"}},
}

// cpus lists the architectures of each kind in manifest order.
var cpus = []string{"amd64", "arm64"}

// sourceIDs lists the source sets in manifest order.
var sourceIDs = []string{"kernel", "alpine", "debian", "kubernetes"}

// extent locates exact content in an uncompressed disk.
type extent struct {
	// Offset is the first byte.
	Offset int64 `json:"offset"`

	// Size excludes any padding.
	Size int64 `json:"size"`

	// SHA256 is the digest of the content.
	SHA256 string `json:"sha256"`
}

// image describes one compressed disk. Its fields and their order equal the
// record that kernel_disk writes beside an image.
type image struct {
	// Kind is utility, container, kubernetes or debian.
	Kind string `json:"kind"`

	// CPU is amd64 or arm64.
	CPU string `json:"cpu"`

	// Name is the file name of the compressed image.
	Name string `json:"name"`

	// Size is the compressed size in bytes.
	Size int64 `json:"size"`

	// SHA256 is the digest of the compressed image.
	SHA256 string `json:"sha256"`

	// RawSize is the size of the uncompressed disk in bytes.
	RawSize int64 `json:"rawSize"`

	// RawSHA256 is the digest of the uncompressed disk.
	RawSHA256 string `json:"rawSha256"`

	// KernelRelease is the output of uname -r in the guest.
	KernelRelease string `json:"kernelRelease"`

	// Distro is alpine or debian.
	Distro string `json:"distro"`

	// DistroVersion is the version of the distribution.
	DistroVersion string `json:"distroVersion"`

	// RuntimeVersion is present for container and kubernetes images only.
	RuntimeVersion string `json:"runtimeVersion,omitempty"`

	// Kernel locates the kernel.
	Kernel extent `json:"kernel"`

	// Initramfs locates the compressed initramfs.
	Initramfs extent `json:"initramfs"`

	// RootPartition is absent for utility images.
	RootPartition int `json:"rootPartition,omitempty"`

	// SourceSets lists the source sets that cover the image.
	SourceSets []string `json:"sourceSets"`
}

// part describes one published file of a source set.
type part struct {
	// Name is the file name.
	Name string `json:"name"`

	// Size is the file size in bytes.
	Size int64 `json:"size"`

	// SHA256 is the digest of the file.
	SHA256 string `json:"sha256"`
}

// sourceSet describes one source archive and the files that hold it.
type sourceSet struct {
	// ID is kernel, alpine, debian or kubernetes.
	ID string `json:"id"`

	// Size is the size of the whole archive in bytes.
	Size int64 `json:"size"`

	// SHA256 is the digest of the whole archive.
	SHA256 string `json:"sha256"`

	// Parts lists the files to concatenate, in order.
	Parts []part `json:"parts"`
}

// manifest is the content of release.json. Its field order is the order in
// the published file.
type manifest struct {
	// Schema is the version of this format.
	Schema int `json:"schema"`

	// Repository is the GitHub repository of the release.
	Repository string `json:"repository"`

	// Tag names the release and determines the next two versions.
	Tag string `json:"tag"`

	// SourceCommit is the commit that the release was built from.
	SourceCommit string `json:"sourceCommit"`

	// KernelVersion is the upstream Linux version.
	KernelVersion string `json:"kernelVersion"`

	// Revision identifies the build of one kernel version, starting at 1.
	Revision int `json:"revision"`

	// CreatedAt is the release time in UTC.
	CreatedAt string `json:"createdAt"`

	// GuestABI identifies the interface between the host and the guest.
	GuestABI int64 `json:"guestAbi"`

	// Images lists one image for every kind and CPU.
	Images []image `json:"images"`

	// Sources lists every source set.
	Sources []sourceSet `json:"sources"`

	// WithdrawnTags lists all releases that must no longer be used, in
	// ascending byte order.
	WithdrawnTags []string `json:"withdrawnTags"`
}

// digests maps every digest in a manifest to the size of its content.
type digests map[string]int64

// add checks the size and digest of some content. One digest with two sizes
// cannot be genuine, so it is an error.
func (d digests) add(name string, size, limit int64, sum string) error {
	if size < 1 || size > limit {
		return fmt.Errorf("%s has invalid size %d", name, size)
	}
	if !digestPattern.MatchString(sum) {
		return fmt.Errorf("%s has invalid digest %q", name, sum)
	}
	if known, ok := d[sum]; ok && known != size {
		return fmt.Errorf("%s has the digest of content with another size", name)
	}
	d[sum] = size
	return nil
}

// parseTag splits a release tag into its kernel version and revision.
func parseTag(tag string) (string, int, error) {
	match := tagPattern.FindStringSubmatch(tag)
	if match == nil {
		return "", 0, fmt.Errorf("invalid tag %q", tag)
	}
	revision, err := strconv.Atoi(match[2])
	return match[1], revision, err
}

// tagNumbers returns the three version numbers and the revision of a tag that
// parseTag accepts. slices.Compare orders the results by age.
func tagNumbers(tag string) []int {
	n := make([]int, 4)
	fmt.Sscanf(tag, "kernel-%d.%d.%d-xetaplex.%d", &n[0], &n[1], &n[2], &n[3])
	return n
}

// validSourceSets requires known sets in manifest order without duplicates.
// They must include the required sets, but an image can need others as well.
func validSourceSets(sets, required []string) bool {
	last := -1
	for _, id := range sets {
		// An unknown set has the index -1, which is never above the last one.
		index := slices.Index(sourceIDs, id)
		if index <= last {
			return false
		}
		last = index
	}
	for _, id := range required {
		if !slices.Contains(sets, id) {
			return false
		}
	}
	return true
}

// imageName returns the file name of a compressed image.
func imageName(kind, cpu string) string {
	return fmt.Sprintf("xetaplex-%s-%s.img.zst", kind, cpu)
}

// sourceName returns the file name of a complete source archive.
func sourceName(id string) string { return "sources-" + id + ".tar.zst" }

// partName returns the file name of one part, counting from zero. An archive
// in a single file has no suffix.
func partName(id string, index, count int) string {
	if count == 1 {
		return sourceName(id)
	}
	return fmt.Sprintf("%s.part%03d", sourceName(id), index+1)
}

// alignUp rounds a byte offset up to the partition alignment.
func alignUp(n int64) int64 {
	return (n + alignment - 1) / alignment * alignment
}

// check validates one image against its position in the manifest.
func (img image) check(k kind, cpu, release string, seen digests) error {
	// The position determines everything except versions, additional source
	// sets and measured values.
	name := imageName(k.name, cpu)
	if img.Kind != k.name || img.CPU != cpu || img.Name != name {
		return fmt.Errorf("found image %q instead of %s", img.Name, name)
	}
	if img.KernelRelease != release {
		return fmt.Errorf("%s has kernel release %q, expected %s", name, img.KernelRelease, release)
	}
	if img.Distro != k.distro || !versionPattern.MatchString(img.DistroVersion) {
		return fmt.Errorf("%s has invalid distro %q %q", name, img.Distro, img.DistroVersion)
	}
	if k.runtime != versionPattern.MatchString(img.RuntimeVersion) || !k.runtime && img.RuntimeVersion != "" {
		return fmt.Errorf("%s has invalid runtime version %q", name, img.RuntimeVersion)
	}
	if img.RootPartition != k.root {
		return fmt.Errorf("%s has invalid root partition %d", name, img.RootPartition)
	}
	if !validSourceSets(img.SourceSets, k.sources) {
		return fmt.Errorf("%s has source sets %q, required are %q", name, img.SourceSets, k.sources)
	}

	// Bound every size before using it to calculate positions.
	err := errors.Join(
		seen.add(name, img.Size, maxFileSize-1, img.SHA256),
		seen.add(name+" disk", img.RawSize, maxRawSize, img.RawSHA256),
		seen.add(name+" kernel", img.Kernel.Size, maxKernelSize, img.Kernel.SHA256),
		seen.add(name+" initramfs", img.Initramfs.Size, maxInitramfsSize, img.Initramfs.SHA256),
	)
	if err != nil {
		return err
	}

	// The boot files follow each other between the two partition tables.
	if img.RawSize%alignment != 0 || img.Kernel.Offset != alignment ||
		img.Initramfs.Offset != alignUp(alignment+img.Kernel.Size) ||
		img.Initramfs.Offset+img.Initramfs.Size > img.RawSize-alignment {
		return fmt.Errorf("%s has invalid boot file positions", name)
	}
	return nil
}

// check validates one source set against its position in the manifest.
func (s sourceSet) check(id string, seen digests) error {
	if s.ID != id {
		return fmt.Errorf("found source set %q instead of %s", s.ID, id)
	}
	if len(s.Parts) == 0 || len(s.Parts) > maxParts {
		return fmt.Errorf("source set %s has %d parts", id, len(s.Parts))
	}

	// Part names carry the order, so a reordered list cannot pass.
	var total int64
	for i, p := range s.Parts {
		if want := partName(id, i, len(s.Parts)); p.Name != want {
			return fmt.Errorf("found source file %q instead of %s", p.Name, want)
		}
		if err := seen.add(p.Name, p.Size, maxFileSize-1, p.SHA256); err != nil {
			return err
		}
		total += p.Size
	}

	// The parts must add up to the archive. A single part is the archive.
	if s.Size != total || len(s.Parts) == 1 && s.SHA256 != s.Parts[0].SHA256 {
		return fmt.Errorf("source set %s does not match its parts", id)
	}
	return seen.add("source set "+id, s.Size, total, s.SHA256)
}

// checkRelease validates the fields that do not describe files.
func (m manifest) checkRelease() error {
	if m.Schema != 1 {
		return fmt.Errorf("unknown schema %d", m.Schema)
	}
	if m.Repository != repository {
		return fmt.Errorf("unexpected repository %q", m.Repository)
	}
	version, revision, err := parseTag(m.Tag)
	if err != nil {
		return err
	}
	if m.KernelVersion != version || m.Revision != revision {
		return fmt.Errorf("kernel version or revision does not match %s", m.Tag)
	}
	if !commitPattern.MatchString(m.SourceCommit) {
		return fmt.Errorf("invalid source commit %q", m.SourceCommit)
	}

	// Go accepts fractional seconds here, so compare the formatted result.
	created, err := time.Parse(timeLayout, m.CreatedAt)
	if err != nil || created.Format(timeLayout) != m.CreatedAt {
		return fmt.Errorf("creation time %q is not UTC with whole seconds", m.CreatedAt)
	}

	// Any positive ABI is valid, including one that a reader cannot boot.
	if m.GuestABI < 1 || m.GuestABI > math.MaxInt32 {
		return fmt.Errorf("invalid guest ABI %d", m.GuestABI)
	}

	// Strict ordering also rejects duplicate withdrawals. JSON null would
	// decode to a nil slice, but the list must always be present.
	if m.WithdrawnTags == nil {
		return errors.New("withdrawn tags are missing")
	}
	for i, tag := range m.WithdrawnTags {
		if _, _, err := parseTag(tag); err != nil {
			return fmt.Errorf("withdrawn tags: %w", err)
		}
		if slices.Compare(tagNumbers(tag), tagNumbers(m.Tag)) >= 0 {
			return fmt.Errorf("withdrawn tag %s is not older than %s", tag, m.Tag)
		}
		if i > 0 && m.WithdrawnTags[i-1] >= tag {
			return errors.New("withdrawn tags are not in strict ascending order")
		}
	}
	return nil
}

// checkImages requires exactly one valid image for every kind and CPU.
func (m manifest) checkImages(seen digests) error {
	if len(m.Images) != len(kinds)*len(cpus) {
		return fmt.Errorf("found %d images, expected %d", len(m.Images), len(kinds)*len(cpus))
	}
	release := fmt.Sprintf("%s-xetaplex.%d", m.KernelVersion, m.Revision)
	for i, img := range m.Images {
		cpu := i % len(cpus)
		if err := img.check(kinds[i/len(cpus)], cpus[cpu], release, seen); err != nil {
			return err
		}

		// All kinds share the kernel of the first image for their CPU.
		if img.Kernel != m.Images[cpu].Kernel {
			return fmt.Errorf("%s has a different kernel from %s", img.Name, m.Images[cpu].Name)
		}
	}
	return nil
}

// checkSources requires exactly one valid entry for every source set.
func (m manifest) checkSources(seen digests) error {
	if len(m.Sources) != len(sourceIDs) {
		return fmt.Errorf("found %d source sets, expected %d", len(m.Sources), len(sourceIDs))
	}
	for i, set := range m.Sources {
		if err := set.check(sourceIDs[i], seen); err != nil {
			return err
		}
	}
	return nil
}

// encode returns canonical JSON, including the final newline.
func encode(value any) ([]byte, error) {
	data, err := json.MarshalIndent(value, "", "  ")
	return append(data, '\n'), err
}

// decode accepts only the exact bytes that encode produces for the same value.
// This rejects unknown, duplicate, missing and reordered fields as well as
// trailing data.
func decode[T any](data []byte) (T, error) {
	var value T
	if err := json.Unmarshal(data, &value); err != nil {
		return value, err
	}
	canonical, err := encode(value)
	if err != nil {
		return value, err
	}
	if !bytes.Equal(canonical, data) {
		return value, errors.New("JSON is not in canonical form")
	}
	return value, nil
}

// decodeManifest parses and validates a complete release.json.
func decodeManifest(data []byte) (manifest, error) {
	m, err := decode[manifest](data)
	if err != nil {
		return m, err
	}
	if err := m.checkRelease(); err != nil {
		return m, err
	}
	seen := digests{}
	if err := m.checkImages(seen); err != nil {
		return m, err
	}
	return m, m.checkSources(seen)
}
