"""Offline, pre-staged release activation for the mock user service."""

import hashlib
import hmac
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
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


def verified_release(root, current, requested):
    if version_numbers(requested) <= version_numbers(current):
        raise ValueError("older release")
    release = root / "releases" / requested
    if not (root / "current").is_symlink():
        raise ValueError("missing installation")
    expected = signature(release, (root / "mock-update.key").read_bytes())
    if (not hmac.compare_digest(expected, (release / "signature").read_text())
            or (release / "WORKER_VERSION").read_text() != requested):
        raise ValueError("unverified release")
    return release


def activate(root, current, requested, heartbeat):
    """Prepare a restart. Keep current pointing to the last working daemon."""
    try:
        release = verified_release(root, current, requested)
    except (ValueError, OSError, TypeError):
        return "REJECTED"
    try:
        self_test(release)
        return "STAGED" if heartbeat() else "FAILED"
    except (OSError, RequestError, subprocess.SubprocessError):
        return "FAILED"


STARTUP_FD = "OVERTIME_STARTUP_FD"
STARTUP_TIMEOUT = 12


def _confirm(worker, fd, hb):
    """Called with the device lock held, before the first possible claim."""
    try:
        with socket.socket(fileno=fd) as channel:
            if (worker.stopping or hb["stop"] or hb.get("update") != worker.version
                    or worker.state.get("pending_update") != worker.version):
                raise SystemExit(1)
            channel.settimeout(STARTUP_TIMEOUT)
            channel.sendall(b"1")
            if channel.recv(1) != b"1":
                raise SystemExit(1)
    except OSError:
        raise SystemExit(1) from None
    worker.on_startup = None
    worker.state.pop("pending_update")
    worker.state["update_status"] = "VERIFIED"
    worker._save()


def _launch(root, release):
    # Run the actual CLI with the same flags, not a simulation of daemon startup.
    command = [sys.executable, "-s", "-E", "-B", "-m", "overtime.worker", *sys.argv[1:]]
    previous = (root / "current").resolve(strict=True)
    parent, child = socket.socketpair()
    with parent, child:
        parent.settimeout(STARTUP_TIMEOUT)
        fd = child.fileno()
        proc = subprocess.Popen(command, cwd=release, pass_fds=(fd,),
                                env={**os.environ, STARTUP_FD: str(fd)})
        child.close()
        stopping = False

        def stop(*_):
            nonlocal stopping
            stopping = True
            proc.terminate()
            parent.close()  # Interrupt a pending startup. Never start the fallback on SIGTERM.

        handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            if parent.recv(1) != b"1":
                raise OSError("no startup heartbeat")
            switch(root, release)
            try:
                parent.sendall(b"1")
            except OSError:
                switch(root, previous)
                raise
            parent.close()
            return proc.wait()
        except OSError:
            if stopping:
                return 0
            raise
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


def startup(worker):
    fd = os.environ.pop(STARTUP_FD, None)
    if fd is not None:
        worker.on_startup = lambda hb: _confirm(worker, int(fd), hb)
        return
    version = worker.state.get("pending_update")
    if not version:
        return
    try:
        release = verified_release(worker.root, worker.version, version)
        return _launch(worker.root, release)
    except (ValueError, OSError, subprocess.SubprocessError):
        # Continue serving on the old release. Back off a broken rollout.
        with worker._locked():
            if worker.state.get("pending_update") == version:
                worker.state.pop("pending_update")
                worker.state.update(update_status="FAILED", version=worker.version,
                                    failed_update=version, update_retry_at=time.time()+300)
                worker._save()
