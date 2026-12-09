#!/usr/bin/env python3
"""Zero-token local watcher for Codex to block until Antigravity writes a matching verdict."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_VERDICT_STATUSES = {
    "CHANGES_REQUESTED",
    "DRILL_APPROVED",
    "CANDIDATE_APPROVED",
    "FORMAL_APPROVED",
    "PHASE_APPROVED",
    "BLOCKED_NEEDS_USER",
}


def read_state_safe(path: Path) -> dict[str, Any]:
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (PermissionError, json.JSONDecodeError) as exc:
            last_err = exc
            time.sleep(0.05 * (attempt + 1))
    raise RuntimeError(f"Failed to read state file {path}: {last_err}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Poll handoff_state.json locally (0 LLM tokens) until Antigravity records a verdict."
    )
    parser.add_argument("--handoff-dir", type=Path, default=None, help="Directory holding handoff_state.json.")
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument("--lease-id", required=True, help="Active Codex fencing lease_id.")
    parser.add_argument("--expected-commit", default="", help="Optional commit SHA assertion.")
    parser.add_argument("--expected-manifest", default="", help="Optional 64-hex manifest SHA-256 assertion.")
    parser.add_argument("--timeout-sec", type=int, default=900)
    parser.add_argument("--poll-sec", "--interval-sec", dest="poll_sec", type=float, default=5.0)
    args = parser.parse_args(argv)

    base_dir = (args.handoff_dir or Path.cwd()).resolve()
    state_file = (args.state_file or (base_dir / "handoff_state.json")).resolve()
    if not state_file.exists():
        print(f"ERROR: State file not found: {state_file}", file=sys.stderr)
        return 2

    deadline = time.monotonic() + max(0.1, float(args.timeout_sec))
    poll_sec = max(0.05, float(args.poll_sec))

    while True:
        state = read_state_safe(state_file)
        cfg = state.get("config") or {}
        verdict_statuses = BASE_VERDICT_STATUSES | set(
            cfg.get("terminal_verdicts") or ["ENGINEERING_LOOP_APPROVED", "FINAL_APPROVED"]
        )
        status = state.get("status")
        owner = state.get("active_owner")
        active_lease = state.get("active_lease_id")

        if active_lease != args.lease_id:
            print("WAIT_RESULT=FENCING_TOKEN_SUPERSEDED")
            print(
                json.dumps(
                    {
                        "supplied_lease_id": args.lease_id,
                        "active_lease_id": active_lease,
                        "active_instance_id": state.get("active_instance_id"),
                        "status": status,
                        "hint": "Another Codex instance has taken over. Stop immediately without editing or submitting.",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 3

        if status == "BLOCKED_NEEDS_USER":
            print("WAIT_RESULT=BLOCKED_NEEDS_USER")
            print(json.dumps({"blocker": state.get("blocker"), "agy_review": state.get("agy_review")}, ensure_ascii=False, indent=2))
            return 4

        if status in verdict_statuses:
            sub = state.get("codex_submission") or {}
            review = state.get("agy_review") or {}
            if (
                not sub.get("commit_sha")
                or not sub.get("release_manifest_sha256")
                or sub.get("submitted_with_lease_id") != args.lease_id
                or review.get("verdict") != status
                or review.get("reviewed_phase") != sub.get("phase")
                or review.get("reviewed_gate") != sub.get("gate")
                or review.get("reviewed_commit_sha") != sub.get("commit_sha")
                or review.get("release_manifest_sha256") != sub.get("release_manifest_sha256")
                or (args.expected_commit and review.get("reviewed_commit_sha") != args.expected_commit)
                or (args.expected_manifest and review.get("release_manifest_sha256") != args.expected_manifest)
            ):
                print("WAIT_RESULT=VERDICT_DOES_NOT_MATCH_SUBMISSION")
                return 2
            print("WAIT_RESULT=VERDICT_RECEIVED")
            print(
                json.dumps(
                    {
                        "state_version": state.get("state_version"),
                        "phase": state.get("phase"),
                        "gate": state.get("gate"),
                        "status": status,
                        "active_owner": owner,
                        "active_lease_id": active_lease,
                        "approved_artifact_lock": state.get("approved_artifact_lock"),
                        "milestones": state.get("milestones"),
                        "rework_round": state.get("rework_round"),
                        "max_rework_rounds": state.get("max_rework_rounds"),
                        "agy_review": state.get("agy_review"),
                        "updated_at": state.get("updated_at"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if owner != "ANTIGRAVITY":
            print("WAIT_RESULT=NO_PENDING_REVIEW")
            return 2

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print("WAIT_RESULT=STILL_WAITING_FOR_ANTIGRAVITY")
            print(
                json.dumps(
                    {
                        "phase": state.get("phase"),
                        "gate": state.get("gate"),
                        "status": status,
                        "active_owner": owner,
                        "updated_at": state.get("updated_at"),
                        "hint": "Antigravity patrol runs every 10 minutes or is still finishing its audit. Re-run wait_for_agy_review.py.",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        time.sleep(min(poll_sec, remaining))


if __name__ == "__main__":
    raise SystemExit(main())
