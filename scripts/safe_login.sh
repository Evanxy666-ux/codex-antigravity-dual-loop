#!/usr/bin/env bash
set -euo pipefail
client="${1:-${BAIDUPCS_GO_BIN:-BaiduPCS-Go}}"
session_ready() {
    local status
    status="$("$client" who 2>/dev/null)" && [[ "$status" =~ [uU][iI][dD]:[[:space:]]*[1-9][0-9]* ]]
}
if ! command -v "$client" >/dev/null; then echo "BaiduPCS-Go executable not found." >&2; exit 2; fi
if ! session_ready; then
    if [[ ! -t 0 ]]; then echo "Open an interactive terminal to sign in." >&2; exit 2; fi
    "$client" login
    if ! session_ready; then echo "BaiduPCS-Go session is unavailable." >&2; exit 2; fi
fi
echo "BaiduPCS-Go session ready."
