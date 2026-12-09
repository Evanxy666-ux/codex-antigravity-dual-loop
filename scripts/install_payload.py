#!/usr/bin/env python3
"""Stage, activate and test skill updates on each destination filesystem."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from pathlib import Path
import os
import shutil
import stat
import subprocess
import sys
import tempfile

from handoff_ctl import mailbox_lock

NAME = "codex-antigravity-dual-loop"
REQUIRED = (
    "SKILL.md", "LICENSE", "scripts/handoff_ctl.py", "scripts/wait_for_agy_review.py",
    "scripts/netdisk_handoff_ctl.py", "scripts/wait_for_agy_verdict.py",
    "scripts/compute_manifest_sha256.py", "scripts/install_payload.py",
    "scripts/safe_login.ps1", "scripts/safe_login.sh",
    "scripts/test_handoff_ctl.py", "scripts/test_netdisk_handoff_ctl.py",
    "references/prompt-templates.md", "references/lessons-log.md",
)


def is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def copy_payload(source: Path, stage: Path) -> None:
    for name in REQUIRED:
        original, target = source / name, stage / name
        if not original.is_file() or is_link(original) or is_link(original.parent):
            raise ValueError(f"Missing or linked payload entry: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target)
        if os.name != "nt" and original.suffix in (".py", ".sh"):
            target.chmod(0o755)


def install(source: Path, target: Path, skip_test: bool = False, dsh_target: Path | None = None) -> None:
    source = source.resolve()
    roots = list(dict.fromkeys(path.expanduser().resolve() for path in (target, dsh_target) if path is not None))
    for root in roots:
        dest = root / NAME
        if (source == dest or source in dest.parents or dest in source.parents or
                any(dest == other or dest in other.parents for other in roots)):
            raise ValueError("Choose independent installation directories, separate from the source.")

    with ExitStack() as stack:
        for root in sorted(roots):
            root.mkdir(parents=True, exist_ok=True)
            stack.enter_context(mailbox_lock(root, f".{NAME}.install.lock"))
        stages = []
        for root in roots:
            dest = root / NAME
            if dest.is_symlink() or (dest.exists() and is_link(dest)):
                raise ValueError("The destination is a link.")
            if dest.exists() and ((dest / ".git").exists() or not (dest / "SKILL.md").is_file()):
                raise ValueError("Use git pull for a clone, or choose an empty skills directory.")
            stage = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=f".{NAME}.staging-", dir=root))).resolve()
            if stage.parent != root or dest.resolve().parent != root:
                raise ValueError("Unexpected installation path.")
            payload = stage / "payload"
            payload.mkdir()
            copy_payload(source, payload)
            # The backup survives cleanup if the OS cannot restore it.
            stages.append((dest, payload, root / (stage.name + ".previous")))

        activated = []
        try:
            for dest, payload, backup in stages:
                if dest.exists():
                    dest.rename(backup)
                activated.append((dest, payload, backup))
                payload.rename(dest)
                if not skip_test:
                    subprocess.run([sys.executable, "-B", "-m", "unittest", "discover",
                                    "-s", str(dest / "scripts"), "-p", "test_*.py", "-v"], check=True)
        except BaseException:
            for dest, payload, backup in reversed(activated):
                if dest.exists():
                    dest.rename(payload.parent / "failed")
                if backup.exists():
                    backup.rename(dest)
            raise
        for dest, _, backup in activated:
            if backup.exists() and backup.resolve().parent == dest.parent:
                shutil.rmtree(backup)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--skip-test", action="store_true")
    parser.add_argument("--also-dsh", action="store_true")
    parser.add_argument("--dsh-target", type=Path)
    args = parser.parse_args()
    second = args.dsh_target or (Path.home() / ".dsh" / "skills" if args.also_dsh else None)
    install(Path(__file__).resolve().parents[1], args.target, args.skip_test, second)
    print("Skill installed.")


if __name__ == "__main__":
    main()
