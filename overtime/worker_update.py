"""Offline, pre-staged release activation for the mock user service."""

import hashlib
import hmac
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from .client import RequestError

FILES = (
    "overtime/__init__.py", "overtime/worker.py", "overtime/client.py",
    "overtime/local_mock.py", "overtime/worker_update.py", "overtime/runner.py",
    "fixtures/baseline.py", "fixtures/optimized.py", "fixtures/revised.py", "fixtures/broken.py",
)


def version_numbers(value):
    if not isinstance(value, str) or not re.fullmatch(r"1\.\d{1,4}\.\d{1,4}", value):
        raise ValueError("incompatible release")
    return tuple(map(int, value.split(".")))


def signature(release, key):
    if release.is_symlink() or release.parent.is_symlink() or len(key) != 32:
        raise ValueError("unexpected release layout")
    paths = set()
    for path in release.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("unexpected file type")
        if path.is_file():
            paths.add(str(path.relative_to(release)))
    files = set(FILES) | {"WORKER_VERSION"}
    if paths - {"signature"} != files:
        raise ValueError("unexpected files")
    mac = hmac.new(key, b"mock-worker-api-v1", "sha256")
    for name in sorted(files):
        mac.update(hashlib.sha256((release / name).read_bytes()).digest())
    return mac.hexdigest()


def self_test(release):
    command = [sys.executable, "-s", "-E", "-B", "-m", "overtime.worker", "self-test"]
    subprocess.run(command, cwd=release, check=True, timeout=15, stdin=subprocess.DEVNULL,
                   env={"HOME": "/nonexistent", "PATH": "/usr/bin:/bin"},
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def switch(root, release):
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        link = Path(tmp) / "current"
        link.symlink_to(release)
        os.replace(link, root / "current")


def activate(root, current, requested, heartbeat):
    try:
        if version_numbers(requested) <= version_numbers(current):
            return "REJECTED"
        release = root / "releases" / requested
        if not (root / "current").is_symlink():
            return "REJECTED"
        expected = signature(release, (root / "mock-update.key").read_bytes())
        if (not hmac.compare_digest(expected, (release / "signature").read_text())
                or (release / "WORKER_VERSION").read_text() != requested):
            return "REJECTED"
    except (ValueError, OSError, TypeError):
        return "REJECTED"
    try:
        # The previous release stays active unless both checks succeed.
        self_test(release)
        if not heartbeat():
            return "FAILED"
        switch(root, release)
        return "VERIFIED"
    except (OSError, RequestError, subprocess.SubprocessError):
        return "FAILED"
