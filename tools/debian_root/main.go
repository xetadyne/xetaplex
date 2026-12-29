// SPDX-License-Identifier: MIT

// Command debian_root builds a Debian 13 root filesystem from locked archive
// files. It creates the lock and fetches the files online. The build itself
// runs offline on a disposable Linux machine and also collects the sources.
package main

import (
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
)

// usage names the commands. Each command prints its own flags with -h.
const usage = "usage: debian_root lock|fetch|build [flags]"

// command prepares a program with a fixed environment, so settings of the
// caller cannot change the result. Its messages go to stderr.
func command(env []string, name string, args ...string) *exec.Cmd {
	cmd := exec.Command(name, args...)
	cmd.Env = append([]string{
		"PATH=/usr/sbin:/usr/bin:/sbin:/bin",
		"HOME=/nonexistent",
		"LC_ALL=C.UTF-8",
	}, env...)
	cmd.Stdout = os.Stderr
	cmd.Stderr = os.Stderr
	return cmd
}

// parseFlags parses command flags. All of them need a value and positional
// arguments are rejected.
func parseFlags(flags *flag.FlagSet, args []string) error {
	if err := flags.Parse(args); err != nil {
		return err
	}
	if flags.NArg() != 0 {
		return fmt.Errorf("unexpected argument %q", flags.Arg(0))
	}
	var err error
	flags.VisitAll(func(f *flag.Flag) {
		if f.Value.String() == "" {
			err = errors.Join(err, fmt.Errorf("-%s is required", f.Name))
		}
	})
	return err
}

// run selects a command and parses its flags.
func run(args []string) error {
	if len(args) == 0 {
		return errors.New(usage)
	}
	flags := flag.NewFlagSet(args[0], flag.ExitOnError)
	switch args[0] {
	case "lock":
		arch := flags.String("cpu", "", "amd64 or arm64")
		snapshot := flags.String("snapshot", "", "UTC time of the archive contents, such as 20261220T000000Z")
		out := flags.String("out", "", "lock file to create or replace")
		keyring := flags.String("keyring", defaultKeyring, "trusted Debian archive keys")
		if err := parseFlags(flags, args[1:]); err != nil {
			return err
		}
		l, err := createLock(newClient(), *arch, *snapshot, *keyring)
		if err != nil {
			return err
		}
		return writeJSON(*out, l)
	case "fetch":
		lockPath := flags.String("lock", "", "lock file")
		inputs := flags.String("inputs", "", "directory for the locked files")
		if err := parseFlags(flags, args[1:]); err != nil {
			return err
		}
		l, _, err := readLock(*lockPath)
		if err != nil {
			return err
		}
		return fetch(newClient(), l, *inputs)
	case "build":
		lockPath := flags.String("lock", "", "lock file")
		inputs := flags.String("inputs", "", "directory with the fetched files")
		out := flags.String("out", "", "output directory, which must not exist")
		keyring := flags.String("keyring", defaultKeyring, "trusted Debian archive keys")
		size := flags.Int64("size", 4096, "filesystem size in MiB")
		if err := parseFlags(flags, args[1:]); err != nil {
			return err
		}
		return build(*lockPath, *inputs, *out, *keyring, *size<<20)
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
