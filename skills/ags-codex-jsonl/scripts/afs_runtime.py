"""Install verified programs for a private HOME or a fresh AGS sandbox."""

import base64
import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal, get_args

Component = Literal["native", "managed"]
NATIVE: Component = "native"
MANAGED: Component = "managed"
COMPONENTS = get_args(Component)
SHARED = "shared_runtime"
STAGING = "runtime_staging"
STAGED = "runtime_staged"
GOST_BINARY = "gost"

VERSION = "0.174.0"
ARCHIVE_BYTES = 152999284
BLOCK = 4 * 1024 * 1024
URL = f"https://registry.npmjs.org/@openai/codex/-/codex-{VERSION}-linux-x64.tgz"
INTEGRITY = "QLkH+KleMFfkEZpVojdhbJkjSKpVi01CHu43KM8aeQ/prbp+6q1184cs061kFRdpSVI94xnKG85+iVfXAj0L8Q=="


def download(path):
    # Npm accepts byte ranges. A slow range should not discard earlier transfers.
    def part(start):
        dest = path.with_name("range-" + str(start))
        end = min(start + BLOCK, ARCHIVE_BYTES) - 1
        size = end - start + 1
        result = subprocess.run(
            [
                "curl",
                "-fsSL",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--max-time",
                "180",
                "--retry",
                "2",
                "--max-filesize",
                str(size),
                "--range",
                f"{start}-{end}",
                URL,
            ],
            check=True,
            capture_output=True,
            timeout=570,
        )
        if len(result.stdout) != size:
            raise ValueError("Incomplete package range")
        dest.write_bytes(result.stdout)
        return dest

    with path.open("wb") as stream, ThreadPoolExecutor(max_workers=8) as pool:
        for block in pool.map(part, range(0, ARCHIVE_BYTES, BLOCK)):
            stream.write(block.read_bytes())
            block.unlink()


def install(root):
    path = root / "linux.tgz"
    download(path)
    digest = hashlib.sha512()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.digest() != base64.b64decode(INTEGRITY):
        raise ValueError("Unexpected CLI package")
    prefix = "package/vendor/x86_64-unknown-linux-musl/"
    with tarfile.open(path, "r:gz") as archive:
        for entry in archive:
            if not entry.isfile() or not entry.name.startswith(prefix):
                continue
            dest = root / entry.name[len(prefix) :]
            if root not in dest.resolve().parents:
                raise ValueError("Unsafe member")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(entry) as source, dest.open("xb") as stream:
                shutil.copyfileobj(source, stream)
            dest.chmod(0o700 if entry.mode & 0o111 else 0o600)
    path.unlink()
    return verify_cli(root)


def verify_cli(root):
    cli = root / "bin/codex"
    if not cli.exists():
        cli = root / "codex/codex"
    with tempfile.TemporaryDirectory() as probe:
        version = subprocess.check_output(
            [str(cli), "--version"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=15,
            env={"PATH": os.environ["PATH"], "HOME": probe, "CODEX_HOME": probe},
        )
    if version.strip() != "codex-cli " + VERSION:
        raise ValueError("Unexpected CLI version")
    return cli


def prepare_cli(task, home, audit):
    shared = task.get(SHARED, {})
    if NATIVE in shared:
        return verify_cli(Path(shared[NATIVE]))
    staging = task.get(STAGING, {})
    if NATIVE not in staging:
        folder = home / NATIVE
        folder.mkdir(mode=0o700)
        return install(folder)
    cli = install(Path(staging[NATIVE]))
    audit.setdefault(STAGED, []).append(NATIVE)
    return cli


def stage_managed(task, client, audit):
    staging = task.get(STAGING, {})
    if MANAGED not in staging:
        return
    # Only copy the two programs from the verified release, never its
    # configuration, device identity, credentials or daemon state.
    release = client.resolve(strict=True).parent
    for name in (client.name, GOST_BINARY):
        target = Path(staging[MANAGED]) / name
        shutil.copyfile(release / name, target)
        target.chmod(0o500)
    audit.setdefault(STAGED, []).append(MANAGED)
