#!/usr/bin/env python3
"""Stage and verify a skill update on the destination filesystem."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from handoff_ctl import mailbox_lock

NAME = "codex-antigravity-dual-loop"
REQUIRED = (
    "SKILL.md", "LICENSE", "scripts/handoff_ctl.py", "scripts/wait_for_agy_review.py",
    "scripts/compute_manifest_sha256.py", "scripts/install_payload.py",
    "scripts/test_handoff_ctl.py", "references/prompt-templates.md", "references/lessons-log.md",
)


def is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def copy_payload(source: Path, stage: Path) -> None:
    def ignore(folder: str, names: list[str]) -> set[str]:
        skipped = {n for n in names if n in {".git", ".github", "__pycache__"} or
                   n.endswith((".pyc", ".pyo", ".tmp"))}
        for name in set(names) - skipped:
            if is_link(Path(folder) / name):
                raise ValueError("Linked files are outside the release payload.")
        return skipped

    for name in ("SKILL.md", "LICENSE", "scripts", "references"):
        item = source / name
        if is_link(item):
            raise ValueError(f"Expected a regular payload entry: {name}")
        if name in ("scripts", "references"):
            shutil.copytree(item, stage / name, ignore=ignore)
        else:
            shutil.copy2(item, stage / name)
    if not all((stage / name).is_file() for name in REQUIRED):
        raise ValueError("The staged skill is incomplete.")


def install(source: Path, target: Path, skip_test: bool = False) -> None:
    source, target = source.resolve(), target.expanduser().resolve()
    dest = target / NAME
    if source == dest or source in dest.parents or dest in source.parents:
        raise ValueError("Choose an installation directory separate from the source.")
    target.mkdir(parents=True, exist_ok=True)
    with mailbox_lock(target, f".{NAME}.install.lock"):
        if dest.is_symlink() or (dest.exists() and is_link(dest)):
            raise ValueError("The destination is a link.")
        if dest.exists() and ((dest / ".git").exists() or not (dest / "SKILL.md").is_file()):
            raise ValueError("Use git pull for a clone, or choose an empty skills directory.")
        with tempfile.TemporaryDirectory(prefix=f".{NAME}.staging-", dir=target) as tmp:
            stage = Path(tmp).resolve()
            if stage.parent != target or dest.resolve().parent != target:
                raise ValueError("Unexpected installation path.")
            payload = stage / "payload"
            payload.mkdir()
            copy_payload(source, payload)
            # Keep the previous version outside staging so a failed restore preserves it.
            backup = target / (stage.name + ".previous")
            had_previous = dest.exists()
            if had_previous:
                dest.rename(backup)
            try:
                payload.rename(dest)
                if not skip_test:
                    subprocess.run([sys.executable, "-B", "-m", "unittest", "discover",
                                    "-s", str(dest / "scripts"), "-p", "test_*.py", "-v"], check=True)
            except BaseException:
                if dest.exists():
                    dest.rename(stage / "failed")
                if had_previous:
                    backup.rename(dest)
                raise
            if had_previous:
                if backup.resolve().parent != target:
                    raise ValueError("Unexpected backup path.")
                shutil.rmtree(backup)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--skip-test", action="store_true")
    args = parser.parse_args()
    install(Path(__file__).resolve().parents[1], args.target, args.skip_test)
    print("Skill installed.")


if __name__ == "__main__":
    main()
