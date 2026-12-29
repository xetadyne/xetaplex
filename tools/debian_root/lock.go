// SPDX-License-Identifier: MIT

package main

import (
	"bytes"
	"cmp"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

// defaultKeyring holds the Debian archive keys from the builder's own
// debian-archive-keyring package. This tool never downloads keys.
const defaultKeyring = "/usr/share/keyrings/debian-archive-keyring.gpg"

// plainPath matches paths that need no quoting in an apt source line.
var plainPath = regexp.MustCompile(`^/[A-Za-z0-9._/+-]+$`)

// snapshotLayout is the time format in snapshot archive addresses.
const snapshotLayout = "20060102T150405Z"

// maxRelease bounds an InRelease file, whose size is not known in advance.
const maxRelease = 8 << 20

// include lists the packages that are installed in addition to the essential
// ones. Their dependencies are added, but not their recommendations.
var include = []string{
	"apt",
	"ca-certificates",
	"curl",
	"dbus",
	"e2fsprogs",
	"iproute2",
	"iputils-ping",
	"jq",
	"kmod",
	"less",
	"libpam-systemd",
	"login",
	"nano",
	"netbase",
	"passwd",
	"procps",
	"systemd-sysv",
	"tzdata",
	"udev",
	"xz-utils",
}

// suite is one signed part of the Debian archive.
type suite struct {
	// archive is the name of the archive in the snapshot service.
	archive string
	// name is the directory below dists and also the signed codename.
	name string
}

// suites lists the release and its two update channels.
var suites = []suite{
	{"debian", "trixie"},
	{"debian", "trixie-updates"},
	{"debian-security", "trixie-security"},
}

// source is a source package. The .dsc file names all its other files.
type source struct {
	Name    string `json:"name"`
	Version string `json:"version"`
	DSC     string `json:"dsc"`
}

// lock fixes every input of a root filesystem for one CPU. It is reviewed and
// committed, and it is the authority for all later steps.
type lock struct {
	Architecture string   `json:"architecture"`
	Snapshot     string   `json:"snapshot"`
	Packages     []binary `json:"packages"`
	Sources      []source `json:"sources"`
	Files        []file   `json:"files"`
}

// snapshotTime parses the time that selects the archive contents.
func snapshotTime(snapshot string) (time.Time, error) {
	t, err := time.Parse(snapshotLayout, snapshot)
	if err != nil || t.Format(snapshotLayout) != snapshot {
		return t, fmt.Errorf("snapshot %q does not have the form YYYYMMDDTHHMMSSZ", snapshot)
	}
	return t, nil
}

// checkTarget validates the two values that a user chooses for a lock.
func checkTarget(arch, snapshot string) error {
	if arch != "amd64" && arch != "arm64" {
		return fmt.Errorf("unsupported CPU %q", arch)
	}
	_, err := snapshotTime(snapshot)
	return err
}

// index returns the locked files by path.
func (l lock) index() map[string]file {
	files := map[string]file{}
	for _, f := range l.Files {
		files[f.Path] = f
	}
	return files
}

// sourceSet returns the locked source versions.
func (l lock) sourceSet() map[sourceID]bool {
	sources := map[sourceID]bool{}
	for _, s := range l.Sources {
		sources[sourceID{s.Name, s.Version}] = true
	}
	return sources
}

// check requires safe paths, and a complete source for every package.
func (l lock) check() error {
	if err := checkTarget(l.Architecture, l.Snapshot); err != nil {
		return err
	}

	// Paths become local file names, so they must stay below their directory.
	files := l.index()
	if len(files) != len(l.Files) {
		return errors.New("lock lists a file twice")
	}
	for _, f := range l.Files {
		archive, _, _ := strings.Cut(f.Path, "/")
		known := archive == "debian" || archive == "debian-security"
		if !fs.ValidPath(f.Path) || !known || f.Size <= 0 || len(f.SHA256) != 2*sha256.Size {
			return fmt.Errorf("invalid lock entry for file %q", f.Path)
		}
	}

	// A package without its source could not be redistributed.
	for _, s := range l.Sources {
		if _, ok := files[s.DSC]; !ok {
			return fmt.Errorf("source %s %s has no locked .dsc file", s.Name, s.Version)
		}
	}
	sources := l.sourceSet()
	for _, b := range l.Packages {
		if !sources[sourceID{b.Source, b.SourceVersion}] {
			return fmt.Errorf("package %s has no locked source %s %s", b.Name, b.Source, b.SourceVersion)
		}
	}
	if len(l.Packages) == 0 {
		return errors.New("lock has no packages")
	}
	return nil
}

// readLock reads and checks a lock and returns its original bytes as well.
func readLock(path string) (lock, []byte, error) {
	var l lock
	data, err := os.ReadFile(path)
	if err != nil {
		return l, nil, err
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&l); err != nil {
		return l, nil, fmt.Errorf("read %s: %w", path, err)
	}
	return l, data, l.check()
}

// writeJSON writes an indented file that is easy to review.
func writeJSON(path string, value any) error {
	data, err := json.MarshalIndent(value, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(data, '\n'), 0o644)
}

// collector joins package and source indexes into a lock.
type collector struct {
	lock lock
	// files removes duplicates, because source versions can share a tarball.
	files map[string]file
	// pending holds the required sources that are not found yet.
	pending map[sourceID]bool
}

// newCollector starts an empty lock.
func newCollector(arch, snapshot string) *collector {
	return &collector{
		lock:    lock{Architecture: arch, Snapshot: snapshot},
		files:   map[string]file{},
		pending: map[sourceID]bool{},
	}
}

// addFile locks a file and rejects a second version of the same path.
func (c *collector) addFile(f file) error {
	if old, ok := c.files[f.Path]; ok && old != f {
		return fmt.Errorf("conflicting index entries for %s", f.Path)
	}
	c.files[f.Path] = f
	return nil
}

// takePackages locks the wanted packages found in one index and notes their
// sources. It removes each package it finds from the wanted paths.
func (c *collector) takePackages(r io.Reader, archive string, wanted map[string]bool) error {
	return stanzas(r, func(fields map[string]string) error {
		name := archive + "/" + fields["Filename"]
		if !wanted[name] {
			return nil
		}
		delete(wanted, name)

		// The index is signed, so its digest identifies the exact package.
		size, err := strconv.ParseInt(fields["Size"], 10, 64)
		if err != nil {
			return fmt.Errorf("invalid size for %s", name)
		}
		if err := c.addFile(file{name, size, fields["SHA256"]}); err != nil {
			return err
		}
		b := parseBinary(fields)
		c.lock.Packages = append(c.lock.Packages, b)

		// Code copied from other sources needs those sources too.
		c.pending[sourceID{b.Source, b.SourceVersion}] = true
		others, err := embeddedSources(fields)
		for _, id := range others {
			c.pending[id] = true
		}
		return err
	})
}

// takeSources locks all files of the pending sources found in one index.
func (c *collector) takeSources(r io.Reader, archive string) error {
	return stanzas(r, func(fields map[string]string) error {
		id := sourceID{fields["Package"], fields["Version"]}
		if !c.pending[id] {
			return nil
		}
		delete(c.pending, id)

		// The entries cover the .dsc file, original source and Debian changes.
		files, err := checksums(fields["Checksums-Sha256"])
		if err != nil {
			return err
		}
		s := source{Name: id.name, Version: id.version}
		for _, f := range files {
			f.Path = path.Join(archive, fields["Directory"], f.Path)
			if strings.HasSuffix(f.Path, ".dsc") {
				s.DSC = f.Path
			}
			if err := c.addFile(f); err != nil {
				return err
			}
		}
		c.lock.Sources = append(c.lock.Sources, s)
		return nil
	})
}

// finish requires every source and returns the lock in a stable order.
func (c *collector) finish() (lock, error) {
	var missing []string
	for id := range c.pending {
		missing = append(missing, id.name+" "+id.version)
	}
	if len(missing) != 0 {
		slices.Sort(missing)
		return lock{}, fmt.Errorf("no source index lists %s", strings.Join(missing, ", "))
	}
	l := c.lock
	for _, f := range c.files {
		l.Files = append(l.Files, f)
	}
	slices.SortFunc(l.Packages, func(a, b binary) int { return cmp.Compare(a.Name, b.Name) })
	slices.SortFunc(l.Sources, func(a, b source) int {
		return cmp.Or(cmp.Compare(a.Name, b.Name), cmp.Compare(a.Version, b.Version))
	})
	slices.SortFunc(l.Files, func(a, b file) int { return cmp.Compare(a.Path, b.Path) })
	return l, l.check()
}

// indexNames returns the package and source index of a suite.
func indexNames(arch string) (packages, sources string) {
	return "main/binary-" + arch + "/Packages.xz", "main/source/Sources.xz"
}

// releaseIndexes finds both indexes in the signed text of a Release file. It
// rejects another suite and a file that had expired at the snapshot time.
func releaseIndexes(release []byte, name, arch, snapshot string) ([]file, error) {
	fields := map[string]string{}
	err := stanzas(bytes.NewReader(release), func(f map[string]string) error {
		fields = f
		return nil
	})
	if err != nil {
		return nil, err
	}
	if fields["Codename"] != name {
		return nil, fmt.Errorf("release file for %s names %q", name, fields["Codename"])
	}

	// The main suite has no expiry. A stale update channel would hide fixes.
	at, err := snapshotTime(snapshot)
	if err != nil {
		return nil, err
	}
	if text := fields["Valid-Until"]; text != "" {
		until, err := time.Parse(time.RFC1123, text)
		if err != nil {
			return nil, err
		}
		if at.After(until) {
			return nil, fmt.Errorf("release file for %s expired on %s", name, text)
		}
	}

	// The release lists many indexes, but only two of them are needed.
	entries, err := checksums(fields["SHA256"])
	if err != nil {
		return nil, err
	}
	packages, sources := indexNames(arch)
	var found []file
	for _, f := range entries {
		if f.Path == packages || f.Path == sources {
			found = append(found, f)
		}
	}
	if len(found) != 2 {
		return nil, fmt.Errorf("release file for %s lacks an index", name)
	}
	return found, nil
}

// takeSuite downloads, authenticates and locks the indexes of one suite.
func (c *collector) takeSuite(client *http.Client, repo, keyring string, s suite) error {
	base := s.archive + "/dists/" + s.name + "/"
	signed, err := download(client, c.lock.Snapshot, repo, file{Path: base + "InRelease", Size: maxRelease})
	if err != nil {
		return err
	}

	// Parse only the text that gpgv confirms as signed. It fails unless the
	// keyring has the key of every signature.
	cmd := command(nil, "gpgv", "--keyring", keyring, "--output", "-", filepath.Join(repo, filepath.FromSlash(signed.Path)))
	cmd.Stdout = nil
	release, err := cmd.Output()
	if err != nil {
		return fmt.Errorf("verify %s with %s: %w", signed.Path, keyring, err)
	}
	indexes, err := releaseIndexes(release, s.name, c.lock.Architecture, c.lock.Snapshot)
	if err != nil {
		return err
	}

	// The signed digests extend the authentication to both indexes.
	for _, f := range indexes {
		f.Path = base + f.Path
		if _, err := download(client, c.lock.Snapshot, repo, f); err != nil {
			return err
		}
		if err := c.addFile(f); err != nil {
			return err
		}
	}
	return c.addFile(signed)
}

// aptPath returns an absolute path that is safe in an apt source line.
func aptPath(name string) (string, error) {
	name, err := filepath.Abs(name)
	if err == nil && !plainPath.MatchString(name) {
		err = fmt.Errorf("path %q may contain only letters, digits and ._/+-", name)
	}
	return name, err
}

// mirrors describes a local repository to apt. The apt program checks the
// original signatures again. Expiry is checked only when a lock is created.
func mirrors(repo, keyring string) []string {
	var lines []string
	for _, s := range suites {
		lines = append(lines, fmt.Sprintf("deb [signed-by=%s check-valid-until=no by-hash=no] copy://%s/%s %s main", keyring, repo, s.archive, s.name))
	}
	return lines
}

// parseURIs reads the output of apt-get --print-uris and returns the paths of
// the selected packages relative to the repository.
func parseURIs(output, repo string) ([]string, error) {
	var paths []string
	for line := range strings.Lines(output) {
		quoted, ok := strings.CutPrefix(line, "'")
		if !ok {
			continue
		}
		address, _, _ := strings.Cut(quoted, "'")
		name, err := url.PathUnescape(strings.TrimPrefix(address, "copy:"))
		if err != nil {
			return nil, err
		}

		// The number of slashes after the scheme depends on the apt version.
		name, ok = strings.CutPrefix("/"+strings.TrimLeft(name, "/"), repo+"/")
		if !ok {
			return nil, fmt.Errorf("apt selected %s outside the repository", address)
		}
		paths = append(paths, name)
	}
	if len(paths) == 0 {
		return nil, errors.New("apt selected no packages")
	}
	return paths, nil
}

// resolve lets apt choose the packages for an empty system. It uses private
// state, so the packages and settings of the builder have no influence.
func resolve(work, repo, keyring, arch string) ([]string, error) {
	dir := filepath.Join(work, "apt")
	for _, name := range []string{
		"etc/apt/apt.conf.d",
		"etc/apt/preferences.d",
		"etc/apt/sources.list.d",
		"var/cache/apt/archives/partial",
		"var/lib/apt/lists/partial",
	} {
		if err := os.MkdirAll(filepath.Join(dir, name), 0o755); err != nil {
			return nil, err
		}
	}
	config := filepath.Join(dir, "apt.conf")
	status := filepath.Join(dir, "status")
	settings := []string{
		fmt.Sprintf("Dir %q;", dir),
		fmt.Sprintf("Dir::State::status %q;", status),
		fmt.Sprintf("APT::Architecture %q;", arch),
		fmt.Sprintf("APT::Architectures %q;", arch),
		`APT::Install-Recommends "false";`,
		`APT::Sandbox::User "root";`,
		`APT::Update::Error-Mode "any";`,
		`Acquire::Languages "none";`,
	}
	// The empty dpkg database must be zero bytes. A single newline denotes
	// a malformed package stanza to apt.
	if err := os.WriteFile(status, nil, 0o644); err != nil {
		return nil, err
	}
	for name, lines := range map[string][]string{
		config: settings,
		filepath.Join(dir, "etc/apt/sources.list"): mirrors(repo, keyring),
	} {
		if err := os.WriteFile(name, []byte(strings.Join(lines, "\n")+"\n"), 0o644); err != nil {
			return nil, err
		}
	}

	// Select the essential packages with the same rule as mmdebstrap.
	env := []string{"APT_CONFIG=" + config}
	if err := command(env, "apt-get", "update").Run(); err != nil {
		return nil, fmt.Errorf("read package indexes: %w", err)
	}
	args := append([]string{"-qq", "-y", "--print-uris", "install", "?essential"}, include...)
	cmd := command(env, "apt-get", args...)
	cmd.Stdout = nil
	output, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("select packages: %w", err)
	}
	return parseURIs(string(output), repo)
}

// readXZ streams an authenticated index through the xz program.
func readXZ(path string, visit func(io.Reader) error) error {
	cmd := command(nil, "xz", "-dc", path)
	cmd.Stdout = nil
	stream, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return err
	}

	// Closing the pipe stops xz if the index is rejected early.
	visitErr := visit(stream)
	stream.Close()
	err = cmd.Wait()
	if visitErr != nil {
		return visitErr
	}
	return err
}

// createLock selects packages from the archive as it was at a point in time.
// It downloads only signed indexes. Packages and sources are fetched later.
func createLock(client *http.Client, arch, snapshot, keyring string) (lock, error) {
	if err := checkTarget(arch, snapshot); err != nil {
		return lock{}, err
	}
	keyring, err := aptPath(keyring)
	if err != nil {
		return lock{}, err
	}
	if at, _ := snapshotTime(snapshot); at.After(time.Now()) {
		return lock{}, errors.New("snapshot time is in the future")
	}
	work, err := os.MkdirTemp("", "debian_root-")
	if err != nil {
		return lock{}, err
	}
	defer os.RemoveAll(work)

	// Authenticate all indexes before apt or this tool interprets them.
	repo := filepath.Join(work, "repo")
	c := newCollector(arch, snapshot)
	for _, s := range suites {
		if err := c.takeSuite(client, repo, keyring, s); err != nil {
			return lock{}, err
		}
	}
	paths, err := resolve(work, repo, keyring, arch)
	if err != nil {
		return lock{}, err
	}
	wanted := map[string]bool{}
	for _, name := range paths {
		wanted[name] = true
	}

	// Find all packages first, because a source can be in another suite.
	packages, sources := indexNames(arch)
	for _, s := range suites {
		index := filepath.Join(repo, s.archive, "dists", s.name, packages)
		err := readXZ(index, func(r io.Reader) error { return c.takePackages(r, s.archive, wanted) })
		if err != nil {
			return lock{}, fmt.Errorf("read %s: %w", index, err)
		}
	}
	for name := range wanted {
		return lock{}, fmt.Errorf("no package index lists %s", name)
	}
	for _, s := range suites {
		index := filepath.Join(repo, s.archive, "dists", s.name, sources)
		err := readXZ(index, func(r io.Reader) error { return c.takeSources(r, s.archive) })
		if err != nil {
			return lock{}, fmt.Errorf("read %s: %w", index, err)
		}
	}
	return c.finish()
}
