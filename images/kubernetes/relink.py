#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Relink the K3s programs that use cgo offline, from the collected sources."""

import argparse
import hashlib
import json
import mmap
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rebuild_go  # noqa: E402


# The names that readelf gives to each native machine and kind of program.
MACHINES = {"amd64": "Advanced Micro Devices X86-64", "arm64": "AArch64"}
KINDS = {"exe": "EXEC (Executable file)",
         "pie": "DYN (Position-Independent Executable file)"}

# The native builder compiles these from the two reviewed distfiles.
# Keep those records separate from packages installed by apk.
LOCAL = {
    Path("/output/local/lib/libseccomp.a"): "libseccomp-2.6.1.tar.gz",
    Path("/output/local/lib/libsqlite3.a"): "sqlite-autoconf-3530400.tar.gz",
}

# SQLite puts this in every program. It identifies release 3.53.4.
SQLITE_ID = (b"2026-07-24 19:02:57 bf7c7f30031888f4e796e429ab397887"
             b"9485813aaca6f641c7b33e4e09459bcc")
SQLITE_PATTERN = re.compile(
    rb"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [0-9a-f]{64}(?![0-9a-f])")

# The records of k3s and the shim have the same linker flags. Only these
# switches are allowed, and -X may only set these version variables.
SWITCHES = ["-w", "-s", "-extldflags", "-static -lm -ldl -lz -lpthread"]
VARIABLES = [
    "github.com/k3s-io/k3s/pkg/version.Version",
    "github.com/k3s-io/k3s/pkg/version.GitCommit",
    "k8s.io/client-go/pkg/version.gitVersion",
    "k8s.io/client-go/pkg/version.gitCommit",
    "k8s.io/client-go/pkg/version.gitTreeState",
    "k8s.io/client-go/pkg/version.buildDate",
    "k8s.io/component-base/version.gitVersion",
    "k8s.io/component-base/version.gitCommit",
    "k8s.io/component-base/version.gitTreeState",
    "k8s.io/component-base/version.buildDate",
    "sigs.k8s.io/cri-tools/pkg/version.Version",
    "github.com/containerd/containerd/v2/version.Version",
    "github.com/containerd/containerd/v2/version.Package",
    "github.com/containernetworking/plugins/pkg/utils/buildversion"
    ".BuildVersion",
    "github.com/containernetworking/plugins/plugins/meta/flannel.Program",
    "github.com/containernetworking/plugins/plugins/meta/flannel.Version",
    "github.com/containernetworking/plugins/plugins/meta/flannel.Commit",
    "github.com/containernetworking/plugins/plugins/meta/flannel.buildDate",
    "github.com/cloudnativelabs/kube-router/v2/pkg/version.Version",
    "github.com/cloudnativelabs/kube-router/v2/pkg/version.BuildDate",
    "github.com/Mirantis/cri-dockerd/cmd/version.Version",
    "github.com/Mirantis/cri-dockerd/cmd/version.GitCommit",
    "github.com/Mirantis/cri-dockerd/cmd/version.BuildTime",
    "go.etcd.io/etcd/api/v3/version.GitSHA",
    "github.com/k3s-io/helm-controller/pkg/controllers/chart.DefaultJobImage",
]
# No space or quote can get in, so a value cannot add another flag.
VARIABLE = re.compile(r"[\w./-]+=[\w./:+-]+")

# The build tags of the server. The shim has netgo instead of netcgo.
TAGS = ("ctrd,netcgo,osusergo,providerless,urfave_cli_no_docs,"
        "sqlite_unlock_notify,sqlite_vtable,sqlite_stat4,"
        "sqlite_preupdate_hook,sqlite_math_functions,sqlite_dbstat,"
        "sqlite_column_metadata,apparmor,seccomp,static_build,libsqlite3,"
        "selinux")
# The C flags of the server select the interfaces in SQLite's header.
SQLITE_FLAGS = tuple(f"-DSQLITE_{name}" for name in (
    "DEFAULT_MEMSTATUS=0", "DISABLE_INTRINSIC", "ENABLE_COLUMN_METADATA",
    "ENABLE_DBPAGE_VTAB", "ENABLE_DBSTAT_VTAB", "ENABLE_MATH_FUNCTIONS",
    "ENABLE_MEMORY_MANAGEMENT", "ENABLE_OFFSET_SQL_FUNC",
    "ENABLE_PREUPDATE_HOOK", "ENABLE_RBU", "ENABLE_RTREE", "ENABLE_SESSION",
    "ENABLE_SNAPSHOT", "ENABLE_STAT4", "ENABLE_UNLOCK_NOTIFY",
    "LIKE_DOESNT_MATCH_BLOBS", "THREADSAFE=1", "WITHOUT_ZONEMALLOC"))


class Build(NamedTuple):
    """The reviewed build of one program."""

    # The main package, relative to the project.
    package: str
    # The build tags that the program must have recorded.
    tags: str
    # The build mode, which is a key of KINDS.
    mode: str
    # The flags for the C linker, without the map that this command adds.
    external: str
    # The C libraries that must supply code.
    libraries: frozenset
    # The C compiler flags that the program must have recorded.
    cflags: tuple = ()


# Build the small programs first, so that a broken builder fails early.
BUILDS = {
    "runc": Build(".", "apparmor,seccomp,selinux,netgo,osusergo", "pie",
                  "-static-pie", frozenset({"libc.a", "libseccomp.a"})),
    "containerd-shim-runc-v2": Build(
        "./cmd/containerd-shim-runc-v2", TAGS.replace("netcgo", "netgo"),
        "exe", SWITCHES[-1], frozenset()),
    "k3s": Build("./cmd/server", TAGS, "exe", SWITCHES[-1],
                 frozenset({"libc.a", "libsqlite3.a"}), SQLITE_FLAGS),
}


def apk_packages():
    """Return the installed package versions and the owner of each file."""
    for name in ("/usr/lib/apk/db/installed", "/lib/apk/db/installed"):
        database = Path(name)
        if database.exists():
            break
    versions, owners = {}, {}
    package = folder = ""
    for line in database.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition(":")
        if key == "P":
            package = value
        elif key == "V":
            versions[package] = value
        elif key == "F":
            folder = value
        elif key == "R":
            owners[f"/{folder}/{value}"] = package
    return versions, owners


def environment(go, workspace, cpu, cflags):
    """Return the only variables that a build step can see."""
    # Keep temporary files on the same disk, where cleanup removes them.
    temporary = workspace / "tmp"
    temporary.mkdir()
    env = {
        "PATH": f"{go.parent}:/usr/bin:/bin", "LC_ALL": "C", "TZ": "UTC",
        "HOME": str(workspace / "home"), "TMPDIR": str(temporary),
        "GO111MODULE": "on", "GOENV": "off", "GOFLAGS": "", "GOWORK": "off",
        "GOPROXY": "off", "GOSUMDB": "off", "GOVCS": "*:off",
        "GOTOOLCHAIN": "local", "GOMAXPROCS": "3", "GOOS": "linux",
        "GOARCH": cpu, "CGO_ENABLED": "1",
        "GOPATH": str(workspace / "home/go"),
        "GOCACHE": str(workspace / "home/cache"),
    }
    # Go has its own defaults for C flags, which upstream keeps for the others.
    if cflags:
        env["CGO_CFLAGS"] = " ".join(cflags)
    return env


def capture(env, *command):
    """Return the text output of an inspection tool."""
    return subprocess.run(command, env=env, check=True, text=True,
                          stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE).stdout


def linker_flags(build, settings):
    """Return the flags for Go's linker after checking the recorded build."""
    cgo = {name: settings.get(f"CGO_{name}", "").split()
           for name in ("CFLAGS", "CPPFLAGS", "CXXFLAGS", "LDFLAGS")}
    if (settings.get("-tags") != build.tags
            or settings.get("-buildmode") != build.mode
            or cgo.pop("CFLAGS") != list(build.cflags) or any(cgo.values())):
        raise ValueError("review the recorded build settings")

    # Go records no linker flags for runc, because it uses -trimpath. These
    # are the flags of its static target, with our own label for the commit.
    if build.mode == "pie":
        if "-ldflags" in settings:
            raise ValueError("review the recorded linker flags")
        return "-X main.gitCommit=relinked -linkmode external -w -s"

    # Split the recorded text only to compare it. No shell sees any of it.
    variables, switches = [], []
    tokens = iter(shlex.split(settings["-ldflags"]))
    for token in tokens:
        if token == "-X":
            variables.append(next(tokens, ""))
        else:
            switches.append(token)
    if (switches != SWITCHES
            or [item.partition("=")[0] for item in variables] != VARIABLES
            or not all(VARIABLE.fullmatch(item) for item in variables)):
        raise ValueError("review the recorded linker flags")
    return " ".join([*(f"-X {item}" for item in variables), "-w -s"])


def compile_program(go, env, project, build, flags, workspace):
    """Compile and link one program, and return it with its linker map."""
    program, linked = workspace / "program", workspace / "link.map"
    # The map lists the C archives that supplied code. It does not change the
    # program. Go does not call the C linker for a program without C code.
    external = f"{build.external} -Wl,-Map={linked}"
    command = [go, "build", "-p=3", "-mod=readonly", "-buildvcs=false",
               f"-buildmode={build.mode}", f"-tags={build.tags}",
               f"-ldflags={flags} -extldflags '{external}'", "-o", program]
    if build.mode == "pie":
        command.append("-trimpath")
    subprocess.run([*command, build.package], cwd=project, env=env, check=True,
                   stdin=subprocess.DEVNULL)
    return program, linked


def check_elf(program, cpu, mode, env):
    """Require a static program of the expected kind for the native CPU."""
    text = capture(env, "readelf", "-W", "-h", "-l", "-d", program)
    fields = dict(re.findall(r"^\s*(Type|Machine):\s*(.+?)\s*$", text, re.M))
    if fields != {"Type": KINDS[mode], "Machine": MACHINES[cpu]}:
        raise ValueError(f"unexpected program format: {fields}")
    if "INTERP" in text or "(NEEDED)" in text:
        raise ValueError("the program is not static")


def check_go(go, program, info, cpu, build, env):
    """Require the recorded Go version, main package and linked modules."""
    actual = json.loads(capture(env, go, "version", "-m", "-json", program))
    settings, tags = rebuild_go.build_settings(actual, cpu)

    def modules(record):
        """Return the selected version of each linked module."""
        return {(dep["Path"], dep["Version"]) for dep in record["Deps"]}

    if (actual["GoVersion"] != info["GoVersion"]
            or actual["Path"] != info["Path"] or tags != build.tags
            or settings["CGO_ENABLED"] != "1"
            or modules(actual) != modules(info)):
        raise ValueError("the Go build information differs from the record")
    return len(modules(actual))


def check_sqlite(program):
    """Require the expected SQLite release and no second copy of another."""
    with program.open("rb") as source:
        with mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
            found = set(SQLITE_PATTERN.findall(data))
    if found != {SQLITE_ID}:
        raise ValueError(f"unexpected SQLite source IDs: {sorted(found)}")
    return SQLITE_ID.decode()


def digest(path):
    """Return the SHA-256 of a file."""
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def linked_libraries(linked, required, versions, owners):
    """Identify every static C library in the map by origin and digest."""
    paths = set()
    if linked.exists():
        with linked.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                # Only the list of included members starts at the margin with
                # a path. Its form is /usr/lib/libexample.a(member.o).
                if match := re.match(r"(/\S+\.a)\(", line):
                    paths.add(match[1])

    result = {}
    for path in sorted({Path(path).resolve() for path in paths}):
        if path in LOCAL:
            archive = Path("/src/runtime/distfiles/v3.24") / LOCAL[path]
            result[str(path)] = {"archive": archive.name, "sha256": digest(path),
                                 "sourceSha256": digest(archive)}
            continue
        package = owners.get(str(path))
        if not package:
            raise ValueError(f"no installed package has {path}")
        result[str(path)] = {"package": package, "version": versions[package],
                             "sha256": digest(path)}
    missing = required - {Path(path).name for path in result}
    if missing:
        raise ValueError(f"not linked: {', '.join(sorted(missing))}")
    return result


def relink(args, name, workspace, packages):
    """Prepare, compile and check one program, and describe the result."""
    build = BUILDS[name]
    project, info, _ = rebuild_go.prepare(SimpleNamespace(
        reports=args.reports, cache=args.cache, cpu=args.cpu, program=name,
        data=None, webui=None), workspace)
    settings, _ = rebuild_go.build_settings(info, args.cpu)
    flags = linker_flags(build, settings)

    # The recorded compiler must be native to this machine and CPU.
    env = environment(args.go, workspace, args.cpu, build.cflags)
    expected = f"go version {info['GoVersion']} linux/{args.cpu}"
    if capture(env, args.go, "version").strip() != expected:
        raise ValueError(f"this program needs {expected}")

    program, linked = compile_program(args.go, env, project, build, flags,
                                      workspace)
    check_elf(program, args.cpu, build.mode, env)
    result = {
        "source": project.name, "package": info["Path"],
        "goVersion": info["GoVersion"], "buildMode": build.mode,
        "tags": build.tags, "externalFlags": build.external,
        "modules": check_go(args.go, program, info, args.cpu, build, env),
        "libraries": linked_libraries(linked, build.libraries, *packages),
        "size": program.stat().st_size, "sha256": digest(program),
    }
    if name == "k3s":
        result["sqliteSourceId"] = check_sqlite(program)
    return result


def main():
    """Relink all three programs and write the report only if all pass."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cpu", choices=MACHINES)
    parser.add_argument("reports", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("output", type=Path, help="empty private directory")
    args = parser.parse_args()
    go = shutil.which("go")
    if not go:
        parser.error("go command not found")
    args.go = Path(go).resolve()

    # The linker flags contain this path, so it cannot have special characters.
    output = args.output.resolve()
    if not re.fullmatch(r"[\w./-]+", str(output)):
        parser.error("use an output path without spaces or punctuation")
    if any(output.iterdir()):
        parser.error("the output directory is not empty")

    # A fixed directory keeps paths in the programs stable. Remove each tree
    # and compiler cache before the next program to limit the disk space.
    packages = apk_packages()
    workspace, programs = output / "work", {}
    for name in BUILDS:
        print(f"{args.cpu}: relinking {name}", flush=True)
        workspace.mkdir(mode=0o700)
        try:
            programs[name] = relink(args, name, workspace, packages)
        finally:
            shutil.rmtree(workspace)
    (output / f"relink-{args.cpu}.json").write_text(json.dumps({
        "cpu": args.cpu, "programs": programs, "packages": packages[0],
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{args.cpu}: relinked {len(programs)} programs")


if __name__ == "__main__":
    main()
