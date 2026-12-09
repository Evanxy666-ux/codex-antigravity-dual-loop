#!/usr/bin/env bash
set -euo pipefail
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if [[ ! -f "$source_dir/SKILL.md" ]]; then
    source_dir="$source_dir/codex-antigravity-dual-loop"
fi
if (( $# > 1 )); then
    echo "Usage: install.sh [target-skills-directory]" >&2
    exit 2
fi
exec "${PYTHON:-python3}" -B "$source_dir/scripts/install_payload.py" --target "${1:-$HOME/.agents/skills}"
