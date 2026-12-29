// SPDX-License-Identifier: MIT

package main

import (
	"crypto/md5"
	"crypto/sha256"
	"embed"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"unicode/utf8"
)

// tool holds the source and instructions of this program. Each source set
// includes them, because they control how the root filesystem is built.
//
//go:embed *.go README.md
var tool embed.FS

// builderPackages lists the builder packages that affect the output.
var builderPackages = []string{"apt", "dpkg", "e2fsprogs", "mmdebstrap", "tar"}

// machineFiles lists builder settings and machine identities that must not
// reach the image. Files that writeSettings creates are replaced there.
var machineFiles = []string{
	"etc/apt/apt.conf.d/99mmdebstrap",
	"etc/apt/sources.list",
	"etc/apt/sources.list.d",
	"etc/dpkg/dpkg.cfg.d/99mmdebstrap",
	"etc/resolv.conf",
	"var/lib/dbus/machine-id",
	"var/lib/systemd/credential.secret",
	"var/lib/systemd/random-seed",
}

// maskedUnits lists the timers that would update packages automatically.
var maskedUnits = []string{"apt-daily.timer", "apt-daily-upgrade.timer"}

// aptSources points apt in the guest at the regular Debian mirrors.
const aptSources = `Types: deb deb-src
URIs: https://deb.debian.org/debian
Suites: trixie trixie-updates
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg

Types: deb deb-src
URIs: https://security.debian.org/debian-security
Suites: trixie-security
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
`

// hosts resolves the local names without a DNS server.
const hosts = `127.0.0.1 localhost
127.0.1.1 debian
::1 localhost ip6-localhost ip6-loopback
`

// record describes a finished root filesystem.
type record struct {
	Architecture  string            `json:"architecture"`
	DebianVersion string            `json:"debianVersion"`
	Snapshot      string            `json:"snapshot"`
	LockSHA256    string            `json:"lockSha256"`
	Size          int64             `json:"size"`
	SHA256        string            `json:"sha256"`
	Builder       map[string]string `json:"builder"`
}

// rootUUID derives a filesystem UUID (version 8) from the digest of the lock.
func rootUUID(lockSum [sha256.Size]byte) string {
	id := lockSum[:16]
	id[6] = id[6]&0x0f | 0x80
	id[8] = id[8]&0x3f | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", id[:4], id[4:6], id[6:8], id[8:10], id[10:])
}

// builderVersions reads the installed versions of the builder packages. It
// fails if one is missing, before any long step starts.
func builderVersions() (map[string]string, error) {
	args := append([]string{"--show", "--showformat", "${Package} ${Version}\n"}, builderPackages...)
	cmd := command(nil, "dpkg-query", args...)
	cmd.Stdout = nil
	output, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("find builder packages: %w", err)
	}
	versions := map[string]string{}
	for line := range strings.Lines(string(output)) {
		name, version, _ := strings.Cut(strings.TrimSpace(line), " ")
		versions[name] = version
	}
	return versions, nil
}

// copyInput copies a retained file and checks the bytes that it writes.
func copyInput(inputs, dir string, want file) error {
	f, err := os.Open(filepath.Join(inputs, filepath.FromSlash(want.Path)))
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = store(f, dir, want)
	return err
}

// checkSource requires a .dsc file to describe the locked source version and
// to name only locked files with the same sizes and digests.
func checkSource(dir string, s source, files map[string]file) error {
	f, err := os.Open(filepath.Join(dir, filepath.FromSlash(s.DSC)))
	if err != nil {
		return err
	}
	defer f.Close()

	// The signature around the text forms separate stanzas without a source.
	found := false
	err = stanzas(f, func(fields map[string]string) error {
		if fields["Source"] == "" {
			return nil
		}
		if fields["Source"] != s.Name || fields["Version"] != s.Version {
			return fmt.Errorf("%s describes another source", s.DSC)
		}
		entries, err := checksums(fields["Checksums-Sha256"])
		if err != nil {
			return err
		}
		for _, entry := range entries {
			entry.Path = path.Join(path.Dir(s.DSC), entry.Path)
			if files[entry.Path] != entry {
				return fmt.Errorf("%s disagrees with the lock about %s", s.DSC, entry.Path)
			}
		}
		found = len(entries) != 0
		return nil
	})
	if err == nil && !found {
		err = fmt.Errorf("%s lists no source files", s.DSC)
	}
	return err
}

// prepareInputs copies verified inputs into a private package repository and
// into the source set. Later steps never read the input directory.
func prepareInputs(l lock, lockData []byte, inputs, repo, sources string) error {
	for _, f := range l.Files {
		isPackage := strings.HasSuffix(f.Path, ".deb")
		if isPackage || strings.Contains(f.Path, "/dists/") {
			if err := copyInput(inputs, repo, f); err != nil {
				return err
			}
		}
		if !isPackage {
			if err := copyInput(inputs, sources, f); err != nil {
				return err
			}
		}
	}
	files := l.index()
	for _, s := range l.Sources {
		if err := checkSource(sources, s, files); err != nil {
			return err
		}
	}

	// Add the lock and this tool, so the set explains how it was used.
	if err := os.WriteFile(filepath.Join(sources, "lock.json"), lockData, 0o644); err != nil {
		return err
	}
	return os.CopyFS(filepath.Join(sources, "tool"), tool)
}

// bootstrap installs the packages into a new directory. It runs without any
// network device. The repository holds no unlocked package, so a different
// selection by apt fails instead of changing the image.
func bootstrap(epoch int64, arch, repo, keyring, dir string) error {
	args := []string{
		"--mount", "--net", "--",
		"mmdebstrap",
		"--mode=root",
		"--format=directory",
		"--variant=apt",
		"--architectures=" + arch,
		"--include=" + strings.Join(include, ","),
		`--aptopt=APT::Sandbox::User "root"`,
		suites[0].name,
		dir,
	}
	args = append(args, mirrors(repo, keyring)...)
	if err := command(fixedTime(epoch), "unshare", args...).Run(); err != nil {
		return fmt.Errorf("install packages: %w", err)
	}
	return nil
}

// copyLicenses saves the notices of all installed packages and the license
// texts they refer to.
func copyLicenses(root *os.Root, packages []binary, dir string) error {
	const common = "usr/share/common-licenses"
	notices := map[string]string{}
	for _, b := range packages {
		notices[b.Name+"/copyright"] = "usr/share/doc/" + b.Name + "/copyright"
	}
	entries, err := fs.ReadDir(root.FS(), common)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		notices["common-licenses/"+entry.Name()] = common + "/" + entry.Name()
	}

	// Reading through links stores a full text for every name.
	for name, from := range notices {
		data, err := root.ReadFile(from)
		if err != nil {
			return fmt.Errorf("copy license: %w", err)
		}
		to := filepath.Join(dir, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(to), 0o755); err != nil {
			return err
		}
		if err := os.WriteFile(to, data, 0o644); err != nil {
			return err
		}
	}
	return nil
}

// writeSettings removes builder state and writes the initial configuration.
// Every path is resolved inside the root, so its links cannot reach out.
func writeSettings(root *os.Root, uuid string) error {
	for _, name := range machineFiles {
		if err := root.RemoveAll(name); err != nil {
			return err
		}
	}

	// systemd creates an ID at boot if the machine-id file is empty. Without
	// the file, it would also ask first-boot questions on the console.
	files := map[string]string{
		"etc/apt/sources.list.d/debian.sources": aptSources,
		"etc/fstab":                             "UUID=" + uuid + " / ext4 defaults 0 1\n",
		"etc/hostname":                          "debian\n",
		"etc/hosts":                             hosts,
		"etc/machine-id":                        "",
	}
	for name, content := range files {
		if err := root.RemoveAll(name); err != nil {
			return err
		}
		if err := root.MkdirAll(path.Dir(name), 0o755); err != nil {
			return err
		}
		if err := root.WriteFile(name, []byte(content), 0o644); err != nil {
			return err
		}
	}

	// Updates remain a decision of the user.
	for _, unit := range maskedUnits {
		name := "etc/systemd/system/" + unit
		if err := root.RemoveAll(name); err != nil {
			return err
		}
		if err := root.Symlink("/dev/null", name); err != nil {
			return err
		}
	}
	return nil
}

// completeRoot checks the installed packages, saves their licenses and writes
// the initial configuration. It returns the Debian version.
func completeRoot(l lock, dir, licenses, uuid string) (string, error) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return "", err
	}
	defer root.Close()
	status, err := root.Open("var/lib/dpkg/status")
	if err != nil {
		return "", err
	}
	defer status.Close()
	if err := checkInstalled(status, l); err != nil {
		return "", err
	}
	if err := copyLicenses(root, l.Packages, licenses); err != nil {
		return "", err
	}
	version, err := root.ReadFile("etc/debian_version")
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(version)), writeSettings(root, uuid)
}

// dpkgInfo holds the file lists, checksums and scripts of installed packages.
const dpkgInfo = "var/lib/dpkg/info"

// sharedLibrary matches libraries, which are code even without an execute bit.
var sharedLibrary = regexp.MustCompile(`\.so(\.[0-9]+)*$`)

// generatedFiles names the writer of files that are created during the build.
// The first match counts. A pattern with a final slash covers a directory.
// Only the name is known, so code at these paths still needs a review.
var generatedFiles = []struct{ pattern, writer string }{
	{"dev/", "mmdebstrap"},
	{"etc/.pwd.lock", "passwd"},
	{"etc/alternatives/", "update-alternatives"},
	{"etc/apt/sources.list.d/debian.sources", "debian_root"},
	{"etc/ca-certificates.conf", "ca-certificates"},
	{"etc/fstab", "debian_root"},
	{"etc/group*", "package scripts"},
	{"etc/gshadow*", "package scripts"},
	{"etc/hostname", "debian_root"},
	{"etc/hosts", "debian_root"},
	{"etc/ld.so.cache", "ldconfig"},
	{"etc/localtime", "tzdata"},
	{"etc/machine-id", "debian_root"},
	{"etc/pam.d/common-*", "pam-auth-update"},
	{"etc/passwd*", "package scripts"},
	{"etc/shadow*", "package scripts"},
	{"etc/shells", "update-shells"},
	{"etc/ssl/certs/", "update-ca-certificates"},
	{"etc/subgid*", "package scripts"},
	{"etc/subuid*", "package scripts"},
	{"etc/systemd/system/apt-daily.timer", "debian_root"},
	{"etc/systemd/system/apt-daily-upgrade.timer", "debian_root"},
	{"etc/systemd/system/", "deb-systemd-helper"},
	{"etc/systemd/user/", "deb-systemd-helper"},
	{"etc/timezone", "tzdata"},
	{"usr/lib/udev/hwdb.bin", "systemd-hwdb"},
	{"var/cache/apt/", "apt"},
	{"var/cache/debconf/", "debconf"},
	{"var/cache/ldconfig/", "ldconfig"},
	{"var/lib/apt/", "apt"},
	{"var/lib/dpkg/", "dpkg"},
	{"var/lib/pam/", "pam-auth-update"},
	{"var/lib/shells.state", "update-shells"},
	{"var/lib/systemd/catalog/database", "journalctl"},
	{"var/lib/systemd/deb-systemd-helper-enabled/", "deb-systemd-helper"},
	{"var/lib/systemd/deb-systemd-user-helper-enabled/", "deb-systemd-helper"},
	{"var/log/", "package installation"},
}

// rootEntry describes one path in the root that is not a directory.
type rootEntry struct {
	Path string `json:"path"`
	// Type is file, link or special, such as a device node.
	Type string `json:"type"`
	Mode string `json:"mode"`
	// Size and the next two fields are set only for regular files.
	Size   *int64 `json:"size,omitempty"`
	SHA256 string `json:"sha256,omitempty"`
	ELF    bool   `json:"elf,omitempty"`
	// Target is the unresolved text of a link.
	Target string `json:"target,omitempty"`
	// Origin is package, changed, control, generated or unknown.
	Origin  string `json:"origin"`
	Package string `json:"package,omitempty"`
	// Writer names the program that created a generated file.
	Writer string `json:"writer,omitempty"`
}

// rootInventory lists the files of a finished root. Review holds the paths of
// all code that no package record accounts for.
type rootInventory struct {
	Schema       int         `json:"schema"`
	Root         string      `json:"root"`
	Architecture string      `json:"architecture"`
	LockSHA256   string      `json:"lockSha256"`
	Packages     []binary    `json:"packages"`
	Review       []string    `json:"review"`
	Files        []rootEntry `json:"files"`
}

// owners maps each path to the packages that list it and to the MD5 digest
// that each of them records. The digest is empty for links.
type owners map[string]map[string]string

// add records an owner and keeps a digest that is already known.
func (o owners) add(name, pkg, sum string) {
	if o[name] == nil {
		o[name] = map[string]string{}
	}
	if sum != "" || o[name][pkg] == "" {
		o[name][pkg] = sum
	}
}

// infoName splits the name of a dpkg info file, such as libc6:amd64.list,
// into the package and the suffix.
func infoName(name string) (pkg, kind string) {
	kind = path.Ext(name)
	pkg, _, _ = strings.Cut(strings.TrimSuffix(name, kind), ":")
	return pkg, kind
}

// mergedPaths returns a function that maps a path from a package to its place
// in a root where links such as /bin lead into /usr.
func mergedPaths(root *os.Root) func(string) string {
	links := map[string]string{}
	for _, top := range []string{"bin", "lib", "lib64", "sbin"} {
		if target, err := root.Readlink(top); err == nil {
			links[top] = strings.Trim(target, "/")
		}
	}
	return func(name string) string {
		name = path.Clean(strings.TrimPrefix(name, "/"))
		top, rest, nested := strings.Cut(name, "/")
		if target := links[top]; nested && target != "" {
			return target + "/" + rest
		}
		return name
	}
}

// readOwners reads the file lists and digests that dpkg keeps.
func readOwners(root *os.Root) (owners, error) {
	o, place := owners{}, mergedPaths(root)
	infos, err := fs.ReadDir(root.FS(), dpkgInfo)
	if err != nil {
		return nil, err
	}
	for _, info := range infos {
		pkg, kind := infoName(info.Name())
		if kind != ".list" && kind != ".md5sums" {
			continue
		}
		data, err := root.ReadFile(dpkgInfo + "/" + info.Name())
		if err != nil {
			return nil, err
		}
		for line := range strings.Lines(string(data)) {
			sum, name := "", strings.TrimSuffix(line, "\n")
			if kind == ".md5sums" {
				sum, name, _ = strings.Cut(name, "  ")
			}
			o.add(place(name), pkg, sum)
		}
	}

	// The digests of configuration files are only in the status file.
	status, err := root.Open("var/lib/dpkg/status")
	if err != nil {
		return nil, err
	}
	defer status.Close()
	return o, stanzas(status, func(fields map[string]string) error {
		for line := range strings.Lines(fields["Conffiles"]) {
			if parts := strings.Fields(line); len(parts) >= 2 {
				o.add(place(parts[0]), fields["Package"], parts[1])
			}
		}
		return nil
	})
}

// unixMode formats permissions with the set-ID and sticky bits.
func unixMode(mode fs.FileMode) string {
	bits := uint32(mode.Perm())
	for i, special := range []fs.FileMode{fs.ModeSticky, fs.ModeSetgid, fs.ModeSetuid} {
		if mode&special != 0 {
			bits |= 0o1000 << i
		}
	}
	return fmt.Sprintf("%04o", bits)
}

// describeEntry measures one path without following a link. It also returns the
// MD5 digest of a regular file, for comparison with the package record.
func describeEntry(root *os.Root, name string) (rootEntry, string, error) {
	info, err := root.Lstat(name)
	if err != nil {
		return rootEntry{}, "", err
	}
	e := rootEntry{Path: name, Type: "special", Mode: unixMode(info.Mode())}
	if info.Mode()&fs.ModeSymlink != 0 {
		e.Type = "link"
		e.Target, err = root.Readlink(name)
		return e, "", err
	}
	if !info.Mode().IsRegular() {
		return e, "", nil
	}

	// Stream the content, but keep the first bytes to recognize ELF files.
	f, err := root.Open(name)
	if err != nil {
		return e, "", err
	}
	defer f.Close()
	var head [4]byte
	n, err := io.ReadFull(f, head[:])
	if err != nil && err != io.EOF && err != io.ErrUnexpectedEOF {
		return e, "", err
	}
	sum, packaged := sha256.New(), md5.New()
	both := io.MultiWriter(sum, packaged)
	both.Write(head[:n])
	rest, err := io.Copy(both, f)
	if err != nil {
		return e, "", err
	}
	size := int64(n) + rest
	e.Type, e.Size, e.SHA256 = "file", &size, fmt.Sprintf("%x", sum.Sum(nil))
	e.ELF = string(head[:]) == "\x7fELF"
	return e, fmt.Sprintf("%x", packaged.Sum(nil)), nil
}

// trace sets the origin of an entry. A file without any record stays unknown.
func trace(e *rootEntry, sum string, o owners, installed map[string]bool) {
	// Two packages list the same path if one diverts the other's file. The
	// digest then shows which file is there. Links have no digest to compare.
	for _, pkg := range slices.Sorted(maps.Keys(o[e.Path])) {
		if o[e.Path][pkg] == sum {
			e.Origin, e.Package = "package", pkg
			return
		}
		e.Origin, e.Package = "changed", pkg
	}
	if e.Package != "" {
		return
	}

	// dpkg stores package scripts without listing them or their digests.
	if dir, name := path.Split(e.Path); dir == dpkgInfo+"/" {
		if pkg, kind := infoName(name); kind != "" && installed[pkg] {
			e.Origin, e.Package = "control", pkg
			return
		}
	}
	if strings.HasPrefix(e.Target, "/etc/alternatives/") {
		e.Origin, e.Writer = "generated", "update-alternatives"
		return
	}
	for _, known := range generatedFiles {
		matched, _ := path.Match(known.pattern, e.Path)
		if matched || strings.HasSuffix(known.pattern, "/") && strings.HasPrefix(e.Path, known.pattern) {
			e.Origin, e.Writer = "generated", known.writer
			return
		}
	}
	e.Origin = "unknown"
}

// needsReview reports code that no package record accounts for. Scripts that
// dpkg stored are part of their package, but a compiled program would not be.
func needsReview(e rootEntry) bool {
	if e.Type != "file" || e.Origin == "package" {
		return false
	}
	executable := strings.ContainsAny(e.Mode[1:], "1357")
	return e.ELF || e.Origin != "control" && (executable || sharedLibrary.MatchString(e.Path))
}

// takeInventory lists every path except directories. The caller must have
// compared the installed packages with the lock.
func takeInventory(l lock, lockSum [sha256.Size]byte, dir string) (rootInventory, error) {
	list := rootInventory{
		Schema:       1,
		Root:         "debian",
		Architecture: l.Architecture,
		LockSHA256:   fmt.Sprintf("%x", lockSum),
		Packages:     l.Packages,
		Review:       []string{},
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return list, err
	}
	defer root.Close()
	o, err := readOwners(root)
	if err != nil {
		return list, err
	}
	installed := map[string]bool{}
	for _, b := range l.Packages {
		installed[b.Name] = true
	}

	// The walk has a fixed order and does not follow links.
	err = fs.WalkDir(root.FS(), ".", func(name string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		e, sum, err := describeEntry(root, name)
		if err != nil {
			return err
		}
		if !utf8.ValidString(e.Path) || !utf8.ValidString(e.Target) {
			return errors.New("a file name is not valid UTF-8")
		}
		trace(&e, sum, o, installed)
		list.Files = append(list.Files, e)
		if needsReview(e) {
			list.Review = append(list.Review, e.Path)
		}
		return nil
	})
	return list, err
}

// withoutPath keeps names from the root filesystem out of build logs.
func withoutPath(err error) error {
	var pathError *fs.PathError
	if errors.As(err, &pathError) {
		return pathError.Err
	}
	return err
}

// build creates a root filesystem and its source set from retained inputs.
// The record is written last, so its presence marks a complete build.
func build(lockPath, inputs, out, keyring string, size int64) error {
	l, lockData, err := readLock(lockPath)
	if err != nil {
		return err
	}
	if runtime.GOOS != "linux" || runtime.GOARCH != l.Architecture || os.Geteuid() != 0 {
		return fmt.Errorf("build needs root on a Linux builder with an %s CPU", l.Architecture)
	}
	out, err = aptPath(out)
	if err != nil {
		return err
	}
	keyring, err = aptPath(keyring)
	if err != nil {
		return err
	}
	builder, err := builderVersions()
	if err != nil {
		return err
	}
	at, err := snapshotTime(l.Snapshot)
	if err != nil {
		return err
	}

	// Refuse an existing directory, so old and new files never mix.
	if err := os.Mkdir(out, 0o755); err != nil {
		return err
	}
	work, sources := filepath.Join(out, "work"), filepath.Join(out, "sources")
	repo, dir := filepath.Join(work, "repo"), filepath.Join(work, "root")
	if err := prepareInputs(l, lockData, inputs, repo, sources); err != nil {
		return err
	}

	// Derive the time and UUID from the lock to make builds repeatable.
	lockSum := sha256.Sum256(lockData)
	uuid := rootUUID(lockSum)
	epoch := at.Unix()
	if err := bootstrap(epoch, l.Architecture, repo, keyring, dir); err != nil {
		return err
	}
	version, err := completeRoot(l, dir, filepath.Join(sources, "licenses"), uuid)
	if err != nil {
		return err
	}

	// List the final files while the directory still exists.
	list, err := takeInventory(l, lockSum, dir)
	if err != nil {
		return fmt.Errorf("list root files: %w", withoutPath(err))
	}
	if err := writeJSON(filepath.Join(out, "inventory.json"), list); err != nil {
		return err
	}
	fmt.Fprintf(os.Stderr, "debian: %d files, %d to review\n", len(list.Files), len(list.Review))
	image := filepath.Join(out, "root.ext4")
	if err := writeFilesystem(epoch, dir, filepath.Join(work, "times"), image, uuid, size); err != nil {
		return err
	}

	// Measure the finished image and remove the intermediate files.
	f, err := os.Open(image)
	if err != nil {
		return err
	}
	defer f.Close()
	sum := sha256.New()
	written, err := io.Copy(sum, f)
	if err != nil {
		return err
	}
	if err := os.RemoveAll(work); err != nil {
		return err
	}
	return writeJSON(filepath.Join(out, "root.json"), record{
		Architecture:  l.Architecture,
		DebianVersion: version,
		Snapshot:      l.Snapshot,
		LockSHA256:    fmt.Sprintf("%x", lockSum),
		Size:          written,
		SHA256:        fmt.Sprintf("%x", sum.Sum(nil)),
		Builder:       builder,
	})
}
