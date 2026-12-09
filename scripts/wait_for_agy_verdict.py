#!/usr/bin/env python3
"""Zero-token Baidu Netdisk watcher for an executor to block until Antigravity publishes a verdict.

Polls `<bridge_root>/<project>/outbox_agy/` via gentle `ls` intervals (default: 60s on live Netdisk; 0 bytes
downloaded when no new event filename appears) so zero LLM tokens are consumed while waiting for Antigravity's
10-minute cron patrol.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from netdisk_handoff_ctl import (  # noqa: E402
    build_backend,
    resolve_cache_dir,
    sync_and_fold_state,
    validate_project_slug,
)

BASE_VERDICT_STATUSES = {
    "CHANGES_REQUESTED",
    "CANDIDATE_APPROVED",
    "FORMAL_APPROVED",
    "PHASE_APPROVED",
    "FINAL_APPROVED",
    "ENGINEERING_LOOP_APPROVED",
    "BLOCKED_NEEDS_USER",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Poll Netdisk outbox_agy (0 LLM tokens) until Antigravity records a matching verdict."
    )
    parser.add_argument("--project", required=True, help="Project slug under <bridge_root>/<project>/.")
    parser.add_argument("--bridge-root", default=None, help="Dedicated Netdisk bridge root (default: /agent_bridge).")
    parser.add_argument("--lease-id", required=True, help="Active executor fencing lease_id.")
    parser.add_argument("--expected-commit", default="", help="Optional commit/version assertion.")
    parser.add_argument("--expected-manifest", default="", help="Optional 64-hex manifest SHA-256 assertion.")
    parser.add_argument("--timeout-sec", type=int, default=1200, help="Max wait before returning STILL_WAITING (default 1200s).")
    parser.add_argument(
        "--poll-sec",
        "--interval-sec",
        dest="poll_sec",
        type=float,
        default=60.0,
        help="Seconds between Netdisk ls checks (default 60s; gentle on live Netdisk).",
    )
    parser.add_argument("--cache-dir", type=Path, default=None)
    parser.add_argument("--pcs-bin", default=None)
    parser.add_argument("--mock-netdisk-dir", default=None)
    args = parser.parse_args(argv)

    slug = validate_project_slug(args.project)
    backend = build_backend(args)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)

    min_floor = 0.05 if args.mock_netdisk_dir else 15.0
    poll_sec = max(min_floor, float(args.poll_sec))
    deadline = time.monotonic() + max(0.1, float(args.timeout_sec))

    while True:
        state = sync_and_fold_state(backend, slug, cache_dir)
        cfg = state.get("config") or {}
        verdict_statuses = BASE_VERDICT_STATUSES | set(cfg.get("terminal_verdicts") or ["FINAL_APPROVED"])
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
                        "hint": "Another executor session has taken over. Stop immediately without submitting.",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 3

        if status == "BLOCKED_NEEDS_USER":
            print("WAIT_RESULT=BLOCKED_NEEDS_USER")
            print(
                json.dumps(
                    {"blocker": state.get("blocker"), "agy_review": state.get("agy_review")},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 4

        sub = state.get("executor_submission") or state.get("codex_submission") or state.get("dsh_submission") or {}
        review = state.get("agy_review") or {}
        if status in verdict_statuses and review and int(review.get("seq", 0)) > int(sub.get("seq", 0)):
            if (
                review.get("verdict") != status
                or review.get("reviewed_phase") != sub.get("phase") or review.get("reviewed_gate") != sub.get("gate")
                or sub.get("submitted_with_lease_id") != args.lease_id
                or review.get("reviewed_commit_sha") != sub.get("commit_sha")
                or review.get("release_manifest_sha256") != sub.get("release_manifest_sha256")
                or (args.expected_commit and review.get("reviewed_commit_sha") != args.expected_commit)
                or (args.expected_manifest and review.get("release_manifest_sha256") != args.expected_manifest.lower())
            ):
                print("WAIT_RESULT=VERDICT_DOES_NOT_MATCH_SUBMISSION")
                return 2

            print("WAIT_RESULT=VERDICT_RECEIVED")
            print(
                json.dumps(
                    {
                        "project": slug,
                        "audit_profile": state.get("audit_profile", "balanced"),
                        "last_seq": state.get("last_seq"),
                        "phase": state.get("phase"),
                        "gate": state.get("gate"),
                        "status": status,
                        "active_owner": owner,
                        "active_lease_id": active_lease,
                        "rework_round": state.get("rework_round"),
                        "max_rework_rounds": state.get("max_rework_rounds"),
                        "milestones": state.get("milestones"),
                        "agy_review": review,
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
                        "project": slug,
                        "phase": state.get("phase"),
                        "gate": state.get("gate"),
                        "status": status,
                        "active_owner": owner,
                        "updated_at": state.get("updated_at"),
                        "hint": "Antigravity patrol runs every 10 minutes. Re-run wait_for_agy_verdict.py to continue waiting.",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        time.sleep(min(poll_sec, remaining))


if __name__ == "__main__":
    raise SystemExit(main())
