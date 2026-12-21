"""Static wheel inspection. Never invoke candidate code or a package manager."""
from email.parser import BytesParser
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from zipfile import ZipFile

from tradeplans.strategy_release import PACKAGES, package_version
from tradeplans_deploy import activation, delivery

LIMIT = delivery.LIMIT
METADATA = {"METADATA", "WHEEL", "RECORD", "entry_points.txt"}
ROOTS = {"tradeplans", "tradeplans_deploy"}


class Refused(ValueError):
    pass


def check(ok, reason):
    if not ok:
        raise Refused(reason)


def validate(tag, filename, digest):
    check(len(tag) <= 48 and tag.isascii() and delivery.TAG.fullmatch(tag)
          and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:\.dev|a|b|rc)[0-9]+", tag), "INVALID_UAT_TAG")
    parts = filename.split("/")
    check(len(parts) == 2 and len(parts[0]) <= 90 and activation.DELIVERY_NAME.fullmatch(parts[0])
          and parts[1] == f"tradeplans-{tag[1:]}-py3-none-any.whl", "INVALID_FILENAME")
    check(delivery.DIGEST.fullmatch(digest), "INVALID_DIGEST")


def paths(names):
    check(0 < len(names) <= 4096, "INVALID_COUNT")
    seen = set()
    for name in names:
        check(isinstance(name, str) and 0 < len(name) <= 220, "INVALID_PATH")
        for part in name.split("/"):
            check(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,119}", part)
                  and not part.endswith(".") and not re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", part.split(".")[0]), "INVALID_PATH")
        check(name.lower() not in seen, "DUPLICATE_PATH")
        seen.add(name.lower())
    return sorted(names)


def manifest(names):
    result = paths(names)
    check(all(n.partition("/")[0] in ROOTS and "/" in n and not n.lower().endswith((".pyc", ".pth"))
              for n in result), "INVALID_MANIFEST")
    return result


def inventory(archive, version):
    entries = archive.infolist()
    names = paths([e.orig_filename for e in entries])
    check(sum(e.file_size for e in entries) <= LIMIT, "SIZE_LIMIT")
    for e in entries:
        check(e.filename == e.orig_filename and not e.is_dir() and not e.flag_bits & 1
              and stat.S_IFMT(e.external_attr >> 16) in (0, stat.S_IFREG)
              and not e.external_attr & 0x400, "UNSAFE_MEMBER")
    prefix = f"tradeplans-{version}.dist-info/"
    metadata = {n[len(prefix):] for n in names if n.startswith(prefix)}
    check(metadata == METADATA, "INVALID_METADATA")
    for key, values in (("METADATA", {"Name": "tradeplans", "Version": version}),
                        ("WHEEL", {"Root-Is-Purelib": "true", "Tag": "py3-none-any"})):
        msg = BytesParser().parsebytes(archive.read(prefix + key))
        check(all(msg.get_all(k) == [v] for k, v in values.items()), "INVALID_METADATA")
    return manifest([n for n in names if not n.startswith(prefix)])


def generate(wheel):
    match = re.fullmatch(r"tradeplans-([0-9.a-z]+)-py3-none-any.whl", Path(wheel).name)
    check(match, "INVALID_FILENAME")
    with ZipFile(wheel) as archive:
        return inventory(archive, match[1])


def copy_verified(source, dest, digest):
    delivery.safe_path(source)
    check(source.is_file() and source.stat().st_size <= LIMIT, "INVALID_SOURCE")
    with source.open("rb") as src, dest.open("xb") as dst:
        info = os.fstat(src.fileno())
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "INVALID_SOURCE")
        if os.name == "nt":
            import msvcrt
            import ctypes
            from ctypes import wintypes
            get_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
            get_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
            get_path.restype = wintypes.DWORD
            buffer = ctypes.create_unicode_buffer(32768)
            size = get_path(msvcrt.get_osfhandle(src.fileno()), buffer, len(buffer), 0)
            check(0 < size < len(buffer), "UNSAFE_SOURCE")
            actual = buffer.value
            check(actual == "\\\\?\\" + str(source), "UNSAFE_SOURCE")
        remaining = LIMIT
        while chunk := src.read(65536):
            remaining -= len(chunk)
            check(remaining >= 0, "SIZE_LIMIT")
            dst.write(chunk)
    check(delivery.sha256(dest) == digest, "DIGEST_MISMATCH")


def fingerprint(packages):
    # Include metadata, dependencies and bytecode. Installed trees must be read-only to workers.
    h = sha256()
    def fail(error):
        raise error
    for directory, dirs, files in os.walk(packages, onerror=fail):
        dirs.sort()
        for item in dirs + sorted(files):
            path = Path(directory) / item
            info = path.lstat()
            check(not getattr(info, "st_file_attributes", 0) & 0x400
                  and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)), "UNSAFE_TREE")
            h.update(path.relative_to(packages).as_posix().encode() + b"\0")
            if stat.S_ISREG(info.st_mode):
                h.update(delivery.sha256(path).encode())
    return h.hexdigest()


def install(home, private, request, active):
    version = request["tag"][1:]
    validate(request["tag"], request["filename"], request["digest"])
    expected = manifest(json.loads(request["manifest"]))
    with tempfile.TemporaryDirectory(dir=private, prefix="quarantine-") as scratch:
        return _install(home, Path(scratch), request, active, version, expected)


def _install(home, quarantine, request, active, version, expected):
    wheel = quarantine / "artifact.whl"
    copy_verified(home / "incoming" / request["filename"], wheel, request["digest"])
    with ZipFile(wheel) as archive:
        check(inventory(archive, version) == expected, "MANIFEST_MISMATCH")
        unpacked = quarantine / "unpacked"
        for entry in archive.infolist():
            path = unpacked / entry.filename
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as src, path.open("xb") as dst:
                shutil.copyfileobj(src, dst)
    check(activation.schema_version(unpacked) == activation.schema_version(active), "SCHEMA_MISMATCH")
    # Worker bootstrap uses base Python -I -S with this site-packages tree.
    # Keep dependencies local and fixed. Never consume runner-supplied locks.
    baseline = delivery.safe_path(home / "releases" / "baseline" / PACKAGES)
    target = home / "releases" / request["target"] / PACKAGES
    def ignore(directory, names):
        return [n for n in names if n == "__pycache__" or (Path(directory) == baseline
                and (n in ROOTS or re.fullmatch(r"tradeplans-.*\.dist-info", n)))]
    fingerprint(baseline)
    check(not target.parents[2].exists(), "CANDIDATE_EXISTS")
    shutil.copytree(baseline, target, ignore=ignore)
    for child in unpacked.iterdir():
        shutil.copytree(child, target / child.name)
    check(package_version(target) == version, "VERSION_MISMATCH")
    return fingerprint(target)
