// SPDX-License-Identifier: MIT

package main

import (
	"bufio"
	"fmt"
	"io"
	"strconv"
	"strings"
)

// maxLine bounds one line of a Debian index. The longest real lines list the
// binaries of a large source package.
const maxLine = 16 << 20

// binary identifies an installed package and the exact source it came from.
type binary struct {
	Name          string `json:"name"`
	Version       string `json:"version"`
	Architecture  string `json:"architecture"`
	Source        string `json:"source"`
	SourceVersion string `json:"sourceVersion"`
}

// sourceID identifies one version of a source package.
type sourceID struct{ name, version string }

// stanzas calls visit for each block of fields in a Debian control file. A
// field that spans lines keeps its newlines. Lines without a field name, such
// as those that frame a signature, are ignored.
func stanzas(r io.Reader, visit func(map[string]string) error) error {
	fields, last := map[string]string{}, ""
	flush := func() error {
		if len(fields) == 0 {
			return nil
		}
		err := visit(fields)
		fields, last = map[string]string{}, ""
		return err
	}

	// An empty line ends a stanza and leading space continues a field.
	scanner := bufio.NewScanner(r)
	scanner.Buffer(nil, maxLine)
	for scanner.Scan() {
		line := scanner.Text()
		if line == "" {
			if err := flush(); err != nil {
				return err
			}
			continue
		}
		if line[0] == ' ' || line[0] == '\t' {
			if last != "" {
				fields[last] += "\n" + line
			}
			continue
		}
		key, value, ok := strings.Cut(line, ":")
		if !ok {
			last = ""
			continue
		}
		fields[key], last = strings.TrimSpace(value), key
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	return flush()
}

// checksums parses a list of digests, sizes and names. Release files, source
// indexes and .dsc files share this format.
func checksums(text string) ([]file, error) {
	var files []file
	for line := range strings.Lines(text) {
		parts := strings.Fields(line)
		if len(parts) == 0 {
			continue
		}
		if len(parts) != 3 {
			return nil, fmt.Errorf("invalid checksum line %q", line)
		}
		size, err := strconv.ParseInt(parts[1], 10, 64)
		if err != nil {
			return nil, fmt.Errorf("invalid checksum line %q", line)
		}
		files = append(files, file{parts[2], size, parts[0]})
	}
	return files, nil
}

// parseBinary reads a stanza of a package index or of the dpkg status file.
// The source is named only if its name or version differs from the package,
// as in "Source: bash (5.2.37-2)" for a rebuilt binary.
func parseBinary(fields map[string]string) binary {
	b := binary{
		Name:          fields["Package"],
		Version:       fields["Version"],
		Architecture:  fields["Architecture"],
		Source:        fields["Source"],
		SourceVersion: fields["Version"],
	}
	if b.Source == "" {
		b.Source = b.Name
	}
	if name, version, ok := strings.Cut(b.Source, " ("); ok {
		b.Source, b.SourceVersion = name, strings.TrimSuffix(version, ")")
	}
	return b
}

// embeddedSources lists other sources whose code is part of a binary package,
// as in "Built-Using: glibc (= 2.41-12), gcc-14 (= 14.2.0-19)". Packages with
// statically linked libraries, such as Rust programs, have a second field.
func embeddedSources(fields map[string]string) ([]sourceID, error) {
	var sources []sourceID
	for _, field := range []string{"Built-Using", "Static-Built-Using"} {
		for item := range strings.SplitSeq(fields[field], ",") {
			item = strings.TrimSpace(item)
			if item == "" {
				continue
			}
			name, version, ok := strings.Cut(item, " (= ")
			if !ok {
				return nil, fmt.Errorf("invalid %s entry %q", field, item)
			}
			sources = append(sources, sourceID{name, strings.TrimSuffix(version, ")")})
		}
	}
	return sources, nil
}

// checkInstalled requires a dpkg status file to list exactly the locked
// packages, each fully installed and built only from locked sources.
func checkInstalled(status io.Reader, l lock) error {
	pending := map[binary]bool{}
	for _, b := range l.Packages {
		pending[b] = true
	}
	sources := l.sourceSet()

	// Report every difference at once, because they usually share a cause.
	var problems []string
	err := stanzas(status, func(fields map[string]string) error {
		b := parseBinary(fields)
		if !pending[b] || fields["Status"] != "install ok installed" {
			problems = append(problems, fmt.Sprintf("unexpected %s %s (%s)", b.Name, b.Version, fields["Status"]))
		}
		delete(pending, b)

		// The locked package list does not name embedded sources.
		embedded, err := embeddedSources(fields)
		for _, id := range embedded {
			if !sources[id] {
				problems = append(problems, fmt.Sprintf("%s contains unlocked source %s %s", b.Name, id.name, id.version))
			}
		}
		return err
	})
	if err != nil {
		return err
	}
	for b := range pending {
		problems = append(problems, fmt.Sprintf("missing %s %s", b.Name, b.Version))
	}
	if len(problems) != 0 {
		return fmt.Errorf("installed packages differ from the lock: %s", strings.Join(problems, ", "))
	}
	return nil
}
