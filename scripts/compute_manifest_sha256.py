#!/usr/bin/env python3
"""Generate a deterministic release manifest JSON and print its 64-hex SHA-256."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".next", ".venv", "venv"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_entries(paths: list[Path], skip_dirs: set[str]) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    seen_real: set[Path] = set()
    for raw in paths:
        target = raw.resolve()
        if not target.exists():
            raise FileNotFoundError(f"Target path not found: {raw}")
        if target.is_file():
            if target not in seen_real:
                seen_real.add(target)
                records.append(
                    {
                        "path": target.name,
                        "size_bytes": target.stat().st_size,
                        "sha256": sha256_file(target),
                    }
                )
        elif target.is_dir():
            root_label = target.name
            for item in sorted(target.rglob("*")):
                rel_parts = item.relative_to(target).parts
                if any(part in skip_dirs for part in rel_parts):
                    continue
                if item.is_file():
                    real = item.resolve()
                    if real in seen_real:
                        continue
                    seen_real.add(real)
                    rel_posix = f"{root_label}/{item.relative_to(target).as_posix()}"
                    records.append(
                        {
                            "path": rel_posix,
                            "size_bytes": item.stat().st_size,
                            "sha256": sha256_file(item),
                        }
                    )
    records.sort(key=lambda r: str(r["path"]))
    return records


def build_manifest(paths: list[Path], *, commit: str = "", label: str = "") -> tuple[bytes, str]:
    entries = collect_entries(paths, DEFAULT_SKIP_DIRS)
    if not entries:
        raise ValueError("No files found in target paths to hash.")
    payload = {
        "schema_version": "1.0",
        "label": label,
        "commit_sha": commit,
        "file_count": len(entries),
        "files": entries,
    }
    manifest_bytes = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    return manifest_bytes, digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compute deterministic manifest JSON and 64-hex release_manifest_sha256."
    )
    parser.add_argument("--paths", nargs="+", type=Path, required=True, help="One or more files or directories.")
    parser.add_argument("--out", type=Path, default=None, help="Optional path to write manifest JSON.")
    parser.add_argument("--commit", default="", help="Optional commit SHA or version label to embed.")
    parser.add_argument("--label", default="", help="Optional human-readable release/artifact label.")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output structured JSON instead of raw hash.")
    args = parser.parse_args(argv)

    manifest_bytes, digest = build_manifest(args.paths, commit=args.commit, label=args.label)
    if args.out is not None:
        out_path = args.out.resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(manifest_bytes)

    if args.as_json:
        print(
            json.dumps(
                {
                    "release_manifest_sha256": digest,
                    "manifest_bytes": len(manifest_bytes),
                    "out": str(args.out.resolve()) if args.out else "",
                    "computed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
