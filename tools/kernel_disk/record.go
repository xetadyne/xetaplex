// SPDX-License-Identifier: MIT

package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
)

// maxImageSize is the exclusive size limit for one GitHub release file.
const maxImageSize = 1 << 31

// rootPartition is the partition number of the root filesystem.
const rootPartition = 3

// releasePattern matches kernel releases such as 7.3.11-xetaplex.1.
var releasePattern = regexp.MustCompile(`^[0-9]+\.[0-9]+\.[0-9]+-xetaplex\.[1-9][0-9]*$`)

// versionPattern matches distribution and runtime versions.
var versionPattern = regexp.MustCompile(`^[0-9A-Za-z][0-9A-Za-z.+~-]{0,63}$`)

// kind holds the properties that all images of one kind share.
type kind struct {
	distro  string
	runtime bool
	root    bool
	sources []string
}

// kinds lists every supported image kind and its source sets in order.
var kinds = map[string]kind{
	"utility":    {"alpine", false, false, []string{"kernel", "alpine"}},
	"container":  {"alpine", true, true, []string{"kernel", "alpine"}},
	"kubernetes": {"alpine", true, true, []string{"kernel", "alpine", "kubernetes"}},
	"debian":     {"debian", false, true, []string{"kernel", "alpine", "debian"}},
}

// extent locates exact content in the uncompressed disk.
type extent struct {
	// Offset is the first byte.
	Offset int64 `json:"offset"`

	// Size excludes any padding.
	Size int64 `json:"size"`

	// SHA256 is the lowercase digest of the content.
	SHA256 string `json:"sha256"`
}

// record is one entry of the images array in release.json. Its field order is
// the order in the published file.
type record struct {
	// Kind is a key of the kinds table.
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

	// SourceSets lists the source archives that cover the image.
	SourceSets []string `json:"sourceSets"`
}

// setDerived fills the fields that follow from the kind and CPU.
func (r *record) setDerived() {
	k := kinds[r.Kind]
	r.Name = fmt.Sprintf("xetaplex-%s-%s.img.zst", r.Kind, r.CPU)
	r.SourceSets = k.sources
	if k.root {
		r.RootPartition = rootPartition
	}
}

// checkIdentity validates every field that does not depend on image bytes.
func (r record) checkIdentity() error {
	// Reject unknown combinations before comparing the derived fields.
	k, ok := kinds[r.Kind]
	if !ok {
		return fmt.Errorf("unsupported kind %q", r.Kind)
	}
	if r.CPU != "amd64" && r.CPU != "arm64" {
		return fmt.Errorf("unsupported CPU %q", r.CPU)
	}
	want := record{Kind: r.Kind, CPU: r.CPU}
	want.setDerived()
	if r.Name != want.Name || r.RootPartition != want.RootPartition || !slices.Equal(r.SourceSets, want.SourceSets) {
		return fmt.Errorf("name, root partition or source sets do not match %s on %s", r.Kind, r.CPU)
	}

	// Check the values that the caller supplies for this kind.
	if !releasePattern.MatchString(r.KernelRelease) {
		return fmt.Errorf("invalid kernel release %q", r.KernelRelease)
	}
	if r.Distro != k.distro {
		return fmt.Errorf("%s requires distro %s, got %q", r.Kind, k.distro, r.Distro)
	}
	if !versionPattern.MatchString(r.DistroVersion) {
		return fmt.Errorf("invalid distro version %q", r.DistroVersion)
	}
	if k.runtime && !versionPattern.MatchString(r.RuntimeVersion) {
		return fmt.Errorf("%s requires a runtime version, got %q", r.Kind, r.RuntimeVersion)
	}
	if !k.runtime && r.RuntimeVersion != "" {
		return fmt.Errorf("%s does not take a runtime version", r.Kind)
	}
	return nil
}

// encode returns the canonical JSON file, including the final newline.
func (r record) encode() ([]byte, error) {
	data, err := json.MarshalIndent(r, "", "  ")
	return append(data, '\n'), err
}

// decodeRecord accepts only the exact bytes that encode produces. This rejects
// unknown, duplicate, missing and reordered fields as well as trailing data.
func decodeRecord(data []byte) (record, error) {
	var r record
	if err := json.Unmarshal(data, &r); err != nil {
		return r, err
	}
	canonical, err := r.encode()
	if err != nil {
		return r, err
	}
	if !bytes.Equal(canonical, data) {
		return r, errors.New("image record is not in canonical form")
	}
	return r, nil
}
