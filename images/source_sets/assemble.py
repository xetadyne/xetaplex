#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Assemble one source set of a guest image release from local inputs."""

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib

# Compiled files would make the checkout dirty. Isolated mode adds no script
# directory, so locate the shared module here.
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dashboard  # noqa: E402
from plan import (CPUS, KINDS, ROOT, Plan, checkout, digest,  # noqa: E402
                  encode, images, is_notice, members, write_archive)


# Disks that contain each Alpine package group, as images/build.sh builds them.
# Every disk with a root filesystem starts from the shared boot group.
GROUPS = {
    "boot": ("container", "kubernetes", "debian"),
    "utility": ("utility",),
    "container": ("container",),
    "kubernetes": ("kubernetes",),
}
# Disks that need each set, as in the source mapping of kernel_release.
DISKS = {"kernel": KINDS, "alpine": KINDS, "debian": ("debian",),
         "kubernetes": ("kubernetes",)}
# The only fields of the record that a person writes for a set.
REVIEW = {"schema", "files", "components", "resolved"}
# Reviewed digests of the K3s executable inventories. layers.json has those of
# the layer inventories. A new inventory needs a review before it is parsed.
EXECUTABLES = {
    "amd64": "e694121cf7d4b9a822c12ccc6714a509f86d5956bd22fa8f6ac96c276f5a9479",
    "arm64": "a6503efb77bb27c801254621e5fbefd28c1abd99d50fd41c41ae92d93cbd97df",
}
# File names of source archives. BusyBox names one Buildroot archive by its tag.
ARCHIVE = re.compile(r".+\.tar\.\w+|\d{4}\.\d{2}")


def run(script, *arguments):
    """Run the verify command of an existing collector and return its report."""
    # Full isolation would hide the modules beside a script that imports them.
    return subprocess.run(
        [sys.executable, "-EsB", str(ROOT / script), *map(str, arguments)],
        stdout=subprocess.PIPE, check=True).stdout.decode()


def load(script):
    """Import a script by path, because several have the same module name."""
    path = ROOT / script
    spec = importlib.util.spec_from_file_location(
        f"{path.parent.name}_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def kernel_build(plan, linux, folder, cpu):
    """Add the configuration of one kernel after matching it to this tree."""
    payload = folder / "native/payload"
    with plan.step(f"{cpu} kernel build"):
        if (folder / "commit").read_text().strip() != plan.commit:
            raise ValueError("the disks were built from another commit")

        # The same list has the digests of the kernel, modules and disks.
        rows = (folder / "SHA256SUMS").read_text().splitlines()
        sums = {name: value for value, name in
                (row.split("  ", 1) for row in rows)}
        for leaf in ("kernel.config", "kernel.release"):
            if digest(payload / leaf) != sums[f"native/payload/{leaf}"]:
                raise ValueError(f"{leaf} does not match SHA256SUMS")
        release = (payload / "kernel.release").read_text().strip()
        if release != linux.RELEASE:
            raise ValueError(f"unexpected kernel release {release}")

        # Kbuild adds defaults, but must keep every requested setting.
        requested = {
            line for name in ("common", cpu)
            for line in (ROOT / "kernel/config" / name).read_text().splitlines()
            if line.startswith("CONFIG_") and not line.endswith("=n")}
        actual = (payload / "kernel.config").read_text().splitlines()
        if missing := sorted(requested - set(actual)):
            raise ValueError(f"kernel.config lacks {', '.join(missing)}")
    plan.add(f"linux/kernel-{cpu}.config", payload / "kernel.config")
    plan.add(f"linux/builder-{cpu}.tsv", folder / "packages.tsv")
    plan.add(f"linux/build-{cpu}.sha256", folder / "SHA256SUMS")


def program_version(name, url):
    """Return the name and version of one archive of the program collector."""
    match = re.fullmatch(
        r"(.+?)-(\d[\w.]*?)(?:-src)?\.(?:crate|tar\.\w+)", name)
    if match:
        return match.groups()
    # An unversioned archive comes from a URL that ends in a commit ID.
    return name.partition(".")[0], url.rpartition("/")[2]


def kernel(plan, inputs):
    """Add Linux, its configurations and the sources of the guest programs."""
    linux = load("kernel/build.py")
    everything = images(KINDS)

    # The build script owns the pins and the signature check.
    cache = inputs / "linux"
    with plan.step("Linux signature"):
        linux.inputs(cache, False)
    for name, (_, _, pin) in linux.INPUTS.items():
        leaf = name.replace("linux.", f"linux-{linux.VERSION}.")
        plan.add(f"linux/{leaf}", cache / pin, pin)
    tarball = f"linux/linux-{linux.VERSION}.tar.xz"
    plan.component("linux", linux.VERSION, tarball, everything)
    plan.notices(tarball, lambda name: name.partition("/")[2].startswith(
        ("COPYING", "LICENSES/")))
    for cpu in CPUS:
        kernel_build(plan, linux, inputs / f"disks-{cpu}", cpu)

    # This tree holds the kernel changes, modules, boot script and programs.
    plan.component("xetaplex", plan.commit, "xetaplex.tar", everything)
    for name, folder in load("images/program_sources.py").PROGRAMS.items():
        package = tomllib.loads((ROOT / folder / "Cargo.toml").read_text())
        plan.component(name, package["package"]["version"], "xetaplex.tar",
                       everything)

    # Both programs are in the initramfs of every disk.
    cache = inputs / "programs"
    with plan.step("guest program sources"):
        report = run("images/program_sources.py", "verify", cache)
        plan.text("records/programs.json", report)
        for name, entry in json.loads(report).items():
            path = f"programs/{name}"
            plan.add(path, cache / name, entry["sha256"])
            plan.component(*program_version(name, entry["url"]), path,
                           everything)
            plan.notices(path, set(entry["notices"]).__contains__)


def locked(plan, prefix, cache, lock):
    """Add the files and notices of a lock in the Alpine collector's format."""
    for name, entry in lock["files"].items():
        plan.add(f"{prefix}/{name}", cache / name, entry["sha256"])
    for key, source in lock["sources"].items():
        # Some locks predate support for searching zstd archives. Preserve
        # them verbatim and scan the exact pinned bytes during assembly.
        skipped, found = [], False
        for leaf, texts in source["notices"].items():
            name = f"{prefix}/{source['inputs'][leaf]}"
            if texts:
                plan.notices(name, set(texts).__contains__)
                found = True
            elif texts is None:
                if name.endswith(".tar.zst") and plan.notices(name, is_notice):
                    found = True
                else:
                    skipped.append(leaf)

        if skipped or not found:
            plan.ask(f"notices/{prefix}/{key}",
                     "no license text found, or files that were not searched",
                     skipped)
        if source.get("network_build"):
            plan.ask(f"build-downloads/{prefix}/{key}",
                     "the recipe can download more source while building")


def go_sources(plan, inputs):
    """Include each statically linked Go runtime and the Alpine module zips."""
    cache = inputs / "go"
    tools = HERE / "toolchains.json"
    plan.add("records/toolchains.json", tools)
    pins = json.loads(tools.read_bytes())
    if plan.name == "alpine":
        alpine_go(plan, cache)

    # Both inventories identify the standard library by compiler version.
    for key in list(plan.open):
        if not key.startswith("go-toolchain/"):
            continue
        version = key.partition("/")[2]
        if version not in pins:
            continue
        name = f"{version}.src.tar.gz"
        member = f"go/{name}"
        plan.add(member, cache / name, pins[version]["sha256"])
        if plan.has(member) and plan.notices(member, is_notice):
            kind = "container" if plan.name == "alpine" else "kubernetes"
            cpus = {user.split(" ")[0] for user in plan.open[key]["details"]}
            plan.component("go", version.removeprefix("go"), member,
                           images([kind], sorted(cpus)))
            del plan.open[key]


def alpine_go(plan, cache):
    """Map linked modules to verified zips and flag unverified vendor trees."""
    programs = HERE / "alpine-go.json"
    plan.add("records/alpine-go.json", programs)
    locks = {cpu: json.loads(
        (ROOT / f"images/alpine/locks/{cpu}.json").read_bytes()) for cpu in CPUS}
    helper = load("images/kubernetes/sources.py")
    seen = set()
    for user, program in json.loads(programs.read_bytes()).items():
        cpu, _, path = user.partition("/")
        with plan.step(f"Alpine Go program {user}"):
            lock = locks[cpu]
            package = program["package"]
            if (package not in lock["groups"]["container"] or
                    program["sha256"] != lock["files"][package]["sha256"]):
                raise ValueError("refresh the Go inventory for this package")
            plan.ask("go-toolchain/" + program["go"],
                     "linked standard library", [f"{cpu} {path}"])
            if program["vendor"] or not program["modules"]:
                plan.ask("vendor/" + program["sha256"],
                         "check the package vendor tree against the program",
                         [user])
            for name, version, checksum in program["modules"]:
                entry = name, version, checksum
                member = (f"modules/{helper.escape(name)}/@v/"
                          f"{helper.escape(version)}.zip")
                if entry not in seen:
                    relative = helper.module(cache / "modules", entry, False)
                    if "modules/" + relative != member:
                        raise ValueError("unexpected Go archive name")
                    plan.add(member, cache / member)
                    if not plan.notices(member, is_notice):
                        plan.ask(f"notices/alpine/{name}@{version}",
                                 "no license text found")
                    seen.add(entry)
                plan.component(name, version, member, images(["container"], [cpu]))


def runtime(plan, inputs):
    """Retain static inputs that never appear in installed package lists."""
    path = HERE / plan.name / "runtime.json"
    cache = inputs / "runtime" / plan.name
    with plan.step("runtime sources"):
        run("images/source_sets/runtime.py", "verify", plan.name, cache)
    plan.add("records/runtime.json", path)
    lock = json.loads(path.read_bytes())
    for leaf, pin in lock["files"].items():
        # Go archives are already indexed by compiler version. The aports
        # recipe must identify those exact same bytes.
        if Path(leaf).name.startswith("go1."):
            name = "go/" + Path(leaf).name
            if not plan.has(name) or plan.files[name][1] != pin["sha256"]:
                plan.problems.append(f"missing or mismatched Go runtime: {name}")
            continue
        name = "runtime/" + leaf
        plan.add(name, cache / leaf, pin["sha256"])
        if leaf.startswith("distfiles/") and not plan.notices(name, is_notice):
            plan.ask(f"notices/{name}", "no license text found")

    # Every Alpine boot root has BusyBox. The compiler and static init
    # extras in the Alpine set are used by the container root alone.
    for key, entry in lock["sources"].items():
        _, package, _ = key.split("/")
        if entry.get("network_build"):
            plan.ask(f"build-downloads/runtime/{key}",
                     "the recipe can download more source while building")
        # Retain candidate build inputs without asserting a shipped version.
        if key in lock.get("candidateInputs", []):
            continue
        kinds = DISKS[plan.name]
        if plan.name == "alpine" and package not in ("utmps", "skalibs"):
            kinds = ["container"]
        plan.component(package, entry["recipe_version"],
                       "runtime/" + entry["archive"], images(kinds))

    # Keep verbatim terms alongside the actual copyright notices in source.
    terms = HERE / "terms.json"
    plan.add("records/terms.json", terms)
    for leaf, pin in json.loads(terms.read_bytes()).items():
        plan.add("LICENSES/" + leaf, cache / "terms" / leaf, pin["sha256"])


def alpine(plan, inputs):
    """Add the recipes and upstream files of all Alpine packages."""
    path = ROOT / "images/alpine/sources.json"
    lock = json.loads(path.read_bytes())
    with plan.step("Alpine sources"):
        run("images/alpine/sources.py", "verify", inputs / "alpine", path)
    plan.add("records/sources.json", path)
    locked(plan, "alpine", inputs / "alpine", lock)
    plan.ask(f"static-code/{digest(path)}",
             "code linked in from build dependencies, such as the C library in "
             "tini-static or the Go standard library, is not in the lock")

    # A recipe names all other files of its source, so map packages to it.
    archives = {package: source["archive"]
                for source in lock["sources"].values()
                for package in source["packages"]}
    for cpu in CPUS:
        path = ROOT / f"images/alpine/locks/{cpu}.json"
        plan.add(f"records/{cpu}.json", path)
        packages = json.loads(path.read_bytes())
        for group, names in packages["groups"].items():
            for name in names:
                entry = packages["files"][name]
                plan.component(entry["package"], entry["version"],
                               f"alpine/{archives[name]}",
                               images(GROUPS[group], [cpu]))


def debian(plan, inputs):
    """Add the source files and notices that both Debian builds retained."""
    for cpu in CPUS:
        folder = inputs / "debian" / cpu
        path = ROOT / f"images/debian/locks/{cpu}.json"
        lock = json.loads(path.read_bytes())
        with plan.step(f"{cpu} Debian build"):
            if (folder / "lock.json").read_bytes() != path.read_bytes():
                raise ValueError("the filesystem was built from another lock")
        plan.add(f"records/{cpu}.json", path)
        for entry in lock["files"]:
            if not entry["path"].endswith(".deb"):
                plan.add(entry["path"], folder / entry["path"],
                         entry["sha256"])

        # Map each package through its exact source name and version.
        descriptions = {(source["name"], source["version"]): source["dsc"]
                        for source in lock["sources"]}
        names, embedded = images(["debian"], [cpu]), set(descriptions)
        for package in lock["packages"]:
            key = package["source"], package["sourceVersion"]
            embedded.discard(key)
            plan.component(package["name"], package["version"],
                           descriptions[key], names)
            leaf = f"{package['name']}/copyright"
            plan.add(f"LICENSES/{cpu}/{leaf}", folder / "licenses" / leaf)

        # The lock has other sources only because packages embed their code.
        for key in sorted(embedded):
            plan.component(*key, descriptions[key], names)

            # Embedded code has no installed copyright file of its own.
            # The current Debian snapshot puts each in the packaging tar.
            archive = descriptions[key].removesuffix(".dsc") + ".debian.tar.xz"
            if archive not in plan.files or not plan.notices(
                    archive, lambda name: name == "debian/copyright"):
                plan.ask(f"notices/{archive}", "missing embedded copyright")
        with plan.step(f"{cpu} common licenses"):
            for path in (folder / "licenses/common-licenses").iterdir():
                plan.add(f"LICENSES/{cpu}/common-licenses/{path.name}", path)


def reviewed(plan, reports, lock):
    """Add the inventories and report whether all have a reviewed digest."""
    pins = {}
    for cpu in CPUS:
        pins[f"k3s-{cpu}.json"] = lock["reports"][cpu]["sha256"]
        pins[f"executable-{cpu}.json"] = EXECUTABLES[cpu]
    for leaf, expected in pins.items():
        plan.add(f"records/{leaf}", reports / leaf, expected)
    return all(f"records/{leaf}" in plan.files for leaf in pins)


def pinned(plan, prefix, cache, path):
    """Add the files of a lock without notices and return its archives."""
    archives, others = [], []
    for name, pin in json.loads(path.read_bytes())["files"].items():
        target = f"{prefix}/{name}"
        plan.add(target, cache / name, pin["sha256"])
        if not ARCHIVE.fullmatch(name):
            others.append(name)
            continue
        archives.append(name)
        if not plan.notices(target, is_notice):
            plan.ask(f"notices/{target}", "no license text found")
    if others:
        plan.ask(f"notices/{prefix}/{digest(path)}",
                 "files that were not searched for license texts", others)
    return archives


def archive_version(name):
    """Split the file name of an archive into its name and version."""
    stem = name.rpartition("/")[2].partition(".tar.")[0]
    name, _, version = stem.rpartition("-")
    return name, version


def buildroot(plan, inputs):
    """Add the locked inputs of the static tools in the K3s executable."""
    path = ROOT / "images/kubernetes/buildroot.json"
    with plan.step("Buildroot sources"):
        # The collector expects the k3s-root project beside these files.
        cache = plan.scratch()
        cache.mkdir()
        (cache / "projects").symlink_to(inputs / "kubernetes/projects")
        (cache / "buildroot").symlink_to(inputs / "buildroot")
        plan.text("records/buildroot.json",
                  run("images/kubernetes/root_sources.py", "verify", cache))

    # Retain build tools and headers without classifying them as programs
    # installed in a guest. GCC also supplies target runtime code.
    prefix = "kubernetes/buildroot"
    pins = json.loads(path.read_bytes())["files"]
    for name in pinned(plan, prefix, inputs / "buildroot", path):
        if ("/" in name and not name.startswith("linux/")
                and not pins[name].get("builderOnly")):
            plan.component(*archive_version(name), f"{prefix}/{name}",
                           images(["kubernetes"]))
    plan.ask(f"buildroot-inputs/{digest(path)}",
             "check the resolved configuration, host and target downloads "
             "and any differences from the embedded tools")


def busybox(plan, inputs, trusted):
    """Add the sources of the separate BusyBox image and its C library."""
    path = ROOT / "images/kubernetes/busybox.json"
    cache = inputs / "busybox"
    if trusted:
        with plan.step("BusyBox sources"):
            plan.text("records/busybox.json",
                      run("images/kubernetes/busybox_sources.py", "verify",
                          inputs / "reports", cache))
    pinned(plan, "busybox", cache, path)

    # The image has the BusyBox program and files of Debian's glibc packages.
    for name in json.loads(path.read_bytes())["files"]:
        if name.startswith("busybox-"):
            plan.component(*archive_version(name), f"busybox/{name}",
                           images(["kubernetes"]))
        elif name.endswith(".dsc"):
            source, _, version = name.split("/")[1].partition("_")
            plan.component(source, version, f"busybox/{name}",
                           images(["kubernetes"]))
    plan.ask(f"busybox-inputs/{digest(path)}",
             "check the builder packages and compare the BusyBox program "
             "and glibc files with the layer")


def pause(plan, inputs, trusted):
    """Map the two reviewed pause layers to the C program and runtimes."""
    cache = inputs / "pause"
    path = ROOT / "images/kubernetes/pause.json"
    pins = json.loads(path.read_bytes())
    plan.add("records/pause.json", path)
    locked(plan, "pause", cache, pins)
    plan.add("LICENSES/pause.txt", cache / "LICENSE",
             pins["files"]["LICENSE"]["sha256"])
    plan.component("pause", "3.10.2", "pause/build/pause/linux/pause.c",
                   images(["kubernetes"]))

    # The native libc and the cross-toolchain libc use different patches.
    for key, source in pins["sources"].items():
        package, version = key.split("_")
        if package in ("gcc-10-cross", "cross-toolchain-base"):
            cpus = ["arm64"]
        elif package == "glibc":
            cpus = {"2.31-9": ["arm64"], "2.31-13+deb11u13": ["amd64"]}[version]
        elif package == "gcc-10":
            cpus = CPUS
        else:
            continue
        plan.component(package, version, "pause/" + source["dsc"],
                       images(["kubernetes"], cpus))

    # Require each exact reviewed inventory and reject any other unknown
    # program in the same layer. Keep all other unknown layers open.
    if trusted:
        with plan.step("pause sources"):
            layers = json.loads(run("images/kubernetes/pause_sources.py",
                                    "verify", inputs / "reports", cache))
            for cpu in CPUS:
                item = f"unknown-programs/{cpu}/{layers[cpu]}"
                if plan.open[item]["details"] != ["pause"]:
                    raise ValueError(f"review the programs in {item}")
                del plan.open[item]


def inventory(plan, helper, reports, cpu):
    """Map one CPU's Go modules and return their archive paths by module."""
    executable = json.loads((reports / f"executable-{cpu}.json").read_bytes())
    airgap = json.loads((reports / f"k3s-{cpu}.json").read_bytes())
    embedded = executable["pin"]["dataSha256"]
    layers = {embedded: executable["archive"], **airgap["layers"]}

    # Collected sources narrow these questions, but do not answer them.
    pins = json.loads((ROOT / "images/kubernetes/busybox.json").read_bytes())
    partial = {
        embedded: "kubernetes/buildroot has inputs for the k3s-root tools, but "
        "no record maps each of these programs to its source",
        f"sha256:{pins['images'][cpu]['layerSha256']}":
        "busybox has BusyBox and glibc sources, but no record here maps each "
        "of these programs to its source",
    }
    programs = [("launcher", executable["launcher"])]
    for name, layer in layers.items():
        programs += [(file["path"], file["go"]) for file in layer["files"]
                     if file.get("go")]

        # Without a package database, nothing identifies these programs.
        unknown = [file["path"] for file in layer["files"]
                   if file.get("elf") and not file.get("go")]
        if unknown and not layer.get("packages"):
            plan.ask(f"unknown-programs/{cpu}/{name}", partial.get(
                name, "programs without a package record or Go module list"),
                     unknown)

    # A replacement is the module that was compiled, so it needs the source.
    modules = {}
    for path, info in programs:
        user = f"{cpu} {path}"
        plan.ask(f"go-toolchain/{info['GoVersion']}",
                 "the Go standard library in these programs", [user])
        for dependency in info["Deps"] or []:
            module = dependency.get("Replace") or dependency
            name, version = module["Path"], module["Version"]
            if not module.get("Sum"):
                plan.ask(f"module-without-sum/{name}@{version}",
                         "source is a vendored or local copy", [user])
                continue
            archive = (f"modules/{helper.escape(name)}/@v/"
                       f"{helper.escape(version)}.zip")
            modules[f"{name}@{version}"] = archive
            plan.component(name, version, f"kubernetes/{archive}",
                           images(["kubernetes"], [cpu]))
    return modules


def embedded_files(cache, reports):
    """Match scripts and Helm packages directly to the retained Git trees."""
    projects = json.loads((ROOT / "images/kubernetes/projects.json").read_bytes())
    version = "40.1.8+up40.1.0"
    records = []

    def match(cpu, item, repo, member, origin):
        """Require exactly one regular archive member with the shipped bytes."""
        root = repo.split("/")[-1] + "-" + projects[repo]["commit"]
        leaf = f"projects/{root}.tar.gz"
        path = f"{root}/{member}"
        sums = [hashlib.file_digest(data, "sha256").hexdigest()
                for _, data in members(cache / leaf, leaf, lambda n: n == path)]
        if sums != [item["sha256"]]:
            raise ValueError(f"{cpu} {origin} differs from {path}")
        records.append(dict(cpu=cpu, origin=origin, sha256=sums[0],
                            source=f"kubernetes/{leaf}", member=path))

    for cpu in CPUS:
        payload = json.loads((reports / f"executable-{cpu}.json").read_bytes())
        files = {item["path"]: item for item in payload["archive"]["files"]}
        match(cpu, files["bin/check-config"], "k3s-io/k3s",
              "contrib/util/check-config.sh", "bin/check-config")
        for script in ("iptables-detect.sh", "xtables-set-mode.sh"):
            path = "bin/aux/" + script
            match(cpu, files[path], "k3s-io/k3s-root",
                  "iptables-detect/" + script, path)

        # The two chart tarballs are embedded in the inner executable.
        charts = files["bin/k3s"]["charts"]
        if [c["name"] for c in charts] != ["traefik", "traefik-crd"]:
            raise ValueError(f"review the {cpu} chart selection")
        for chart in charts:
            name = chart["name"]
            match(cpu, chart, "k3s-io/k3s-charts",
                  f"assets/{name}/{name}-{version}.tgz",
                  f"bin/k3s at {chart['offset']} for {chart['size']} bytes")

        # The Helm plugin manifests precede the entry script. Locate each
        # file within the pinned layer list, retaining its exact layer.
        report = json.loads((reports / f"k3s-{cpu}.json").read_bytes())
        plugins = "home/klipper-helm/.local/share/helm/plugins/"
        for image, path, repo, member in (
            ("klipper-helm", "usr/bin/entry", "k3s-io/klipper-helm", "entry"),
            ("klipper-helm", plugins + "helm-mapkubeapis/config/Map.yaml",
             "helm/helm-mapkubeapis", "config/Map.yaml"),
            ("klipper-helm", plugins + "helm-mapkubeapis/plugin.yaml",
             "helm/helm-mapkubeapis", "plugin.yaml"),
            ("klipper-helm", plugins + "helm-set-status/plugin.yaml",
             "k3s-io/helm-set-status", "plugin.yaml"),
            ("klipper-lb", "usr/bin/entry", "k3s-io/klipper-lb", "entry"),
            ("mirrored-library-traefik", "entrypoint.sh",
             "traefik/traefik-library-image", "v3.7/alpine/entrypoint.sh"),
        ):
            layers, = [entry["layers"] for entry in report["images"]
                       if f"/{image}:" in entry["name"]]
            (layer, item), = [
                (key, entry) for key in layers
                for entry in report["layers"][key]["files"]
                if entry["path"] == path]
            match(cpu, item, repo, member, f"{layer}/{path}")
    return records


def upstream(plan, inputs, trusted):
    """Add the pinned projects and Go modules of the K3s programs."""
    reports, cache = inputs / "reports", inputs / "kubernetes"
    if trusted:
        with plan.step("Kubernetes sources"):
            plan.text("records/inputs.json",
                      run("images/kubernetes/sources.py", "verify", reports,
                          cache))

    # Search every archive, because this collector does not list notices.
    archives = {}
    path = ROOT / "images/kubernetes/projects.json"
    plan.add("records/projects.json", path)
    for repo, pin in json.loads(path.read_bytes()).items():
        leaf = f"projects/{repo.split('/')[-1]}-{pin['commit']}.tar.gz"
        plan.add(f"kubernetes/{leaf}", cache / leaf, pin["sha256"])
        # The Distroless recipe reconstructs the configuration files. Its
        # commit is not known to be the one used to build the layers.
        if repo != "GoogleContainerTools/distroless":
            plan.component(repo, pin["commit"], f"kubernetes/{leaf}",
                           images(["kubernetes"]))
        archives[f"{repo}@{pin['commit']}"] = leaf

    if trusted:
        with plan.step("embedded scripts and charts"):
            records = embedded_files(cache, reports)
            plan.text("records/embedded.json", encode(records))

    # The collector above has checked the module sums that Go recorded.
    helper = load("images/kubernetes/sources.py")
    for cpu in CPUS if trusted else ():
        with plan.step(f"{cpu} reports"):
            modules = inventory(plan, helper, reports, cpu)
            for leaf in sorted(set(modules.values()) - set(archives.values())):
                plan.add(f"kubernetes/{leaf}", cache / leaf)
            archives |= modules
    for name, leaf in archives.items():
        if not plan.notices(f"kubernetes/{leaf}", is_notice):
            plan.ask(f"notices/kubernetes/{name}", "no license text found")


def kubernetes(plan, inputs):
    """Add the sources of K3s and of the packages in its image layers."""
    path = ROOT / "images/kubernetes/layers.json"
    lock = json.loads(path.read_bytes())

    # Nothing may parse an inventory before its digest is checked.
    trusted = reviewed(plan, inputs / "reports", lock)
    upstream(plan, inputs, trusted)
    with plan.step("dashboard sources"):
        dashboard.include(plan, inputs / "dashboard")
    buildroot(plan, inputs)
    busybox(plan, inputs, trusted)
    pause(plan, inputs, trusted)
    if trusted:
        with plan.step("layer sources"):
            run("images/kubernetes/layer_sources.py", "verify",
                inputs / "layers", path,
                *(inputs / f"reports/k3s-{cpu}.json" for cpu in CPUS))
    plan.add("records/layers.json", path)

    # A layer key starts with the CPU whose disk contains the layer.
    locked(plan, "layers", inputs / "layers", lock)
    for key, layer in lock["layers"].items():
        for package in layer["packages"]:
            source = lock["sources"][package["source_record"]]
            plan.component(package["package"], package["version"],
                           f"layers/{source.get('dsc') or source['archive']}",
                           images(["kubernetes"], [key.partition("/")[0]]))

    # The reports cannot show these, so ask again whenever the lock changes.
    for item, reason in (
            ("static-code", "code linked in from build dependencies"),
            ("other-files", "scripts, charts and other files that no package "
             "record covers, and files changed after installation"),
            ("build-inputs", "other inputs of the K3s, networking plugin, Helm "
             "and image builds, such as generated files and build flags")):
        plan.ask(f"{item}/{digest(path)}", reason)


# Every set has a function with this signature and a folder of documents.
SETS = {"kernel": kernel, "alpine": alpine, "debian": debian,
        "kubernetes": kubernetes}


def review(plan, folder):
    """Apply the additions and answers that a person recorded for the set."""
    path, additions = folder / "review.json", folder / "additions"
    record = {"files": {}, "components": [], "resolved": []}
    with plan.step("review.json"):
        if path.exists():
            record = json.loads(path.read_bytes())
            if record.keys() != REVIEW or record["schema"] != 1:
                raise ValueError("unexpected schema or fields")
            plan.add("records/review.json", path)

        # Report the digest of an unlisted file, but never accept the file.
        for item in sorted(additions.rglob("*")):
            name = item.relative_to(folder).as_posix()
            if not item.is_dir() and name not in record["files"]:
                plan.problems.append(
                    f"{name}: not in review.json, SHA-256 is {digest(item)}")
        for name, expected in record["files"].items():
            if not name.startswith("additions/") or not expected:
                raise ValueError(f"invalid file entry: {name}")
            plan.add(name, folder / name, expected)

    with plan.step("reviewed components"):
        for item in record["components"]:
            name, version = item["name"], item["version"]
            if not name or not version or not item["images"]:
                raise ValueError(f"incomplete component: {item}")
            if not set(item["images"]) <= set(images(DISKS[plan.name])):
                raise ValueError(f"{name}: not an image with this source set")
            plan.component(name, version, item["path"], item["images"])

    # An answer needs a reason and must point at material in the archive.
    with plan.step("resolved items"):
        for answer in record["resolved"]:
            if not answer["note"] or not answer["paths"]:
                raise ValueError(f"no note or paths for {answer['items']}")
            for name in answer["paths"]:
                if not plan.has(name):
                    raise ValueError(f"the set has no file at {name}")
            for item in answer["items"]:
                if plan.open.pop(item, None) is None:
                    raise ValueError(f"no such open item: {item}")


def collect(name, inputs, work, local_commit=None):
    """Check all inputs of one set and return everything that was found."""
    plan = Plan(name, work)
    checkout(plan, local_commit)
    for leaf in ("PROVENANCE.md", "REBUILD.md"):
        plan.add(leaf, HERE / name / leaf)
    SETS[name](plan, inputs)
    if name in ("alpine", "kubernetes"):
        go_sources(plan, inputs)
        runtime(plan, inputs)
    review(plan, inputs / "review" / name)

    # Recipients do not get sources.json, so give them the same mapping.
    for component in plan.index():
        if not plan.has(component["path"]):
            plan.problems.append(
                f"{component['name']}: no source at {component['path']}")
    plan.text("records/components.json", encode(plan.index()))
    return plan


def stage(plan, out):
    """Describe an incomplete set for review without writing an archive."""
    draft = out / f"draft-{plan.name}.json"
    draft.write_text(encode({
        "set": plan.name, "commit": plan.commit, "problems": plan.problems,
        "open": plan.open, "components": plan.index(),
        "files": {name: expected for name, (_, expected)
                  in sorted(plan.files.items())},
    }), encoding="utf-8")
    print(f"{draft}: {len(plan.files)} files, {len(plan.problems)} problems, "
          f"{len(plan.open)} open items")


def build(plan, out, work):
    """Write the archive and its index only if nothing is missing."""
    failures = plan.problems + [f"open item {item}: {entry['reason']}"
                                for item, entry in plan.open.items()]
    if failures:
        raise SystemExit("\n".join([*failures, f"incomplete: {plan.name} has "
                                    f"{len(failures)} failures"]))

    # Rename finished files only. The index comes last and marks completion.
    archive, index = work / "archive", work / "index"
    write_archive(plan.files, plan.time, archive)
    index.write_text(encode({
        "set": {"id": plan.name, "sha256": digest(archive),
                "licenses": "LICENSES", "provenance": "PROVENANCE.md",
                "rebuild": "REBUILD.md"},
        "components": plan.index(),
    }), encoding="utf-8")
    archive.replace(out / f"sources-{plan.name}.tar.zst")
    index.replace(out / f"sources-{plan.name}.json")


def main(argv=None):
    """Keep a review of partial inputs separate from a complete archive."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["stage", "build"])
    parser.add_argument("set", choices=list(SETS))
    parser.add_argument("inputs", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--local-commit", metavar="FULL_ID",
                        help="assemble an unpublished development commit")
    args = parser.parse_args(argv)
    inputs, out = args.inputs.resolve(), args.out.resolve()

    # Never replace an archive that may already have been reviewed.
    out.mkdir(parents=True, exist_ok=True)
    if args.action == "build":
        for suffix in ("tar.zst", "json"):
            if (out / f"sources-{args.set}.{suffix}").exists():
                parser.error(f"sources-{args.set}.{suffix} already exists")
    with tempfile.TemporaryDirectory(dir=out) as directory:
        plan = collect(args.set, inputs, Path(directory), args.local_commit)
        if args.action == "stage":
            stage(plan, out)
        else:
            build(plan, out, Path(directory))


if __name__ == "__main__":
    main()
