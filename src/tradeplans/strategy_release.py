"""Stable strategy-worker selector and read-only version metadata (no broker I/O)."""
from hashlib import sha256
from importlib.metadata import distributions
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from tradeplans.locks import file_lock, lock_path

POINTER_ENV = "TRADEPLANS_STRATEGY_CURRENT"
RELEASE_NAME = r"(?:baseline|release-[1-9][0-9]*-run-[1-9][0-9]*-attempt-[1-9][0-9]*)"
PACKAGES = Path("venv/Lib/site-packages")
# SCM runs the base interpreter, not the Windows venv launcher. Read the
# selector once before loading ANY candidate code or .pth files.
BOOTSTRAP = (
    "import pathlib,re,runpy,site,sys;"
    "p=pathlib.Path(sys.argv.pop(1));n=p.read_text(encoding='ascii').strip();"
    f"re.fullmatch({RELEASE_NAME!r},n) or sys.exit('Invalid strategy release');"
    "q=p.parent/n/'venv'/'Lib'/'site-packages';"
    "(q.is_dir() and q.resolve(strict=True)==q) or sys.exit('Invalid strategy packages');"
    "site.addsitedir(str(q));runpy.run_module('tradeplans.service_host',run_name='__main__')"
)


def configured_pointer():
    value = os.environ.get(POINTER_ENV)
    if value is None:
        return None
    p = Path(value)
    if not p.is_absolute() or p.name != "current" or ".." in p.parts:
        raise ValueError("Expected absolute strategy release current selector")
    return p


def current_packages(pointer):
    pointer = Path(pointer)
    if (not pointer.is_absolute() or pointer.name != "current" or not pointer.is_file()
            or pointer.resolve(strict=True) != pointer):
        raise ValueError("Invalid strategy release current selector")
    name = pointer.read_text(encoding="ascii").strip()
    if not re.fullmatch(RELEASE_NAME, name):
        raise ValueError("Invalid strategy release name")
    packages = pointer.parent / name / PACKAGES
    if not packages.is_dir() or packages.resolve(strict=True) != packages:
        raise ValueError("Invalid strategy release packages")
    return packages


def package_version(packages):
    values = [d.version for d in distributions(path=[str(packages)])
              if d.metadata.get("Name", "").lower() == "tradeplans"]
    if len(values) != 1:
        raise ValueError("Expected exactly one installed TradePlans distribution")
    return values[0]


def image_prefix(base_python, pointer, name):
    return subprocess.list2cmdline([str(base_python), "-I", "-S", "-c", BOOTSTRAP, str(pointer), name])


def matches_image(image, pointer, name, base_python=None):
    # The suffix contains only the existing encoded service settings and an
    # optional operator SID. No arbitrary executable or script is accepted.
    args = subprocess.list2cmdline(["-I", "-S", "-c", BOOTSTRAP, str(pointer), name])
    if base_python is not None:
        prefix = image_prefix(base_python, pointer, name) + " "
        tail = image[len(prefix):] if image.startswith(prefix) else ""
    else:
        _, found, tail = image.partition(" " + args + " ")
        if not found:
            return False
    return bool(re.fullmatch(r"[A-Za-z0-9_=-]+(?: S-1-[0-9-]+)?", tail))


def pool_prefix(db):
    db = Path(db).resolve()
    return "tradeplans-" + sha256(os.path.normcase(str(db)).encode()).hexdigest()[:24] + "-"


def pool_lock(db, timeout=10):
    db = Path(db).resolve()
    return file_lock(lock_path(db.parent / ".locks", "pool", pool_prefix(db)), timeout=timeout)


def atomic_text(path, text):
    # No junction removal/creation gap. All callers use an ACL-protected parent.
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent,
                                     prefix=".switch-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def select_release(pointer, candidate):
    pointer, candidate = Path(pointer), Path(candidate)
    if candidate.parent != pointer.parent or not re.fullmatch(RELEASE_NAME, candidate.name):
        raise ValueError("Candidate must be a direct child of the release root")
    packages = candidate / PACKAGES
    if not packages.is_dir() or packages.resolve(strict=True) != packages:
        raise ValueError("Invalid candidate packages")
    # Read and validate the old selector before attempting replacement.
    current_packages(pointer)
    atomic_text(pointer, candidate.name + "\n")


def worker_report(db, name, pid, started, version):
    directory = Path(db).parent / ".worker-versions"
    if not re.fullmatch(re.escape(pool_prefix(db)) + r"[0-9]{4}", name):
        raise ValueError("Invalid strategy service name")
    directory.mkdir(exist_ok=True)
    atomic_text(directory / (name + ".json"), json.dumps({"pid": pid, "started": started,
                                                         "version": version}))


def reported_version(db, name, pid, started):
    if not pid or not started or not re.fullmatch(re.escape(pool_prefix(db)) + r"[0-9]{4}", name):
        return None
    try:
        data = json.loads((Path(db).parent / ".worker-versions" / (name + ".json")).read_text(encoding="ascii"))
        if data["pid"] == pid and data["started"] == started and isinstance(data["version"], str):
            return data["version"]
    except (ValueError, OSError, KeyError, TypeError):
        pass
    return None
