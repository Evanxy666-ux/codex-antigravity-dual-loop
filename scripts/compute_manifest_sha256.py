#!/usr/bin/env python3
"""Generate a deterministic deliverable manifest JSON (with byte size, MD5, and SHA-256) and print its 64-hex SHA-256.

Recording both MD5 and SHA-256 allows full local SHA-256 verification (in `balanced` profile) as well as
zero-download remote metadata verification via `BaiduPCS-Go meta` (in `light-controller` profile).
"""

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

DEFAULT_SKIP_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    ".next",
    ".venv",
    "venv",
    ".ipynb_checkpoints",
    "scratch",
}


def hash_file_dual(path: Path) -> tuple[str, str]:
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            md5.update(chunk)
            sha256.update(chunk)
    return md5.hexdigest(), sha256.hexdigest()


def sha256_file(path: Path) -> str:
    """Compatibility helper used by local-engine callers."""
    return hash_file_dual(path)[1]


def collect_entries(paths: list[Path], skip_dirs: set[str], exclude_file: Path | None = None) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    seen_real: set[Path] = set()
    excl_real = exclude_file.resolve() if exclude_file else None
    for raw in paths:
        target = raw.resolve()
        if not target.exists():
            raise FileNotFoundError(f"Target path not found: {raw}")
        if target.is_file():
            if excl_real and target == excl_real:
                continue
            if target not in seen_real:
                seen_real.add(target)
                md5_hex, sha256_hex = hash_file_dual(target)
                records.append(
                    {
                        "path": target.name,
                        "size_bytes": target.stat().st_size,
                        "md5": md5_hex,
                        "sha256": sha256_hex,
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
                    if (excl_real and real == excl_real) or real in seen_real:
                        continue
                    seen_real.add(real)
                    rel_posix = f"{root_label}/{item.relative_to(target).as_posix()}"
                    md5_hex, sha256_hex = hash_file_dual(item)
                    records.append(
                        {
                            "path": rel_posix,
                            "size_bytes": item.stat().st_size,
                            "md5": md5_hex,
                            "sha256": sha256_hex,
                        }
                    )
    records.sort(key=lambda r: str(r["path"]))
    return records


def build_manifest(
    paths: list[Path], *, commit: str = "", label: str = "", exclude_file: Path | None = None
) -> tuple[bytes, str]:
    entries = collect_entries(paths, DEFAULT_SKIP_DIRS, exclude_file=exclude_file)
    if not entries:
        raise ValueError("No files found in target paths to hash.")
    payload = {
        "schema_version": "1.1",
        "label": label,
        "commit_sha": commit,
        "file_count": len(entries),
        "total_size_bytes": sum(int(r["size_bytes"]) for r in entries),
        "files": entries,
    }
    manifest_bytes = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    return manifest_bytes, digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compute deterministic manifest JSON (size + MD5 + SHA-256) and 64-hex release_manifest_sha256."
    )
    parser.add_argument("--paths", nargs="+", type=Path, required=True, help="One or more files or directories.")
    parser.add_argument("--out", type=Path, default=None, help="Optional path to write manifest JSON.")
    parser.add_argument("--commit", default="", help="Optional commit SHA or version label to embed.")
    parser.add_argument("--label", default="", help="Optional human-readable release/artifact label.")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output structured JSON instead of raw hash.")
    args = parser.parse_args(argv)

    manifest_bytes, digest = build_manifest(args.paths, commit=args.commit, label=args.label, exclude_file=args.out)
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
