#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Assemble editable sources of one Go program and list its packages offline."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sources  # noqa: E402


# Each program is named by its file in the inventories, except the launcher.
PROGRAMS = {
    "launcher": "k3s-io/k3s",
    "k3s": "k3s-io/k3s",
    "cni": "rancher/plugins",
    "containerd-shim-runc-v2": "k3s-io/containerd",
    "runc": "opencontainers/runc",
    "helm": "helm/helm",
    "coredns": "coredns/coredns",
    "metrics-server": "kubernetes-sigs/metrics-server",
    "local-path-provisioner": "rancher/local-path-provisioner",
    "traefik": "traefik/traefik",
    "mapkubeapis": "helm/helm-mapkubeapis",
    "helm-set-status": "k3s-io/helm-set-status",
}
# The charts that the K3s server embeds, as in the pinned manifests.
CHARTS = ("traefik", "traefik-crd")
CHART_VERSION = "40.1.8+up40.1.0"

# Only these spellings may reach a path, a go.mod file or the go command line.
# The first group rejects "." and ".." as path components.
NAME = re.compile(r"(?!(?:.*/)?\.{1,2}(?:/|$))"
                  r"[A-Za-z0-9][A-Za-z0-9.-]*(?:/[A-Za-z0-9._~-]+)*")
VERSION = re.compile(r"v[0-9][0-9A-Za-z.+~-]*")
# The directives that survive when a go.mod file is written again.
MODULE_LINE = re.compile(r'^module[ \t]+"?([^\s"]+)', re.M)
GO_LINE = re.compile(r"^go[ \t]+(\d[\w.]*)", re.M)
GODEBUG_LINES = re.compile(r"^godebug[ \t]*(?:\([^)]*\)|[^\s(].*)$", re.M)
# The Go version that a vendor tree records for a module.
VENDOR_GO = re.compile(r"## (?:explicit; )?go (\d[\w.]*)")


def build_record(reports, program, cpu):
    """Return the only build record that the inventories have for a program."""
    binary = json.loads((reports / f"executable-{cpu}.json").read_bytes())
    if program == "launcher":
        return binary["launcher"]

    # Layers can repeat a program, but every copy must have the same record.
    airgap = json.loads((reports / f"k3s-{cpu}.json").read_bytes())
    found = []
    for layer in [binary["archive"], *airgap["layers"].values()]:
        for file in layer["files"]:
            info = file.get("go")
            if (info and file["path"].rpartition("/")[2] == program
                    and info not in found):
                found.append(info)
    if len(found) != 1:
        raise ValueError(f"{len(found)} build records for {program}")
    return found[0]


def build_settings(info, cpu):
    """Return the recorded settings and the build tags in the form Go takes."""
    # Go leaves out the value of an empty setting, such as unused C flags.
    settings = {item["Key"]: item.get("Value", "") for item in info["Settings"]}
    if (settings.get("GOOS") != "linux" or settings.get("GOARCH") != cpu
            or settings.get("CGO_ENABLED") not in ("0", "1")):
        raise ValueError("unexpected build target")
    tags = re.split(r"[ ,]+", settings.get("-tags", "").strip(" ,"))
    if not all(re.fullmatch(r"[\w.]*", tag) for tag in tags):
        raise ValueError("unexpected build tags")
    return settings, ",".join(tags)


def project_archive(cache, repo):
    """Check a pinned project archive again and return it with its root."""
    pin = json.loads(sources.PROJECTS.read_bytes())[repo]
    root = f"{repo.split('/')[-1]}-{pin['commit']}"
    path = cache / "projects" / f"{root}.tar.gz"
    sources.project(path, pin)
    return path, root


def unpack_project(cache, repo, workspace):
    """Unpack the regular files and directories of a pinned project."""
    path, root = project_archive(cache, repo)
    with tarfile.open(path) as archive:
        # Links are only test fixtures here. One points outside its project.
        members = [item for item in archive if item.isreg() or item.isdir()]
        for item in members:
            parts = item.name.split("/")
            if parts[0] != root or ".." in parts:
                raise ValueError(f"unexpected file name in {path.name}")
        archive.extractall(workspace, members=members, filter="data")
    return workspace / root


def unpack_module(cache, entry, folder):
    """Check a module archive against its Go sum again and unpack it."""
    path = cache / "modules" / sources.module(cache / "modules", entry, False)
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            name = item.filename.removeprefix(f"{entry[0]}@{entry[1]}/")
            if item.is_dir():
                continue
            if "\\" in name or {"", ".", ".."} & set(name.split("/")):
                raise ValueError(f"unexpected file name in {path.name}")
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as data, target.open("xb") as out:
                shutil.copyfileobj(data, out)


def vendored(project):
    """Map the modules in a vendor tree to the Go version recorded for each.

    A key has the import path, and the path and version of the module whose
    source is in the tree. These differ if the project replaces the module.
    """
    listing = project / "vendor/modules.txt"
    modules, current = {}, None
    if not listing.exists():
        return modules
    for line in listing.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            # Lines without a version only repeat replacements from go.mod.
            original, _, replacement = line[2:].partition(" => ")
            words = original.split()
            current = None
            if len(words) == 2:
                chosen = replacement.split() or words
                current = words[0], chosen[0], chosen[-1]
                modules.setdefault(current, None)
        elif current and (match := VENDOR_GO.fullmatch(line)):
            modules[current] = match[1]
    return modules


def copy_vendored(project, vendor, name, folder):
    """Copy one vendored module without the other modules below its path."""
    root = project / "vendor"
    owners = {key[0] for key in vendor}

    def nested(directory, names):
        """Leave out directories that belong to another module."""
        base = Path(directory).relative_to(root).as_posix()
        return [leaf for leaf in names if f"{base}/{leaf}" in owners]

    shutil.copytree(root / name, folder, symlinks=True, ignore=nested,
                    dirs_exist_ok=True)


def flatten(folder, name, version=None):
    """Drop the requirements of a module and return its Go version.

    The main module lists every linked module. Without this change, Go would
    ask for go.mod files of modules that were never linked.
    """
    path = folder / "go.mod"
    if path.exists():
        match = GO_LINE.search(path.read_text(encoding="utf-8"))
        version = match and match[1]
        path.rename(folder / "go.mod.upstream")
    directive = f"\ngo {version}\n" if version else ""
    path.write_text(f"module {name}\n{directive}", encoding="utf-8")
    return version


def add_module(dep, project, vendor, sums, cache, modules):
    """Prepare the exact source of one dependency for a local replacement."""
    name, selected = dep["Path"], dep.get("Replace") or dep
    key = selected["Path"], selected["Version"]
    if not NAME.fullmatch(name) or not VERSION.fullmatch(dep["Version"]):
        raise ValueError(f"invalid module: {name}@{dep['Version']}")

    # A local replacement is already in the project and stays in its place.
    if key[0].startswith("./"):
        if not NAME.fullmatch(key[0][2:]):
            raise ValueError(f"invalid local replacement: {key[0]}")
        folder = project / key[0][2:]
        return folder, flatten(folder, name)

    # The project's own copy comes first for a module without a sum. Builders
    # also updated some modules after vendoring. Their exact archives are in
    # the cache because another program records the same version with a sum.
    folder = modules / name.replace("/", "_")
    folder.mkdir()
    if not selected.get("Sum") and (name, *key) in vendor:
        copy_vendored(project, vendor, name, folder)
        return folder, flatten(folder, name, vendor[(name, *key)])
    checksum = selected.get("Sum") or sums.get(key)
    if not checksum:
        raise ValueError(f"no source for {key[0]}@{key[1]}")
    unpack_module(cache, (*key, checksum), folder)
    return folder, flatten(folder, name)


def write_main(project, info, replacements, versions):
    """Select every recorded module in the project's own go.mod file."""
    path = project / "go.mod"
    text = path.read_text(encoding="utf-8")
    match = MODULE_LINE.search(text)
    if not match or match[1] != info["Main"]["Path"]:
        raise ValueError("the program was built from another main module")

    # Go rejects a main module that is older than one of its dependencies.
    match = GO_LINE.search(text)
    versions = [item for item in (match and match[1], *versions) if item]
    newest = max(versions, key=lambda item: [
        int(number) for number in re.findall(r"\d+", item)])
    lines = [f"module {info['Main']['Path']}", f"go {newest}",
             *GODEBUG_LINES.findall(text)]
    for name, version, folder in replacements:
        relative = Path(os.path.relpath(folder, project)).as_posix()
        if not relative.startswith("../"):
            relative = f"./{relative}"
        lines += [f"require {name} {version}", f"replace {name} => {relative}"]
    path.rename(project / "go.mod.upstream")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def merge_flannel(cache, project, workspace):
    """Make the flannel plugin a package of the networking plugins."""
    flannel = unpack_project(cache, "flannel-io/cni-plugin", workspace)
    for path in flannel.glob("go.*"):
        path.unlink()
    for path in flannel.glob("*.go"):
        text = path.read_bytes()
        text = text.replace(b"package main", b"package flannel")
        path.write_bytes(text.replace(b"func main", b"func Main"))

    # Upstream discards the copy in the plugins tree.
    target = project / "plugins/meta/flannel"
    if target.exists():
        shutil.rmtree(target)
    flannel.rename(target)


def embed_server_files(reports, cache, cpu, project):
    """Copy the manifests and charts to where the K3s server embeds them."""
    for item in (project / "manifests").iterdir():
        # Upstream copies with a shell pattern, which skips hidden files.
        if item.name.startswith("."):
            continue
        target = project / "pkg/deploy/embed" / item.name
        if item.is_dir():
            shutil.copytree(item, target)
        else:
            shutil.copyfile(item, target)

    # The inventory has the digests of the charts in the shipped server.
    binary = json.loads((reports / f"executable-{cpu}.json").read_bytes())
    server, = [file for file in binary["archive"]["files"]
               if file["path"] == "bin/k3s"]
    digests = {chart["name"]: chart["sha256"] for chart in server["charts"]}
    if set(digests) != set(CHARTS):
        raise ValueError("review the chart selection")
    folder = project / "pkg/static/embed/charts"
    folder.mkdir()
    path, root = project_archive(cache, "k3s-io/k3s-charts")
    with tarfile.open(path) as archive:
        for name in CHARTS:
            leaf = f"{name}-{CHART_VERSION}.tgz"
            data = archive.extractfile(f"{root}/assets/{name}/{leaf}").read()
            if hashlib.sha256(data).hexdigest() != digests[name]:
                raise ValueError(f"{leaf} differs from the shipped chart")
            (folder / leaf).write_bytes(data)


def embed_data(data, project):
    """Copy the packed programs to the name that the launcher expects."""
    target = project / "pkg/data/embed/data"
    shutil.copyfile(data, target)
    with target.open("rb") as content:
        digest = hashlib.file_digest(content, "sha256").hexdigest()
    target.rename(target.with_name(f"{digest}.tar.zst"))


def add_files(args, project, workspace):
    """Repeat the upstream file preparation and return any warnings."""
    if args.program == "cni":
        merge_flannel(args.cache, project, workspace)
    elif args.program == "k3s":
        embed_server_files(args.reports, args.cache, args.cpu, project)
    elif args.program == "launcher":
        if not args.data:
            return ["no --data: go list checked only the code. The launcher "
                    "has no programs to unpack."]
        embed_data(args.data, project)
    elif args.program == "traefik":
        if not args.webui:
            return ["no --webui: go list checked only the code. The generated "
                    "web interface is missing."]
        shutil.copytree(args.webui, project / "webui/static",
                        dirs_exist_ok=True)
    return []


def prepare(args, workspace):
    """Create the source tree and return it with its record and warnings."""
    # This also checks the release and CPU of all four inventories.
    recorded, _ = sources.dependencies(args.reports)
    sums = {(name, version): value for name, version, value in recorded}
    info = build_record(args.reports, args.program, args.cpu)

    project = unpack_project(args.cache, PROGRAMS[args.program], workspace)
    vendor = vendored(project)
    modules = workspace / "modules"
    modules.mkdir()
    replacements, versions = [], []
    for dep in info["Deps"] or []:
        folder, version = add_module(dep, project, vendor, sums, args.cache,
                                     modules)
        replacements.append((dep["Path"], dep["Version"], folder))
        versions.append(version)
    write_main(project, info, replacements, versions)

    # Go prefers a vendor directory, which would hide the selected modules.
    if vendor:
        shutil.rmtree(project / "vendor")
    return project, info, add_files(args, project, workspace)


def list_packages(go, project, workspace, package, settings, tags):
    """Resolve all packages for the target without compiling or running them."""
    env = {
        "PATH": str(Path(go).parent), "HOME": str(workspace / "home"),
        "LC_ALL": "C", "GO111MODULE": "on", "GOENV": "off", "GOFLAGS": "",
        "GOWORK": "off", "GOPROXY": "off", "GOSUMDB": "off",
        "GOVCS": "*:off", "GOTOOLCHAIN": "local", "GOMAXPROCS": "2",
        "GOPATH": str(workspace / "home/go"),
        "GOCACHE": str(workspace / "home/cache"),
        "GOOS": "linux", "GOARCH": settings["GOARCH"],
        "CGO_ENABLED": settings["CGO_ENABLED"],
    }
    # Go checks embed patterns only when the output includes EmbedFiles. With
    # -e it reports the errors of every package instead of the first ones.
    output = subprocess.run(
        [go, "list", "-e", "-deps", "-mod=readonly", "-buildvcs=false",
         f"-tags={tags}", "-json=ImportPath,Module,EmbedFiles,Error", package],
        cwd=project, env=env, stdout=subprocess.PIPE, check=True,
    ).stdout.decode().strip()

    # The output is a sequence of JSON objects without separators.
    decoder, position = json.JSONDecoder(), 0
    linked, errors = set(), []
    while position < len(output):
        item, position = decoder.raw_decode(output, position)
        while position < len(output) and output[position].isspace():
            position += 1
        if item.get("Module"):
            linked.add(item["Module"]["Path"])
        if item.get("Error"):
            errors.append(f"{item['ImportPath']}: {item['Error']['Err']}")
    return linked, errors


def arguments():
    """Parse the command line and check the files that the caller supplies."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("workspace", type=Path, help="new directory to create")
    parser.add_argument("cpu", choices=["amd64", "arm64"])
    parser.add_argument("program", choices=PROGRAMS)
    parser.add_argument("--go", default="go", help="go command to use")
    parser.add_argument("--data", type=Path, metavar="FILE",
                        help="packed programs to embed in the launcher")
    parser.add_argument("--webui", type=Path, metavar="DIR",
                        help="compiled web interface to embed in traefik")
    args = parser.parse_args()
    args.go = shutil.which(args.go)
    if not args.go:
        parser.error("go command not found")

    # Go cannot embed links, and a link could add files from elsewhere.
    if args.data:
        if args.program != "launcher":
            parser.error("--data is only for launcher")
        if args.data.is_symlink() or not args.data.is_file():
            parser.error("--data needs a regular file")
    if args.webui:
        if args.program != "traefik":
            parser.error("--webui is only for traefik")
        if not (args.webui / "index.html").is_file():
            parser.error("--webui needs a directory with index.html")
        for path in (args.webui, *args.webui.rglob("*")):
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                parser.error(f"not a regular file or directory: {path}")
    return args


def main():
    """Prepare one program and fail if a package or pattern is missing."""
    args = arguments()

    # An existing directory could hold files that change the result.
    workspace = args.workspace.resolve()
    workspace.mkdir(mode=0o700)
    project, info, warnings = prepare(args, workspace)

    # The package must be in the main module and cannot look like an option.
    settings, tags = build_settings(info, args.cpu)
    package, module = info["Path"], info["Main"]["Path"]
    if (not NAME.fullmatch(package)
            or not f"{package}/".startswith(f"{module}/")):
        raise ValueError(f"unexpected main package: {package}")
    linked, errors = list_packages(os.path.abspath(args.go), project,
                                   workspace, package, settings, tags)
    recorded = {dep["Path"] for dep in info["Deps"] or []}
    print(json.dumps({
        "program": args.program, "cpu": args.cpu, "source": str(project),
        "package": package, "goVersion": info["GoVersion"], "tags": tags,
        "settings": settings, "unusedModules": sorted(recorded - linked),
        "warnings": warnings,
    }, indent=2, sort_keys=True))

    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if errors:
        raise SystemExit("\n".join(errors))


if __name__ == "__main__":
    main()
