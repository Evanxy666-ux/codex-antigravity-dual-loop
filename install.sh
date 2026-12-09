#!/usr/bin/env bash
set -euo pipefail
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if [[ ! -f "$source_dir/SKILL.md" ]]; then
    source_dir="$source_dir/codex-antigravity-dual-loop"
fi
target=""
dsh_args=()
while (( $# )); do
    case "$1" in
        --dsh)
            dsh_args=(--also-dsh)
            if (( $# > 1 )) && [[ "$2" != -* ]]; then
                dsh_args=(--dsh-target "$2")
                shift
            fi ;;
        --dsh-target)
            if (( $# < 2 )); then echo "Missing DSH target directory" >&2; exit 2; fi
            dsh_args=(--dsh-target "$2")
            shift ;;
        -*) echo "Unknown option: $1" >&2; exit 2 ;;
        *) if [[ -n "$target" ]]; then echo "Only one primary directory is supported" >&2; exit 2; fi
           target="$1" ;;
    esac
    shift
done
exec "${PYTHON:-python3}" -B "$source_dir/scripts/install_payload.py" --target "${target:-$HOME/.agents/skills}" "${dsh_args[@]}"
