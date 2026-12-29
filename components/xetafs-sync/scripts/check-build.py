#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check a matched native kernel module set or observation protocol vectors."""

import argparse
from pathlib import Path
import struct

# ELF machine number of each supported CPU.
MACHINE = {"aarch64": 183, "x86_64": 62}
# Text that ends every signed kernel module.
SIGNATURE = b"~Module signature appended~\n"
# Exports that the Direct source adds to the stock fuse module.
DIRECT_EXPORTS = {
    "fuse_direct_" + name
    for name in (
        "canonical_equal", "conn_new", "fill_super", "mount_equal",
        "mount_is_base", "mount_new", "mount_set_base", "policy",
        "wait_files",
    )
}
# Loaded sections that show the x86_64 protections.
X86_SECTIONS = {".orc_unwind", ".return_sites"}
# Largest accepted input file.
MAX_FILE = 64 << 20


class Refused(Exception):
    """Name the first rule that an input breaks."""


def need(condition, reason):
    """Refuse an input unless a rule holds."""
    if not condition:
        raise Refused(reason)


def read(path):
    """Read one bounded regular file without following a final link."""
    path = Path(path)
    need(path.is_file() and not path.is_symlink(), f"not a file: {path.name}")
    need(path.stat().st_size <= MAX_FILE, f"file too large: {path.name}")
    return path.read_bytes()


def text_at(table, offset):
    """Read one zero-terminated ASCII string from an ELF string table."""
    end = table.find(b"\0", offset)
    need(0 <= offset < len(table) and end >= 0, "bad ELF string")
    return table[offset:end].decode("ascii")


def symbols(data):
    """Parse a Module.symvers file: name -> (CRC, owner, class, namespace)."""
    result = {}
    for line in data.decode("ascii").splitlines():
        crc, name, owner, scope, *space = line.split("\t")
        need(name not in result and len(space) <= 1, "bad symbol table")
        result[name] = (int(crc, 16), owner, scope, "".join(space))
    return result


def elf(raw, cpu):
    """Return sections, loaded section names and undefined symbols."""
    need(raw[:7] == b"\x7fELF\x02\x01\x01" and len(raw) >= 64, "not ELF64")
    need(struct.unpack_from("<HH", raw, 16) == (1, MACHINE[cpu]),
         "module is for another CPU")
    table = struct.unpack_from("<Q", raw, 40)[0]
    step, count, names = struct.unpack_from("<HHH", raw, 58)
    need(step == 64 and 0 < names < count <= 8192
         and table + count * 64 <= len(raw), "bad ELF table")
    rows = list(struct.iter_unpack("<IIQQQQIIQQ",
                                   raw[table:table + count * 64]))

    def body(row):
        """Return section bytes, treating a section without data as empty."""
        if row[1] == 8:
            return b""
        need(row[4] + row[5] <= len(raw), "bad ELF section")
        return raw[row[4]:row[4] + row[5]]

    sections, loaded = {}, set()
    for row in rows[1:]:
        name = text_at(body(rows[names]), row[0])
        need(name not in sections, "repeated ELF section")
        sections[name] = body(row)
        if row[2] & 2:
            loaded.add(name)
    need({".symtab", ".strtab"} <= set(sections)
         and len(sections[".symtab"]) % 24 == 0, "bad ELF symbols")
    undefined = {
        text_at(sections[".strtab"], row[0])
        for row in struct.iter_unpack("<IBBHQQ", sections[".symtab"])
        if row[0] and row[3] == 0
    }
    return sections, loaded, undefined


def check_module(raw, cpu, name, spec, table):
    """Match identity, import CRCs and loaded protections of one module."""
    need(not raw.endswith(SIGNATURE), f"{name}: signature state")
    sections, loaded, undefined = elf(raw, cpu)
    info = {}
    for row in sections.get(".modinfo", b"").split(b"\0"):
        if row:
            key, _, value = row.decode("ascii").partition("=")
            info.setdefault(key, []).append(value)

    # Values are compared untrimmed. The x86_64 vermagic ends in a space.
    for key, wanted in (("name", [name]), ("license", spec["license"]),
                        ("depends", spec["depends"]),
                        ("vermagic", [spec["vermagic"]])):
        need(info.get(key) == wanted, f"{name}: {key} differs")

    # Each 64-byte version record names one import and its CRC.
    versions = sections.get("__versions", b"")
    need(versions and len(versions) % 64 == 0, f"{name}: bad versions")
    imports = set()
    for crc, key in struct.iter_unpack("<Q56s", versions):
        symbol = key.rstrip(b"\0").decode("ascii")
        need(symbol in table and symbol not in imports
             and table[symbol][0] == crc, f"{name}: import {symbol}")
        imports.add(symbol)
    need(imports == undefined | {"module_layout"}, f"{name}: import list")
    owners = {table[symbol][1] for symbol in imports}
    allowed = {"vmlinux"} | ({"fs/fuse/fuse"} if spec["depends"] == ["fuse"] else set())
    need(owners <= allowed, f"{name}: import owner")
    need(sections.get(".BTF"), f"{name}: no BTF")
    if cpu == "x86_64":
        need(X86_SECTIONS <= loaded and info.get("retpoline") == ["Y"],
             f"{name}: x86_64 protection missing")
    return sections



def check_payload(cpu, release, folder):
    """Verify each stripped module against the same kernel and FUSE exports."""
    need(read(folder / "kernel.release") == (release + "\n").encode(),
         "wrong kernel release")
    table = symbols(read(folder / "Module.symvers"))
    exports = {key: row for key, row in table.items()
               if row[1] == "fs/fuse/fuse"}
    need(all(key in exports and exports[key][2:] == ("EXPORT_SYMBOL_GPL", "")
             for key in DIRECT_EXPORTS), "missing Direct exports")
    magic = release + " SMP preempt mod_unload modversions "
    if cpu == "aarch64":
        magic += "aarch64"

    # Match import CRCs to the final symbol table, including both FUSE peers.
    for name in ("fuse", "cuse", "virtiofs", "xetafs"):
        spec = {"license": ["GPL v2" if name == "xetafs" else "GPL"],
                "depends": ["fuse" if name in ("cuse", "virtiofs") else ""],
                "vermagic": magic}
        sections = check_module(read(folder / (name + ".ko")), cpu, name,
                                spec, table)
        if name == "fuse":
            crcs = [struct.pack("<I", exports[key][0]) for key in sorted(exports)]
            need(sections.get("__kcrctab") == b"".join(crcs),
                 "fuse.ko exports differ from Module.symvers")
        else:
            need("__kcrctab" not in sections, f"{name}: unexpected exports")
    return f"verified {release} on {cpu}"


def decode_stream(raw):
    """Decode a whole port 5012 stream into records, or refuse all of it."""
    records = []
    while raw:
        need(len(raw) >= 4, "truncated length")
        size = struct.unpack_from("<I", raw)[0]
        need(4 <= size <= 65532, "body length")
        body, raw = raw[4:4 + size], raw[4 + size:]
        need(len(body) == size, "truncated body")
        count, rest = struct.unpack_from("<I", body)[0], body[4:]
        need(count <= len(rest) // 36, "record count")
        for _ in range(count):
            need(len(rest) >= 36, "truncated record")
            *ids, flags, zero, length = struct.unpack_from("<4QBBH", rest)
            name, rest = rest[36:36 + length], rest[36 + length:]
            need(len(name) == length and zero == 0, "record")
            if flags == 0x80:
                need(not any(ids) and not name, "loss record")
            else:
                need(flags <= 3 and 1 <= length <= 255
                     and name not in (b".", b"..")
                     and b"/" not in name and b"\0" not in name, "name record")
            records.append((ids, 4 if flags == 0x80 else flags, name))
        need(not rest, "trailing bytes")
    return records


def encode_local(records):
    """Encode records as the local observation command, version 1."""
    names = b"".join(name for _, _, name in records)
    need(len(records) <= 1820
         and 16 + 40 * len(records) + len(names) <= 73728, "local size")
    result, offset = struct.pack("<4I", 1, len(records), len(names), 0), 0
    for ids, state, name in records:
        result += struct.pack("<4QIHBB", *ids, offset, len(name), state, 0)
        offset += len(name)
    return result + names


def check_vectors(text):
    """Check every byte vector against this independent implementation."""
    cases = []
    for line in text.splitlines():
        words = line.split()
        if not words or line.startswith("#"):
            continue
        if words[0] in ("accept", "reject"):
            need(len(words) == 2, "case line")
            cases.append((words[0], words[1], {"wire": b"", "local": b""}))
        else:
            need(cases and words[0] in ("wire", "local"), "vector line")
            cases[-1][2][words[0]] += bytes.fromhex("".join(words[1:]))
    need(len({name for _, name, _ in cases}) == len(cases) > 0, "case names")
    for kind, name, data in cases:
        need(data["wire"] and bool(data["local"]) == (kind == "accept"),
             f"vector fields: {name}")
        try:
            local = encode_local(decode_stream(data["wire"]))
        except Refused:
            local = b""
        need(local == data["local"], f"vector differs: {name}")
    return f"{len(cases)} vectors match"


def fake_elf(cpu, sections, undefined, tail=b""):
    """Build the smallest relocatable ELF file that the checks can read."""
    strings, table = b"\0", bytes(24)
    for name in undefined:
        table += struct.pack("<IBBHQQ", len(strings), 16, 0, 0, 0, 0)
        strings += name.encode() + b"\0"
    rows = [(name, 1, 2, data) for name, data in sections.items()]
    rows += [(".symtab", 2, 0, table), (".strtab", 3, 0, strings)]
    labels, offsets = b"\0", []
    for name in [row[0] for row in rows] + [".shstrtab"]:
        offsets.append(len(labels))
        labels += name.encode() + b"\0"
    rows.append((".shstrtab", 3, 0, labels))
    data, headers = b"", bytes(64)
    for offset, (_, kind, flags, body) in zip(offsets, rows):
        headers += struct.pack("<IIQQQQIIQQ", offset, kind, flags, 0,
                               64 + len(data), len(body), 0, 0, 1, 0)
        data += body
    start = b"\x7fELF\x02\x01\x01" + bytes(9) + struct.pack(
        "<HHIQQQIHHHHHH", 1, MACHINE[cpu], 1, 0, 0, 64 + len(data), 0, 64, 0,
        0, 64, len(rows) + 1, len(rows))
    return start + data + headers + tail


def fake_module(cpu, name, spec, imports, extra=None, /, **changes):
    """Build a synthetic module with valid metadata unless told otherwise.

    The fixed parameters are positional, so that changes may replace any
    metadata key, including the name.
    """
    values = {"name": name, "license": spec["license"][0],
              "depends": spec["depends"][0], "vermagic": spec["vermagic"],
              "retpoline": "Y"} | changes
    sections = {
        ".modinfo": b"".join(f"{key}={value}".encode() + b"\0"
                             for key, value in values.items()),
        "__versions": b"".join(struct.pack("<Q56s", crc, key.encode())
                               for key, crc in imports.items()),
        ".BTF": b"btf", ".orc_unwind": b"x", ".return_sites": b"x",
    } | (extra or {})
    return fake_elf(cpu, sections, set(imports) - {"module_layout"})



def self_test():
    """Exercise identity, version and protection gates without a compiler."""
    for cpu in MACHINE:
        spec = {"license": ["GPL"], "depends": ["fuse"], "vermagic": "R "}
        table = {"module_layout": (1, "vmlinux"), "peer": (2, "fs/fuse/fuse")}
        imports = {"module_layout": 1, "peer": 2}

        def verify(raw):
            """Check a small module against fixed, independent expectations."""
            check_module(raw, cpu, "virtiofs", spec, table)

        args = (cpu, "virtiofs", spec, imports)
        verify(fake_module(*args))
        for bad in (fake_module(*args, vermagic="other"),
                    fake_module(*args, depends=""),
                    fake_module(*args, {".BTF": b""}),
                    fake_module(*args[:-1], imports | {"peer": 3}),
                    fake_module(*args) + SIGNATURE):
            try:
                verify(bad)
            except Refused:
                continue
            raise Refused("accepted malformed fixture")
    return "module checks passed"


def main():
    """Check one payload or run the offline fixtures."""
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True, dest="action")
    build = actions.add_parser("build")
    build.add_argument("cpu", choices=MACHINE)
    build.add_argument("release")
    build.add_argument("folder", type=Path)
    actions.add_parser("self-test")
    actions.add_parser("vectors").add_argument("path", type=Path)
    args = parser.parse_args()
    if args.action == "build":
        print(check_payload(args.cpu, args.release, args.folder))
    elif args.action == "vectors":
        print(check_vectors(read(args.path).decode("ascii")))
    else:
        print(self_test())


if __name__ == "__main__":
    main()
