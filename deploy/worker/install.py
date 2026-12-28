"""Stage trusted local files only. Does not run systemctl, install Docker or access a network."""

import argparse
import os
import secrets
import shutil
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SOURCE))

from overtime.worker import VERSION
from overtime.worker_update import FILES, self_test, signature, switch, version_numbers


def main():
    parser = argparse.ArgumentParser(description="安裝或預備本機合成 Worker")
    parser.add_argument("--stage", help="只預備更新版本，等待中央核准後切換")
    args = parser.parse_args()
    os.umask(0o077)
    home = Path.home()
    root = home / ".local/state/ai-overtime"
    key = root / "mock-update.key"
    releases = root / "releases"
    version = args.stage or VERSION
    version_numbers(version)
    target = releases / version
    if target.exists():
        parser.error("指定版本已存在")
    if args.stage and not key.is_file():
        parser.error("請先安裝")
    if not args.stage and (root / "current").exists():
        parser.error("已安裝，請使用 --stage")
    releases.mkdir(parents=True, exist_ok=True)
    if not key.exists():
        with key.open("xb") as output:
            output.write(secrets.token_bytes(32))
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "release"
        for name in FILES:
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / name, dest)
        (stage / "WORKER_VERSION").write_text(version)
        (stage / "signature").write_text(signature(stage, key.read_bytes()))
        self_test(stage)
        stage.rename(target)
    if not args.stage:
        switch(root, target)
        binary = home / ".local/bin/ai-overtime-worker"
        service = home / ".config/systemd/user/ai-overtime-worker.service"
        for dest in (binary, service):
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(__file__).with_name(dest.name), dest)
        binary.chmod(0o700)
    print(target)


if __name__ == "__main__":
    main()
