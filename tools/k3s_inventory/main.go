// SPDX-License-Identifier: MIT

// Command k3s_inventory traces pinned K3s executables and air-gap archives.
// It records evidence for source collection without installing files,
// executing their contents or resolving registry references.
package main

import (
	"archive/tar"
	"bufio"
	"compress/gzip"
	"crypto/sha256"
	"debug/buildinfo"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"sort"
	"strings"
)

// release identifies the upstream release whose checksums were reviewed.
const release = "v1.35.11+k3s1"

// pins restrict parsing to the reviewed release files.
var pins = map[string]string{
	"amd64": "a6b64d13f6fefd1d8580bf8e287771d46c96136031190982d13ba44aada0634d",
	"arm64": "c0ddd11f4fca0dfa9962597f5501abb6569c1ebb4bc779fb8abf3e109b4e4dac",
	"list":  "106263b6696161a5bbc53bf2bca6d3e8c211a8af3aa185544ca643111d6cd85f",
}

// entry describes the archive's native per-platform manifest.
type entry struct {
	Config   string
	RepoTags []string
	Layers   []string
}

// config carries upstream build hints and uncompressed layer identities.
type config struct {
	Architecture string
	OS           string
	Config       struct{ Labels map[string]string }
	RootFS       struct {
		DiffIDs []string `json:"diff_ids"`
	}
}

// image binds a release name to its ordered layers and build hints.
type image struct {
	Name     string   `json:"name"`
	Config   string   `json:"config"`
	Source   string   `json:"sourceHint,omitempty"`
	Revision string   `json:"revisionHint,omitempty"`
	Layers   []string `json:"layers"`
}

// layer records all regular files, even if a later layer hides them.
type layer struct {
	DiffID   string              `json:"diffID"`
	Files    []file              `json:"files"`
	Packages []map[string]string `json:"packages,omitempty"`
}

// file includes a digest for each regular file and identifies links.
type file struct {
	Charts   []chart              `json:"charts,omitempty"`
	ELF      bool                 `json:"elf,omitempty"`
	Go       *buildinfo.BuildInfo `json:"go,omitempty"`
	HardLink bool                 `json:"hardLink,omitempty"`
	Path     string               `json:"path"`
	Size     int64                `json:"size"`
	SHA256   string               `json:"sha256,omitempty"`
	Target   string               `json:"linkTarget,omitempty"`
}

// inventory keeps shared layers once per CPU. Labels are leads for a reviewer.
type inventory struct {
	Release string           `json:"release"`
	CPU     string           `json:"cpu"`
	Archive string           `json:"archiveSha256"`
	List    string           `json:"imageListSha256"`
	Images  []image          `json:"images"`
	Layers  map[string]layer `json:"layers"`
}

// packages reads the fields needed to locate exact Alpine or Debian sources.
func packages(r io.Reader, apk bool) ([]map[string]string, error) {
	keys := map[string]string{"Package": "package", "Version": "version", "Source": "source", "Architecture": "arch"}
	manager := "dpkg"
	if apk {
		keys = map[string]string{"P": "package", "V": "version", "o": "source", "A": "arch", "L": "license", "c": "commit"}
		manager = "apk"
	}

	// Retain each record separately, including replacements between layers.
	var result []map[string]string
	record := map[string]string{}
	flush := func() {
		if record["package"] != "" {
			record["manager"] = manager
			result = append(result, record)
		}
		record = map[string]string{}
	}
	scanner := bufio.NewScanner(r)
	for scanner.Scan() {
		line := scanner.Text()
		if line == "" {
			flush()
			continue
		}
		key, value, ok := strings.Cut(line, ":")
		if field := keys[key]; ok && field != "" {
			record[field] = strings.TrimSpace(value)
		}
	}
	flush()
	return result, scanner.Err()
}

// chart records the byte range of a Helm package inside bin/k3s.
type chart struct {
	Name   string `json:"name"`
	Offset int64  `json:"offset"`
	Size   int64  `json:"size"`
	SHA256 string `json:"sha256"`
}

// charts measures the two packaged charts in the pinned K3s build.
// Compare these hashes with the corresponding files in the chart sources.
func charts(cpu string, binary io.ReaderAt) ([]chart, error) {
	records := []chart{
		{Name: "traefik", Offset: 30225952, Size: 174764},
		{Name: "traefik-crd", Offset: 30796320, Size: 218311},
	}
	if cpu == "arm64" {
		records[0].Offset = 30229472
		records[1].Offset = 30799840
	}
	for i, record := range records {
		hash := sha256.New()
		if _, err := io.CopyN(hash, io.NewSectionReader(binary, record.Offset, record.Size), record.Size); err != nil {
			return nil, err
		}
		records[i].SHA256 = fmt.Sprintf("%x", hash.Sum(nil))
	}
	return records, nil
}

// binaryHints identifies Linux binaries independently of their name or mode.
// An ELF without readable Go metadata still needs a source assessment.
func binaryHints(content io.Reader, f *file, cpu string) (err error) {
	if f.Size < 4 {
		return nil
	}
	var magic [4]byte
	if _, err := io.ReadFull(content, magic[:]); err != nil {
		return err
	}
	if string(magic[:]) != "\x7fELF" {
		return nil
	}
	f.ELF = true

	// BuildInfo needs random access. Spool only this file, using a private
	// generated name and never an archive path, then discard it immediately.
	tmp, err := os.CreateTemp("", "k3s-elf-*")
	if err != nil {
		return err
	}
	defer func() {
		tmp.Close()
		if removeErr := os.Remove(tmp.Name()); err == nil {
			err = removeErr
		}
	}()
	if _, err := tmp.Write(magic[:]); err != nil {
		return err
	}
	if _, err := io.Copy(tmp, content); err != nil {
		return err
	}
	// Only the executable payload has these embedded charts.
	if cpu != "" && f.Path == "bin/k3s" {
		f.Charts, err = charts(cpu, tmp)
		if err != nil {
			return err
		}
	}
	if info, err := buildinfo.Read(tmp); err == nil {
		f.Go = info
	}
	return nil
}

// inspectLayer streams a gzip-compressed filesystem without following links.
func inspectLayer(r io.Reader) (layer, error) {
	l := layer{Files: []file{}}
	gz, err := gzip.NewReader(r)
	if err != nil {
		return l, err
	}
	defer gz.Close()
	return inspectTar(gz, "")
}

// inspectTar accounts for every member of an uncompressed archive.
func inspectTar(input io.Reader, cpu string) (layer, error) {
	l := layer{Files: []file{}}

	// Hash tar padding as well as contents for comparison with the config.
	hash := sha256.New()
	stream := io.TeeReader(input, hash)
	t := tar.NewReader(stream)
	for {
		h, err := t.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return l, err
		}
		path := strings.TrimPrefix(h.Name, "./")
		f := file{Path: path, Size: h.Size}
		switch h.Typeflag {
		case tar.TypeLink, tar.TypeSymlink:
			f.HardLink = h.Typeflag == tar.TypeLink
			f.Target = h.Linkname
		case tar.TypeReg:
			// Parse package records while hashing the original file bytes.
			sum := sha256.New()
			content := io.TeeReader(t, sum)
			apk := path == "lib/apk/db/installed" || path == "usr/lib/apk/db/installed"
			if apk || path == "var/lib/dpkg/status" || (strings.HasPrefix(path, "var/lib/dpkg/status.d/") && !strings.HasSuffix(path, ".md5sums")) {
				items, err := packages(content, apk)
				if err != nil {
					return l, err
				}
				l.Packages = append(l.Packages, items...)
			} else if err := binaryHints(content, &f, cpu); err != nil {
				return l, err
			}
			if _, err := io.Copy(io.Discard, content); err != nil {
				return l, err
			}
			f.SHA256 = fmt.Sprintf("%x", sum.Sum(nil))
		case tar.TypeDir:
			continue
		default:
			return l, fmt.Errorf("unsupported file type %d in %s", h.Typeflag, path)
		}
		l.Files = append(l.Files, f)
	}
	if _, err := io.Copy(io.Discard, stream); err != nil {
		return l, err
	}
	l.DiffID = fmt.Sprintf("sha256:%x", hash.Sum(nil))
	return l, nil
}

// blobID converts a tar member name to the OCI digest spelling.
func blobID(name string) string { return strings.Replace(name, "blobs/sha256/", "sha256:", 1) }

// inspect reads the archive once, then joins metadata after the last layer.
func inspect(r io.Reader, cpu string, names []string) (inventory, error) {
	out := inventory{Release: release, CPU: cpu, Archive: pins[cpu], List: pins["list"], Layers: map[string]layer{}}
	t := tar.NewReader(r)
	configs := map[string]config{}
	var entries []entry
	for {
		h, err := t.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return out, err
		}
		if h.Typeflag != tar.TypeReg {
			continue
		}
		if h.Name == "manifest.json" {
			if err := json.NewDecoder(t).Decode(&entries); err != nil {
				return out, err
			}
			continue
		}
		if !strings.HasPrefix(h.Name, "blobs/sha256/") {
			continue
		}

		// The pinned archive contains compressed layers and JSON metadata.
		id := blobID(h.Name)
		sum := sha256.New()
		content := bufio.NewReader(io.TeeReader(t, sum))
		prefix, err := content.Peek(2)
		if err != nil {
			return out, err
		}
		if string(prefix) == "\x1f\x8b" {
			l, err := inspectLayer(content)
			if err != nil {
				return out, fmt.Errorf("%s: %w", id, err)
			}
			out.Layers[id] = l
		} else {
			var c config
			if err := json.NewDecoder(content).Decode(&c); err != nil {
				return out, err
			}
			if c.Architecture != "" {
				configs[id] = c
			}
		}
		if _, err := io.Copy(io.Discard, content); err != nil {
			return out, err
		}
		if id != fmt.Sprintf("sha256:%x", sum.Sum(nil)) {
			return out, fmt.Errorf("invalid blob %s", id)
		}
	}
	if _, err := io.Copy(io.Discard, r); err != nil {
		return out, err
	}

	// Match every upstream tag and every layer before emitting a report.
	return outWithImages(out, entries, configs, names)
}

// outWithImages requires one native image per release name and no extra layers.
func outWithImages(out inventory, entries []entry, configs map[string]config, names []string) (inventory, error) {
	pending := map[string]bool{}
	for _, name := range names {
		pending[name] = true
	}
	seen := map[string]bool{}
	for _, e := range entries {
		if len(e.RepoTags) != 1 {
			return out, fmt.Errorf("unexpected tags %v", e.RepoTags)
		}
		name := "docker.io/" + e.RepoTags[0]
		c := configs[blobID(e.Config)]
		if !pending[name] || c.Architecture != out.CPU || c.OS != "linux" || len(e.Layers) == 0 || len(c.RootFS.DiffIDs) != len(e.Layers) {
			return out, fmt.Errorf("unexpected image or platform for %s", name)
		}
		delete(pending, name)
		item := image{Name: name, Config: blobID(e.Config), Source: c.Config.Labels["org.opencontainers.image.source"], Revision: c.Config.Labels["org.opencontainers.image.revision"]}
		for i, path := range e.Layers {
			id := blobID(path)
			l, ok := out.Layers[id]
			if !ok || l.DiffID != c.RootFS.DiffIDs[i] {
				return out, fmt.Errorf("layer mismatch in %s at %d", name, i)
			}
			seen[id] = true
			item.Layers = append(item.Layers, id)
		}
		out.Images = append(out.Images, item)
	}
	if len(entries) == 0 || len(pending) != 0 || len(seen) != len(out.Layers) {
		return out, fmt.Errorf("unmatched release names or layers")
	}
	sort.Slice(out.Images, func(i, j int) bool { return out.Images[i].Name < out.Images[j].Name })
	return out, nil
}

// verify checks the complete file before exposing its bytes to the parser.
func verify(f *os.File, expected string) error {
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return err
	}
	if fmt.Sprintf("%x", h.Sum(nil)) != expected {
		return fmt.Errorf("checksum mismatch for %s", f.Name())
	}
	_, err := f.Seek(0, io.SeekStart)
	return err
}

// run verifies the upstream list and archive and streams the report to stdout.
func run(cpu, archive, list string) error {
	if cpu != "amd64" && cpu != "arm64" {
		return fmt.Errorf("unsupported CPU %q", cpu)
	}
	f, err := os.Open(list)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := verify(f, pins["list"]); err != nil {
		return err
	}
	data, err := io.ReadAll(f)
	if err != nil {
		return err
	}
	input, err := os.Open(archive)
	if err != nil {
		return err
	}
	defer input.Close()
	if err := verify(input, pins[cpu]); err != nil {
		return err
	}

	// Keep decompression independent of filenames and wait on all exit paths.
	cmd := exec.Command("zstd", "-dc")
	cmd.Stdin = input
	cmd.Stderr = os.Stderr
	stream, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return err
	}
	out, parseErr := inspect(stream, cpu, strings.Fields(string(data)))
	stream.Close()
	err = cmd.Wait()
	if parseErr != nil {
		return parseErr
	}
	if err != nil {
		return err
	}
	encoder := json.NewEncoder(os.Stdout)
	encoder.SetIndent("", "  ")
	return encoder.Encode(out)
}

// binaryPin identifies the official executable and the compressed tar that
// upstream embeds in it. A different upstream build needs a fresh review.
type binaryPin struct {
	SHA256     string `json:"sha256"`
	Offset     int64  `json:"offset"`
	Size       int64  `json:"size"`
	DataSHA256 string `json:"dataSha256"`
}

// binaryPins record the embedded data named by its hash in the launcher.
var binaryPins = map[string]binaryPin{
	"amd64": {
		SHA256: "d8f79c8c5773ba5ac5709f20e2ad79019f2e61c9674a3a5d60b366f597cb5e97",
		Offset: 5254464, Size: 69532023,
		DataSHA256: "c25b06072e406d3a842c85768e78f5af6e9afb62763041c2e26f8f60668f5152",
	},
	"arm64": {
		SHA256: "089e966dccae8165de3903b19e794b6fa64e5a23a8d9c891d2ad871c7d0daf09",
		Offset: 4716160, Size: 62612393,
		DataSHA256: "5926f333a85d7b5e6a5388332b661c9efd5ead07357a70c5d6dbaf02987d077d",
	},
}

// payload returns a checked section without copying it all into memory.
func (pin binaryPin) payload(input io.ReaderAt) (*io.SectionReader, error) {
	r := io.NewSectionReader(input, pin.Offset, pin.Size)
	hash := sha256.New()
	if _, err := io.CopyN(hash, r, pin.Size); err != nil {
		return nil, err
	}
	if fmt.Sprintf("%x", hash.Sum(nil)) != pin.DataSHA256 {
		return nil, fmt.Errorf("embedded data hash mismatch")
	}
	_, err := r.Seek(0, io.SeekStart)
	return r, err
}

// inspectBinary inventories both the outer launcher and its runtime tools.
// No program from the release is run, even on a matching architecture.
func inspectBinary(cpu, filename string) error {
	pin, ok := binaryPins[cpu]
	if !ok {
		return fmt.Errorf("unsupported CPU %q", cpu)
	}
	f, err := os.Open(filename)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := verify(f, pin.SHA256); err != nil {
		return err
	}
	launcher, err := buildinfo.Read(f)
	if err != nil {
		return err
	}
	data, err := pin.payload(f)
	if err != nil {
		return err
	}

	// Limit the decompressor to the authenticated frame, excluding the rest
	// of the launcher. Reap the subprocess even after a parser error.
	cmd := exec.Command("zstd", "-dc")
	cmd.Stdin = data
	cmd.Stderr = os.Stderr
	stream, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return err
	}
	archive, parseErr := inspectTar(stream, cpu)
	stream.Close()
	err = cmd.Wait()
	if parseErr != nil {
		return parseErr
	}
	if err != nil {
		return err
	}
	report := struct {
		Release  string               `json:"release"`
		CPU      string               `json:"cpu"`
		Pin      binaryPin            `json:"pin"`
		Launcher *buildinfo.BuildInfo `json:"launcher"`
		Archive  layer                `json:"archive"`
	}{release, cpu, pin, launcher, archive}
	encoder := json.NewEncoder(os.Stdout)
	encoder.SetIndent("", "  ")
	return encoder.Encode(report)
}

// main accepts only local release files.
func main() {
	if len(os.Args) != 4 {
		fmt.Fprintln(os.Stderr, "usage: k3s_inventory CPU ARCHIVE IMAGE_LIST | --binary CPU FILE")
		os.Exit(2)
	}
	var err error
	if os.Args[1] == "--binary" {
		err = inspectBinary(os.Args[2], os.Args[3])
	} else {
		err = run(os.Args[1], os.Args[2], os.Args[3])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
