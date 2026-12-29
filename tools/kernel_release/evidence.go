// SPDX-License-Identifier: MIT

package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
)

// subject ties a statement to the exact bytes of one compressed image.
type subject struct {
	// Name is the file name of the image.
	Name string `json:"name"`

	// SHA256 is the digest of the compressed image.
	SHA256 string `json:"sha256"`
}

// buildProof is the content of build.json. It states which commit the images
// were built from.
type buildProof struct {
	// Schema is the version of this format.
	Schema int `json:"schema"`

	// SourceCommit is the full commit ID.
	SourceCommit string `json:"sourceCommit"`

	// Clean states that the source tree had no other changes.
	Clean bool `json:"clean"`

	// Images lists all images of the build.
	Images []subject `json:"images"`
}

// setProof names the documents that every source archive must contain.
type setProof struct {
	// ID is the source set.
	ID string `json:"id"`

	// SHA256 is the digest of the whole archive.
	SHA256 string `json:"sha256"`

	// Licenses is the archive path of the license texts.
	Licenses string `json:"licenses"`

	// Provenance is the archive path of the origin records.
	Provenance string `json:"provenance"`

	// Rebuild is the archive path of the rebuild instructions.
	Rebuild string `json:"rebuild"`
}

// component maps one shipped component to its source.
type component struct {
	// Name is the component or package name.
	Name string `json:"name"`

	// Version is the shipped version.
	Version string `json:"version"`

	// Set is the source set that holds the source.
	Set string `json:"set"`

	// Path is a file or directory in the source archive.
	Path string `json:"path"`

	// Images lists the file names of the images that contain the component.
	Images []string `json:"images"`
}

// sourceProof is the content of sources.json. It maps the content of all
// images to the source archives.
type sourceProof struct {
	// Schema is the version of this format.
	Schema int `json:"schema"`

	// Images lists all images that the mapping describes.
	Images []subject `json:"images"`

	// Sets lists every source set in manifest order.
	Sets []setProof `json:"sets"`

	// Components lists each shipped component once.
	Components []component `json:"components"`
}

// checkResult is the outcome of one qualification check.
type checkResult struct {
	// Name identifies the check for the person who approves the release.
	Name string `json:"name"`

	// Result must be passed.
	Result string `json:"result"`
}

// imageResult holds the qualification results of one image.
type imageResult struct {
	subject

	// Checks lists every check that ran.
	Checks []checkResult `json:"checks"`
}

// qualificationProof is the content of qualification.json.
type qualificationProof struct {
	// Schema is the version of this format.
	Schema int `json:"schema"`

	// GuestABI is the interface that the host used in the checks.
	GuestABI int64 `json:"guestAbi"`

	// Images holds the results of all images.
	Images []imageResult `json:"images"`
}

// matchImages requires a proof to describe exactly the images of the release.
func matchImages(subjects []subject, images []image) error {
	// Equal lengths and a match for every image leave no room for extras.
	if len(subjects) != len(images) {
		return fmt.Errorf("describes %d images, expected %d", len(subjects), len(images))
	}
	for _, img := range images {
		if !slices.Contains(subjects, subject{img.Name, img.SHA256}) {
			return fmt.Errorf("does not describe %s with digest %s", img.Name, img.SHA256)
		}
	}
	return nil
}

// check requires a clean build of all images from the release commit.
func (p buildProof) check(m manifest) error {
	if p.Schema != 1 {
		return fmt.Errorf("unknown schema %d", p.Schema)
	}
	if p.SourceCommit != m.SourceCommit || !p.Clean {
		return fmt.Errorf("not a clean build of commit %s", m.SourceCommit)
	}
	return matchImages(p.Images, m.Images)
}

// check requires a consistent mapping with at least one component for every
// image in each of its source sets. It does not need the archives.
func (p sourceProof) check(m manifest) error {
	if p.Schema != 1 {
		return fmt.Errorf("unknown schema %d", p.Schema)
	}
	if err := matchImages(p.Images, m.Images); err != nil {
		return err
	}

	// The digests are compared later, when the archives are read.
	if len(p.Sets) != len(sourceIDs) {
		return fmt.Errorf("found %d source sets, expected %d", len(p.Sets), len(sourceIDs))
	}
	for i, set := range p.Sets {
		if set.ID != sourceIDs[i] {
			return fmt.Errorf("found source set %q instead of %s", set.ID, sourceIDs[i])
		}
		for _, path := range []string{set.Licenses, set.Provenance, set.Rebuild} {
			if !fs.ValidPath(path) || path == "." {
				return fmt.Errorf("source set %s has invalid path %q", set.ID, path)
			}
		}
	}

	// Strike out each pair of image and source set that has a component.
	uncovered := map[[2]string]bool{}
	allowed := map[[2]string]bool{}
	for _, img := range m.Images {
		for _, id := range img.SourceSets {
			uncovered[[2]string{img.Name, id}] = true
			allowed[[2]string{img.Name, id}] = true
		}
	}
	for _, c := range p.Components {
		if c.Name == "" || c.Version == "" || len(c.Images) == 0 || !fs.ValidPath(c.Path) || c.Path == "." {
			return fmt.Errorf("component %q is incomplete", c.Name)
		}
		for _, name := range c.Images {
			pair := [2]string{name, c.Set}
			if !allowed[pair] {
				return fmt.Errorf("component %s: source set %q does not belong to image %q", c.Name, c.Set, name)
			}
			delete(uncovered, pair)
		}
	}
	for pair := range uncovered {
		return fmt.Errorf("no component maps %s to source set %s", pair[0], pair[1])
	}
	return nil
}

// paths returns every path that the archive of one source set must contain.
func (p sourceProof) paths(id string) map[string]bool {
	paths := map[string]bool{}
	for _, set := range p.Sets {
		if set.ID == id {
			paths[set.Licenses] = true
			paths[set.Provenance] = true
			paths[set.Rebuild] = true
		}
	}
	for _, c := range p.Components {
		if c.Set == id {
			paths[c.Path] = true
		}
	}
	return paths
}

// check requires at least one check for every image and no other result than
// passed. A skipped check therefore also stops the release.
func (p qualificationProof) check(m manifest) error {
	if p.Schema != 1 {
		return fmt.Errorf("unknown schema %d", p.Schema)
	}
	if p.GuestABI != m.GuestABI {
		return fmt.Errorf("used guest ABI %d, expected %d", p.GuestABI, m.GuestABI)
	}
	var subjects []subject
	for _, img := range p.Images {
		subjects = append(subjects, img.subject)
		if len(img.Checks) == 0 {
			return fmt.Errorf("no checks for %s", img.Name)
		}
		for _, c := range img.Checks {
			if c.Name == "" || c.Result != "passed" {
				return fmt.Errorf("%s: check %q has result %q", img.Name, c.Name, c.Result)
			}
		}
	}
	return matchImages(subjects, m.Images)
}

// readProof parses one evidence file. Unknown fields are errors because a
// misspelled one could hide a missing statement.
func readProof(path string, proof any) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	decoder := json.NewDecoder(f)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(proof); err != nil {
		return fmt.Errorf("%s: %w", path, err)
	}
	if _, err := decoder.Token(); err != io.EOF {
		return fmt.Errorf("%s: unexpected data after the JSON object", path)
	}
	return nil
}

// checkProofs reads and checks all evidence in the input directory. It returns
// the source mapping for the later comparison with the archives.
func checkProofs(dir string, m manifest) (sourceProof, error) {
	var build buildProof
	var sources sourceProof
	var qualification qualificationProof
	err := errors.Join(
		readProof(filepath.Join(dir, "build.json"), &build),
		readProof(filepath.Join(dir, "sources.json"), &sources),
		readProof(filepath.Join(dir, "qualification.json"), &qualification),
	)
	if err != nil {
		return sources, err
	}
	if err := build.check(m); err != nil {
		return sources, fmt.Errorf("build.json: %w", err)
	}
	if err := sources.check(m); err != nil {
		return sources, fmt.Errorf("sources.json: %w", err)
	}
	if err := qualification.check(m); err != nil {
		return sources, fmt.Errorf("qualification.json: %w", err)
	}
	return sources, nil
}
