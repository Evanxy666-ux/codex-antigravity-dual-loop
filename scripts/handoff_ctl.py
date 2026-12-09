#!/usr/bin/env python3
"""Cross-project, OS-file-locked state-machine controller for Codex <-> Antigravity dual-agent loops.

Core invariants:
- OS file mutex (.controller.lock via msvcrt.locking on Windows / fcntl.flock on POSIX) + atomic writes.
- Session fencing leases (active_instance_id + active_lease_id + monotonic state_version);
  stale leases fail with exit code 3 (FENCING_TOKEN_EXPIRED).
- Configurable phase & gate sequences:
  * Full Release Mode: CANDIDATE -> FORMAL_CUTOVER -> TAG_AND_PUSH (locks commit_sha + tree_sha + manifest_sha256)
  * Lightweight Mode: CANDIDATE (with optional --allow-non-git for data/research deliverables)
- Optional Stage 0 zero-cost collaboration drill (--include-drill).
- 3-round rework circuit breaker & patrol review/takeover budgets.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
import uuid

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCHEMA_VERSION = "2.0"
VALID_GATES = ("CANDIDATE", "FORMAL_CUTOVER", "TAG_AND_PUSH")
HEX_SHA1 = re.compile(r"[0-9a-f]{40}\Z")
HEX_SHA256 = re.compile(r"[0-9a-f]{64}\Z")

CODEX_ACTIONABLE_STATUSES = {
    "PLAN_READY",
    "CODEX_WORKING",
    "CODEX_PAUSED_FOR_TAKEOVER",
    "CHANGES_REQUESTED",
    "DRILL_APPROVED",
    "CANDIDATE_APPROVED",
    "FORMAL_APPROVED",
    "PHASE_APPROVED",
}
AGY_REVIEWABLE_STATUSES = {
    "READY_FOR_CANDIDATE_REVIEW",
    "READY_FOR_FORMAL_REVIEW",
    "READY_FOR_TAG_REVIEW",
    "AGY_REVIEWING",
}
GATE_TO_READY_STATUS = {
    "CANDIDATE": "READY_FOR_CANDIDATE_REVIEW",
    "FORMAL_CUTOVER": "READY_FOR_FORMAL_REVIEW",
    "TAG_AND_PUSH": "READY_FOR_TAG_REVIEW",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def elapsed_seconds(iso_ts: str | None) -> float:
    dt = parse_iso(iso_ts)
    if dt is None:
        return float("inf")
    return max(0.0, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds())


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(10):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


@contextmanager
def mailbox_lock(state_dir: Path, lock_name: str = ".controller.lock"):
    """Serialize read, precondition checks, and publication across local processes/threads."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / lock_name).open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            def acquire() -> None:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)

            def release() -> None:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire() -> None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release() -> None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

        deadline = time.monotonic() + 15.0
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("MAILBOX_BUSY") from exc
                time.sleep(0.03)
        try:
            yield
        finally:
            release()


def read_state(state_file: Path) -> dict[str, Any]:
    if not state_file.exists():
        raise FileNotFoundError(
            f"State file not found: {state_file}. Run `handoff_ctl.py init` first."
        )
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            return json.loads(state_file.read_text(encoding="utf-8"))
        except (PermissionError, json.JSONDecodeError) as exc:
            last_err = exc
            time.sleep(0.05 * (attempt + 1))
    raise RuntimeError(f"Failed to read {state_file}: {last_err}")


def write_state(state_file: Path, state: dict[str, Any]) -> None:
    atomic_write_text(state_file, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def terminal_statuses(state: dict[str, Any]) -> set[str]:
    cfg = state.get("config") or {}
    return set(cfg.get("terminal_verdicts") or ["ENGINEERING_LOOP_APPROVED", "FINAL_APPROVED"]) | {
        "BLOCKED_NEEDS_USER"
    }


def append_board(board_file: Path, project: str, plan_path: str, title: str, bullets: list[str]) -> None:
    board_file.parent.mkdir(parents=True, exist_ok=True)
    header = (
        f"# {project} — Codex ↔ Antigravity 双智能体留痕看板\n\n"
        f"- **计划基线**：`{plan_path or '(not specified)'}`\n"
        f"- **状态机文件**：`handoff_state.json`（`schema_version = {SCHEMA_VERSION}`）\n"
        "- **护栏**：OS 文件互斥锁 · `lease_id` 防脑裂围栏 · 产物哈希锁 · 3 轮返工自动熔断。\n\n"
        "---\n"
    )
    existing = board_file.read_text(encoding="utf-8") if board_file.exists() else header
    entry_lines = [f"\n## [{now_iso()}] {title}"]
    entry_lines.extend(f"- {item}" for item in bullets)
    entry_lines.append("")
    atomic_write_text(board_file, existing + "\n".join(entry_lines))


def push_history(state: dict[str, Any], event: str, actor: str, detail: str) -> None:
    hist = state.setdefault("history", [])
    hist.append(
        {
            "at": now_iso(),
            "version": state.get("state_version"),
            "event": event,
            "actor": actor,
            "phase": state.get("phase"),
            "gate": state.get("gate"),
            "status": state.get("status"),
            "active_owner": state.get("active_owner"),
            "active_instance_id": state.get("active_instance_id"),
            "active_lease_id": state.get("active_lease_id"),
            "rework_round": state.get("rework_round"),
            "detail": detail,
        }
    )
    if len(hist) > 200:
        del hist[:-200]


def parse_findings(findings_arg: str | None) -> list[Any]:
    if not findings_arg:
        return []
    candidate_path = Path(findings_arg)
    if candidate_path.exists() and candidate_path.is_file():
        data = json.loads(candidate_path.read_text(encoding="utf-8"))
    else:
        data = json.loads(findings_arg)
    return data if isinstance(data, list) else [data]


def parse_csv_tokens(raw: str) -> list[str]:
    tokens = [item.strip() for item in raw.split(",") if item.strip()]
    seen: set[str] = set()
    ordered: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            ordered.append(tok)
    return ordered


def verify_codex_lease(state: dict[str, Any], lease_id: str | None) -> str | None:
    expected = state.get("active_lease_id")
    if not expected:
        return "NO_ACTIVE_LEASE: Codex must run `claim --instance-id <id>` first."
    if not lease_id or lease_id != expected:
        return (
            f"FENCING_TOKEN_EXPIRED: supplied lease_id `{lease_id}` does not match active "
            f"lease_id `{expected}` (holder `{state.get('active_instance_id')}`, "
            f"state_version={state.get('state_version')})."
        )
    return None


def valid_commit_token(commit: str, require_full_git_sha: bool) -> bool:
    if require_full_git_sha:
        return HEX_SHA1.fullmatch(commit) is not None
    return bool(commit and len(commit) <= 128 and not any(ch.isspace() for ch in commit))


def cmd_init(args: argparse.Namespace, state_file: Path, board_file: Path) -> int:
    if state_file.exists() and not args.force:
        print(f"ERROR: {state_file} already exists. Use --force to re-initialize.", file=sys.stderr)
        return 2

    phases = parse_csv_tokens(args.phases)
    gates = parse_csv_tokens(args.gates)
    verdicts = parse_csv_tokens(args.terminal_verdicts)
    if not phases:
        print("ERROR: --phases must contain at least one phase name.", file=sys.stderr)
        return 2
    if "STAGE_0_DRILL" in phases or "COMPLETED" in phases:
        print("ERROR: STAGE_0_DRILL and COMPLETED are reserved phase names.", file=sys.stderr)
        return 2
    if not gates or gates[0] != "CANDIDATE" or any(g not in VALID_GATES for g in gates):
        print(
            f"ERROR: --gates must start with CANDIDATE and only use {','.join(VALID_GATES)}.",
            file=sys.stderr,
        )
        return 2
    if not verdicts:
        print("ERROR: --terminal-verdicts must contain at least one verdict.", file=sys.stderr)
        return 2

    start_phase = "STAGE_0_DRILL" if args.include_drill else phases[0]
    milestones: dict[str, str] = {}
    if args.include_drill:
        milestones["stage_0_drill"] = "PENDING"
    for p in phases:
        milestones[p] = "PENDING"
    milestones["engineering_loop"] = "PENDING"

    ts = now_iso()
    state: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "config": {
            "project_name": args.project_name,
            "plan_path": args.plan_path,
            "phases": phases,
            "gates": gates,
            "include_drill": bool(args.include_drill),
            "terminal_verdicts": verdicts,
            "require_full_git_sha": not bool(args.allow_non_git),
        },
        "plan_path": args.plan_path,
        "state_version": 1,
        "phase": start_phase,
        "gate": "CANDIDATE",
        "status": "PLAN_READY",
        "active_owner": "CODEX",
        "active_instance_id": None,
        "active_lease_id": None,
        "rework_round": 0,
        "max_rework_rounds": max(1, args.max_rework_rounds),
        "created_at": ts,
        "updated_at": ts,
        "last_heartbeat_at": ts,
        "last_heartbeat_note": f"Initialized dual-agent mailbox for {args.project_name}.",
        "approved_artifact_lock": None,
        "milestones": milestones,
        "patrol_metrics": {
            "agy_noop_checks": 0,
            "agy_active_reviews": 0,
            "max_agy_active_reviews": max(1, args.max_agy_active_reviews),
            "codex_fallback_checks": 0,
            "codex_fallback_takeovers": 0,
            "max_codex_fallback_takeovers": max(1, args.max_codex_fallback_takeovers),
        },
        "codex_submission": None,
        "agy_review": None,
        "blocker": None,
        "history": [],
    }
    push_history(
        state,
        "INIT",
        "ANTIGRAVITY",
        f"project={args.project_name} phases={phases} gates={gates} drill={args.include_drill}",
    )
    write_state(state_file, state)
    if board_file.exists() and args.force:
        board_file.unlink()
    append_board(
        board_file,
        args.project_name,
        args.plan_path,
        f"INIT · 双智能体留痕信箱已初始化（起点：{start_phase} / CANDIDATE）",
        [
            f"阶段列表：`{' → '.join(phases)}` | 每阶段关卡：`{' → '.join(gates)}` | Stage 0 演练：`{args.include_drill}`",
            f"终态签收项：`{', '.join(verdicts)}` | 单关返工上限：`{state['max_rework_rounds']}`",
            "等待 Codex 使用唯一 `--instance-id` 执行 `claim` 领取围栏租约。",
        ],
    )
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_status(_args: argparse.Namespace, state_file: Path, _board_file: Path) -> int:
    print(json.dumps(read_state(state_file), ensure_ascii=False, indent=2))
    return 0


def cmd_claim(args: argparse.Namespace, state_file: Path, board_file: Path) -> int:
    state = read_state(state_file)
    if state["status"] in terminal_statuses(state):
        print(f"ERROR: Cannot claim terminal state `{state['status']}`.", file=sys.stderr)
        return 2
    if state["active_owner"] != "CODEX" or state["status"] not in CODEX_ACTIONABLE_STATUSES:
        print(
            f"ERROR: Active owner is `{state['active_owner']}` (status `{state['status']}`); "
            "Codex cannot claim now.",
            file=sys.stderr,
        )
        return 2
    if args.expected_version is not None and int(state.get("state_version", 0)) != args.expected_version:
        print(
            f"ERROR: STATE_VERSION_CONFLICT: expected {args.expected_version}, "
            f"actual {state.get('state_version')}.",
            file=sys.stderr,
        )
        return 3

    prev_holder = state.get("active_instance_id")
    prev_lease = state.get("active_lease_id")
    is_different_holder = bool(prev_holder and prev_holder != args.instance_id)
    takeover_happened = is_different_holder and args.takeover

    if prev_holder == args.instance_id and prev_lease:
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    if prev_holder == args.instance_id or (args.takeover and not prev_holder):
        print("ERROR: TAKEOVER_REQUIRES_DIFFERENT_PREVIOUS_INSTANCE", file=sys.stderr)
        return 3
    if is_different_holder:
        if not args.takeover:
            print("ERROR: EXPLICIT_TAKEOVER_REQUIRED", file=sys.stderr)
            return 3
        age = elapsed_seconds(state.get("last_heartbeat_at"))
        if state["status"] != "CODEX_PAUSED_FOR_TAKEOVER" and age < max(0, args.stale_sec):
            print(
                f"ERROR: ACTIVE_LEASE_HELD_BY_OTHER_INSTANCE: holder=`{prev_holder}` "
                f"lease=`{prev_lease}` heartbeat_age_sec={round(age, 1)} < stale_sec={args.stale_sec}.",
                file=sys.stderr,
            )
            return 3

    metrics = state.setdefault("patrol_metrics", {})
    if takeover_happened:
        metrics["codex_fallback_takeovers"] = int(metrics.get("codex_fallback_takeovers", 0)) + 1
        max_takeovers = int(metrics.get("max_codex_fallback_takeovers", 6))
        if metrics["codex_fallback_takeovers"] > max_takeovers:
            ts = now_iso()
            state["state_version"] = int(state.get("state_version", 0)) + 1
            state["status"] = "BLOCKED_NEEDS_USER"
            state["active_owner"] = "USER"
            state["updated_at"] = ts
            state["blocker"] = {
                "reason": (
                    f"Codex fallback takeover budget exceeded "
                    f"({metrics['codex_fallback_takeovers']} > {max_takeovers})."
                ),
                "blocked_by": "CODEX",
                "blocked_at": ts,
            }
            push_history(state, "TAKEOVER_BUDGET_EXCEEDED", "CODEX", state["blocker"]["reason"])
            write_state(state_file, state)
            print(f"ERROR: {state['blocker']['reason']}", file=sys.stderr)
            return 4

    ts = now_iso()
    prev_status = state["status"]
    new_version = int(state.get("state_version", 0)) + 1
    new_lease = f"lease-v{new_version}-{uuid.uuid4().hex[:8]}"
    state["state_version"] = new_version
    state["status"] = "CODEX_WORKING"
    state["active_owner"] = "CODEX"
    state["active_instance_id"] = args.instance_id
    state["active_lease_id"] = new_lease
    state["updated_at"] = ts
    state["last_heartbeat_at"] = ts
    note = args.note or f"Claimed {state['phase']}/{state['gate']} from {prev_status}."
    state["last_heartbeat_note"] = note
    push_history(
        state,
        "CODEX_TAKEOVER_CLAIM" if takeover_happened else "CODEX_CLAIM",
        "CODEX",
        f"instance={args.instance_id} lease={new_lease} prev_holder={prev_holder} note={note}",
    )
    write_state(state_file, state)
    cfg = state.get("config") or {}
    bullets = [
        f"状态：`{prev_status}` → `CODEX_WORKING`（`state_version = {new_version}`，返工 `{state['rework_round']}/{state['max_rework_rounds']}`）",
        f"实例围栏：`instance_id = {args.instance_id}` | `lease_id = {new_lease}`",
        f"备注：{note}",
    ]
    if takeover_happened:
        bullets.append(
            f"⚠️ 接管生效：原实例 `{prev_holder}` / 旧租约 `{prev_lease}` 已失效（累计接管 `{metrics['codex_fallback_takeovers']}/{metrics['max_codex_fallback_takeovers']}`）"
        )
    append_board(
        board_file,
        cfg.get("project_name", "project"),
        cfg.get("plan_path", ""),
        f"CODEX CLAIM · {state['phase']} / {state['gate']}",
        bullets,
    )
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_heartbeat(args: argparse.Namespace, state_file: Path, _board_file: Path) -> int:
    state = read_state(state_file)
    if state["active_owner"] != "CODEX":
        print(f"ERROR: Cannot send heartbeat while active_owner is `{state['active_owner']}`.", file=sys.stderr)
        return 2
    lease_err = verify_codex_lease(state, args.lease_id)
    if lease_err:
        print(f"ERROR: {lease_err}", file=sys.stderr)
        return 3
    ts = now_iso()
    state["state_version"] = int(state.get("state_version", 0)) + 1
    state["last_heartbeat_at"] = ts
    state["updated_at"] = ts
    if args.note:
        state["last_heartbeat_note"] = args.note
    if args.pause_for_takeover:
        state["status"] = "CODEX_PAUSED_FOR_TAKEOVER"
        state["active_lease_id"] = None
    push_history(
        state,
        "CODEX_PAUSED_FOR_TAKEOVER" if args.pause_for_takeover else "CODEX_HEARTBEAT",
        "CODEX",
        args.note or "heartbeat",
    )
    write_state(state_file, state)
    print(
        json.dumps(
            {
                "ok": True,
                "state_version": state["state_version"],
                "active_lease_id": state["active_lease_id"],
                "phase": state["phase"],
                "gate": state["gate"],
                "status": state["status"],
                "last_heartbeat_at": ts,
                "note": state.get("last_heartbeat_note"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_reset_to_candidate(args: argparse.Namespace, state_file: Path, board_file: Path) -> int:
    state = read_state(state_file)
    if state["status"] in terminal_statuses(state):
        print(f"ERROR: Cannot reset terminal state `{state['status']}`.", file=sys.stderr)
        return 2
    if state["active_owner"] != "CODEX":
        print(f"ERROR: Cannot reset while active_owner is `{state['active_owner']}`.", file=sys.stderr)
        return 2
    lease_err = verify_codex_lease(state, args.lease_id)
    if lease_err:
        print(f"ERROR: {lease_err}", file=sys.stderr)
        return 3
    prev_gate = state["gate"]
    ts = now_iso()
    state["state_version"] = int(state.get("state_version", 0)) + 1
    state["gate"] = "CANDIDATE"
    state["status"] = "CODEX_WORKING"
    state["approved_artifact_lock"] = None
    state["updated_at"] = ts
    state["last_heartbeat_at"] = ts
    state["last_heartbeat_note"] = f"Reset from {prev_gate} to CANDIDATE: {args.reason}"
    push_history(state, "RESET_TO_CANDIDATE", "CODEX", f"from_gate={prev_gate} reason={args.reason}")
    write_state(state_file, state)
    cfg = state.get("config") or {}
    append_board(
        board_file,
        cfg.get("project_name", "project"),
        cfg.get("plan_path", ""),
        f"RESET TO CANDIDATE · {state['phase']}",
        [f"关卡回退：`{prev_gate}` → `CANDIDATE`（已清空原产物锁）", f"原因：{args.reason}"],
    )
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_submit(args: argparse.Namespace, state_file: Path, board_file: Path) -> int:
    state = read_state(state_file)
    cfg = state.get("config") or {}
    if state["status"] in terminal_statuses(state):
        print(f"ERROR: Cannot submit in terminal state `{state['status']}`.", file=sys.stderr)
        return 2
    if state["active_owner"] != "CODEX" or state["status"] not in CODEX_ACTIONABLE_STATUSES:
        print(
            f"ERROR: Cannot submit while active_owner is `{state['active_owner']}` (status `{state['status']}`).",
            file=sys.stderr,
        )
        return 2
    lease_err = verify_codex_lease(state, args.lease_id)
    if lease_err:
        print(f"ERROR: {lease_err}", file=sys.stderr)
        return 3
    if args.phase != state["phase"]:
        print(f"ERROR: Submitted phase `{args.phase}` != current phase `{state['phase']}`.", file=sys.stderr)
        return 2
    if args.gate != state["gate"]:
        print(f"ERROR: Gate order violation: submitted `{args.gate}`, expected `{state['gate']}`.", file=sys.stderr)
        return 2

    require_git = bool(cfg.get("require_full_git_sha", True))
    if not valid_commit_token(args.commit, require_git) or not HEX_SHA256.fullmatch(args.release_manifest_sha256):
        print("ERROR: SUBMISSION_REQUIRES_VALID_COMMIT_AND_64HEX_MANIFEST_HASH", file=sys.stderr)
        return 2

    if args.gate != "CANDIDATE":
        lock = state.get("approved_artifact_lock") or {}
        if not lock.get("commit_sha") or lock.get("commit_sha") != args.commit:
            print(
                f"ERROR: COMMIT_SHA_MISMATCH_WITH_APPROVED_LOCK: submitted `{args.commit}` != "
                f"approved `{lock.get('commit_sha')}`.",
                file=sys.stderr,
            )
            return 2
        if lock.get("tree_sha") and args.tree_sha != lock["tree_sha"]:
            print("ERROR: TREE_SHA_MISMATCH_WITH_APPROVED_LOCK", file=sys.stderr)
            return 2
        if lock.get("release_manifest_sha256") != args.release_manifest_sha256:
            print("ERROR: MANIFEST_MISMATCH_WITH_APPROVED_LOCK", file=sys.stderr)
            return 2

    if args.gate == "FORMAL_CUTOVER" and not args.formal_url:
        print("ERROR: `--formal-url` is required for FORMAL_CUTOVER gate.", file=sys.stderr)
        return 2
    if args.gate == "TAG_AND_PUSH" and not args.git_tag:
        print("ERROR: `--git-tag` is required for TAG_AND_PUSH gate.", file=sys.stderr)
        return 2

    new_status = GATE_TO_READY_STATUS[args.gate]
    ts = now_iso()
    state["state_version"] = int(state.get("state_version", 0)) + 1
    state["status"] = new_status
    state["active_owner"] = "ANTIGRAVITY"
    state["updated_at"] = ts
    state["last_heartbeat_at"] = ts
    state["codex_submission"] = {
        "phase": args.phase,
        "gate": args.gate,
        "rework_round": state["rework_round"],
        "submitted_by_instance_id": state.get("active_instance_id"),
        "submitted_with_lease_id": args.lease_id,
        "workspace": args.workspace,
        "branch": args.branch,
        "commit_sha": args.commit,
        "tree_sha": args.tree_sha,
        "release_manifest_sha256": args.release_manifest_sha256,
        "candidate_url": args.candidate_url,
        "formal_url": args.formal_url,
        "git_tag": args.git_tag,
        "push_status": args.push_status,
        "receipt_path": args.receipt,
        "summary": args.summary,
        "submitted_at": ts,
    }
    push_history(
        state,
        f"CODEX_SUBMIT_{args.gate}",
        "CODEX",
        f"lease={args.lease_id} commit={args.commit} tag={args.git_tag} push={args.push_status} summary={args.summary}",
    )
    write_state(state_file, state)
    bullets = [
        f"阶段 / 关卡：`{args.phase}` / `{args.gate}`（`state_version = {state['state_version']}`，返工 `{state['rework_round']}/{state['max_rework_rounds']}`）",
        f"状态：`{new_status}`（移交 `ANTIGRAVITY`）| 租约：`{args.lease_id}`",
        f"Commit：`{args.commit}` | 清单 SHA-256：`{args.release_manifest_sha256}`",
    ]
    if args.candidate_url:
        bullets.append(f"候选入口：`{args.candidate_url}`")
    if args.formal_url:
        bullets.append(f"正式入口：`{args.formal_url}`")
    if args.git_tag:
        bullets.append(f"标签：`{args.git_tag}` | 推送：`{args.push_status}`")
    if args.receipt:
        bullets.append(f"自检回执：`{args.receipt}`")
    bullets.append(f"摘要：{args.summary}")
    append_board(
        board_file,
        cfg.get("project_name", "project"),
        cfg.get("plan_path", ""),
        f"CODEX SUBMIT · {args.phase} / {args.gate}",
        bullets,
    )
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_agy_check(args: argparse.Namespace, state_file: Path, _board_file: Path) -> int:
    state = read_state(state_file)
    status = state["status"]
    if status in terminal_statuses(state):
        print("ACTION=TERMINAL_STOP")
        print(
            json.dumps(
                {
                    "phase": state["phase"],
                    "gate": state["gate"],
                    "status": status,
                    "active_owner": state["active_owner"],
                    "milestones": state.get("milestones"),
                    "patrol_metrics": state.get("patrol_metrics"),
                    "blocker": state.get("blocker"),
                    "agy_review": state.get("agy_review"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if status in ("READY_FOR_CANDIDATE_REVIEW", "READY_FOR_FORMAL_REVIEW", "READY_FOR_TAG_REVIEW"):
        print("ACTION=REVIEW_REQUIRED")
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    if status == "AGY_REVIEWING":
        age = elapsed_seconds(state.get("updated_at"))
        if age >= args.stale_review_sec:
            print("ACTION=REVIEW_REQUIRED")
            payload = dict(state)
            payload["stale_review_recovery"] = True
            payload["stale_review_age_sec"] = round(age, 1)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        print(
            f"ACTION=NO_OP phase={state['phase']} gate={state['gate']} status={status} "
            f"owner={state['active_owner']} age_sec={round(age, 1)}"
        )
        return 0
    metrics = state.setdefault("patrol_metrics", {})
    metrics["agy_noop_checks"] = int(metrics.get("agy_noop_checks", 0)) + 1
    write_state(state_file, state)
    print(
        f"ACTION=NO_OP phase={state['phase']} gate={state['gate']} status={status} "
        f"owner={state['active_owner']} noop_checks={metrics['agy_noop_checks']} "
        f"updated_at={state.get('updated_at')}"
    )
    return 0


def cmd_agy_begin_review(args: argparse.Namespace, state_file: Path, board_file: Path) -> int:
    state = read_state(state_file)
    if state["status"] not in AGY_REVIEWABLE_STATUSES:
        print(f"ERROR: Cannot begin review from status `{state['status']}`.", file=sys.stderr)
        return 2
    metrics = state.setdefault("patrol_metrics", {})
    metrics["agy_active_reviews"] = int(metrics.get("agy_active_reviews", 0)) + 1
    max_reviews = int(metrics.get("max_agy_active_reviews", 20))
    ts = now_iso()
    state["state_version"] = int(state.get("state_version", 0)) + 1
    if metrics["agy_active_reviews"] > max_reviews:
        state["status"] = "BLOCKED_NEEDS_USER"
        state["active_owner"] = "USER"
        state["updated_at"] = ts
        state["blocker"] = {
            "reason": f"Antigravity active review budget exceeded ({metrics['agy_active_reviews']} > {max_reviews}).",
            "blocked_by": "ANTIGRAVITY",
            "blocked_at": ts,
        }
        push_history(state, "REVIEW_BUDGET_EXCEEDED", "ANTIGRAVITY", state["blocker"]["reason"])
        write_state(state_file, state)
        print(f"ERROR: {state['blocker']['reason']}", file=sys.stderr)
        return 4

    prev_status = state["status"]
    state["status"] = "AGY_REVIEWING"
    state["active_owner"] = "ANTIGRAVITY"
    state["updated_at"] = ts
    note = args.note or f"Antigravity started audit for {state['phase']}/{state['gate']}."
    push_history(state, "AGY_BEGIN_REVIEW", "ANTIGRAVITY", note)
    write_state(state_file, state)
    cfg = state.get("config") or {}
    append_board(
        board_file,
        cfg.get("project_name", "project"),
        cfg.get("plan_path", ""),
        f"ANTIGRAVITY REVIEWING · {state['phase']} / {state['gate']}",
        [f"状态：`{prev_status}` → `AGY_REVIEWING`（累计审核 `{metrics['agy_active_reviews']}/{max_reviews}`）", f"说明：{note}"],
    )
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_agy_verdict(args: argparse.Namespace, state_file: Path, board_file: Path) -> int:
    state = read_state(state_file)
    cfg = state.get("config") or {}
    phases: list[str] = list(cfg.get("phases") or ["MAIN"])
    gates: list[str] = list(cfg.get("gates") or ["CANDIDATE"])
    term_approvals: list[str] = list(cfg.get("terminal_verdicts") or ["ENGINEERING_LOOP_APPROVED", "FINAL_APPROVED"])

    if state["active_owner"] != "ANTIGRAVITY" or state["status"] not in AGY_REVIEWABLE_STATUSES:
        print(
            f"ERROR: Cannot record verdict from status `{state['status']}` (owner `{state['active_owner']}`).",
            file=sys.stderr,
        )
        return 2

    outcome = args.outcome
    phase = state["phase"]
    gate = state["gate"]
    sub = state.get("codex_submission") or {}
    sub_commit = sub.get("commit_sha")
    sub_manifest = sub.get("release_manifest_sha256")

    if outcome != "BLOCKED_NEEDS_USER":
        if sub_commit and args.reviewed_commit != sub_commit:
            print(
                f"ERROR: Reviewed commit `{args.reviewed_commit}` != submitted commit `{sub_commit}`.",
                file=sys.stderr,
            )
            return 2
        if sub.get("tree_sha") and args.approved_tree_sha and args.approved_tree_sha != sub["tree_sha"]:
            print("ERROR: REVIEW_TREE_SHA_MISMATCH", file=sys.stderr)
            return 2
        if outcome != "CHANGES_REQUESTED" or args.release_manifest_sha256:
            if not sub_manifest or args.release_manifest_sha256 != sub_manifest:
                print("ERROR: REVIEW_MANIFEST_MISMATCH", file=sys.stderr)
                return 2

    is_drill = phase == "STAGE_0_DRILL"
    is_last_gate = (gate == gates[-1]) if not is_drill else True
    is_last_phase = (not is_drill) and (phase == phases[-1])

    if outcome == "DRILL_APPROVED":
        if not is_drill or gate != "CANDIDATE":
            print("ERROR: DRILL_APPROVED is only valid on `STAGE_0_DRILL / CANDIDATE`.", file=sys.stderr)
            return 2
        rejected = state.get("stage0_rejection") or {}
        if (
            not rejected
            or rejected.get("commit_sha") == sub_commit
            or rejected.get("instance_id") == sub.get("submitted_by_instance_id")
        ):
            print("ERROR: DRILL_REQUIRES_REJECTED_SHA_AND_NEW_INSTANCE_SUBMISSION", file=sys.stderr)
            return 2
    elif outcome == "CANDIDATE_APPROVED":
        if is_drill or gate != "CANDIDATE" or is_last_gate:
            print(
                "ERROR: CANDIDATE_APPROVED requires a non-final CANDIDATE gate (for 1-gate mode use PHASE_APPROVED or a terminal verdict).",
                file=sys.stderr,
            )
            return 2
    elif outcome == "FORMAL_APPROVED":
        if is_drill or gate != "FORMAL_CUTOVER" or is_last_gate:
            print("ERROR: FORMAL_APPROVED is only valid on a non-final FORMAL_CUTOVER gate.", file=sys.stderr)
            return 2
    elif outcome == "PHASE_APPROVED":
        if is_drill or not is_last_gate or is_last_phase:
            print("ERROR: PHASE_APPROVED is only valid on the final gate of a non-final phase.", file=sys.stderr)
            return 2
    elif outcome in term_approvals:
        if is_drill or not is_last_gate or not is_last_phase:
            print(f"ERROR: `{outcome}` is only valid on the final gate of the final phase (`{phases[-1]} / {gates[-1]}`).", file=sys.stderr)
            return 2
    elif outcome not in ("CHANGES_REQUESTED", "BLOCKED_NEEDS_USER"):
        print(f"ERROR: Unknown verdict `{outcome}`.", file=sys.stderr)
        return 2

    findings = parse_findings(args.findings_json)
    ts = now_iso()
    effective_verdict = outcome
    circuit_tripped = False
    milestones = state.setdefault("milestones", {})

    for item in args.milestone or []:
        if "=" in item:
            k, v = item.split("=", 1)
            if k.strip():
                milestones[k.strip()] = v.strip()

    if outcome == "CHANGES_REQUESTED":
        if is_drill and not state.get("stage0_rejection"):
            state["stage0_rejection"] = {
                "commit_sha": sub_commit,
                "instance_id": sub.get("submitted_by_instance_id"),
            }
        state["rework_round"] = int(state.get("rework_round", 0)) + 1
        max_rounds = int(state.get("max_rework_rounds", 3))
        if state["rework_round"] >= max_rounds:
            circuit_tripped = True
            effective_verdict = "BLOCKED_NEEDS_USER"
            state["status"] = "BLOCKED_NEEDS_USER"
            state["active_owner"] = "USER"
            state["blocker"] = {
                "reason": (
                    f"Circuit breaker tripped: {phase}/{gate} failed {state['rework_round']} "
                    f"consecutive review rounds (max_rework_rounds={max_rounds})."
                ),
                "blocked_by": "ANTIGRAVITY",
                "blocked_at": ts,
            }
        else:
            state["status"] = "CHANGES_REQUESTED"
            state["active_owner"] = "CODEX"
    elif outcome == "DRILL_APPROVED":
        milestones["stage_0_drill"] = "PASSED"
        state["phase"] = phases[0]
        state["gate"] = gates[0]
        state["status"] = "DRILL_APPROVED"
        state["rework_round"] = 0
        state["approved_artifact_lock"] = None
        state["active_owner"] = "CODEX"
    elif outcome in ("CANDIDATE_APPROVED", "FORMAL_APPROVED"):
        next_gate = gates[gates.index(gate) + 1]
        state["status"] = outcome
        state["gate"] = next_gate
        state["rework_round"] = 0
        state["active_owner"] = "CODEX"
        if outcome == "CANDIDATE_APPROVED":
            state["approved_artifact_lock"] = {
                "approved_phase": phase,
                "commit_sha": args.reviewed_commit,
                "tree_sha": args.approved_tree_sha or sub.get("tree_sha") or "",
                "release_manifest_sha256": args.release_manifest_sha256 or sub_manifest or "",
                "approved_at": ts,
            }
    elif outcome == "PHASE_APPROVED":
        milestones[phase] = "PASSED"
        next_phase = phases[phases.index(phase) + 1]
        state["phase"] = next_phase
        state["gate"] = gates[0]
        state["status"] = "PHASE_APPROVED"
        state["rework_round"] = 0
        state["approved_artifact_lock"] = None
        state["active_owner"] = "CODEX"
    elif outcome in term_approvals:
        milestones[phase] = "PASSED"
        milestones["engineering_loop"] = "PASSED"
        state["phase"] = "COMPLETED"
        state["gate"] = "DONE"
        state["status"] = outcome
        state["active_owner"] = "DONE"
    else:  # BLOCKED_NEEDS_USER
        state["status"] = "BLOCKED_NEEDS_USER"
        state["active_owner"] = "USER"
        state["blocker"] = {
            "reason": args.summary,
            "blocked_by": "ANTIGRAVITY",
            "blocked_at": ts,
        }

    state["state_version"] = int(state.get("state_version", 0)) + 1
    state["updated_at"] = ts
    state["agy_review"] = {
        "requested_outcome": outcome,
        "verdict": effective_verdict,
        "circuit_breaker_tripped": circuit_tripped,
        "reviewed_phase": phase,
        "reviewed_gate": gate,
        "reviewed_commit_sha": args.reviewed_commit or sub_commit,
        "approved_tree_sha": args.approved_tree_sha or sub.get("tree_sha") or "",
        "release_manifest_sha256": args.release_manifest_sha256 or sub_manifest or "",
        "tier1_git_db_hygiene": args.tier1,
        "tier2_automated_tests": args.tier2,
        "tier3_browser_ui": args.tier3,
        "findings": findings,
        "summary": args.summary,
        "reviewed_at": ts,
    }
    push_history(
        state,
        f"AGY_VERDICT_{effective_verdict}",
        "ANTIGRAVITY",
        f"reviewed={phase}/{gate} commit={args.reviewed_commit or sub_commit} summary={args.summary}",
    )
    write_state(state_file, state)
    bullets = [
        f"审核对象：`{phase}` / `{gate}` | Commit：`{args.reviewed_commit or sub_commit}`",
        f"结论：**`{effective_verdict}`**（下一状态：`{state['phase']} / {state['gate']}`，持有者：`{state['active_owner']}`）",
        f"摘要：{args.summary}",
    ]
    if findings:
        bullets.append(f"问题数：`{len(findings)}`")
    append_board(
        board_file,
        cfg.get("project_name", "project"),
        cfg.get("plan_path", ""),
        f"ANTIGRAVITY VERDICT · {effective_verdict}",
        bullets,
    )
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_block(args: argparse.Namespace, state_file: Path, board_file: Path) -> int:
    state = read_state(state_file)
    if args.actor == "CODEX":
        lease_err = verify_codex_lease(state, args.lease_id)
        if lease_err:
            print(f"ERROR: {lease_err}", file=sys.stderr)
            return 3
    ts = now_iso()
    state["state_version"] = int(state.get("state_version", 0)) + 1
    state["status"] = "BLOCKED_NEEDS_USER"
    state["active_owner"] = "USER"
    state["updated_at"] = ts
    state["blocker"] = {"reason": args.reason, "blocked_by": args.actor, "blocked_at": ts}
    push_history(state, "BLOCKED_NEEDS_USER", args.actor, args.reason)
    write_state(state_file, state)
    cfg = state.get("config") or {}
    append_board(
        board_file,
        cfg.get("project_name", "project"),
        cfg.get("plan_path", ""),
        f"BLOCKED NEEDS USER · {args.actor}",
        [f"原因：{args.reason}"],
    )
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cross-project Codex <-> Antigravity handoff controller.")
    parser.add_argument("--handoff-dir", type=Path, default=None, help="Directory holding handoff_state.json and lock.")
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument("--board-file", type=Path, default=None)
    common = argparse.ArgumentParser(add_help=False)
    for option in ("--handoff-dir", "--state-file", "--board-file"):
        common.add_argument(option, type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", parents=[common])
    p_init.add_argument("--project-name", default="dual-agent-project")
    p_init.add_argument("--plan-path", default="")
    p_init.add_argument("--phases", default="MAIN")
    p_init.add_argument("--gates", default="CANDIDATE,FORMAL_CUTOVER,TAG_AND_PUSH")
    p_init.add_argument("--include-drill", action="store_true")
    p_init.add_argument("--terminal-verdicts", default="ENGINEERING_LOOP_APPROVED,FINAL_APPROVED")
    p_init.add_argument("--max-rework-rounds", type=int, default=3)
    p_init.add_argument("--max-agy-active-reviews", type=int, default=20)
    p_init.add_argument("--max-codex-fallback-takeovers", type=int, default=6)
    p_init.add_argument("--allow-non-git", action="store_true")
    p_init.add_argument("--force", action="store_true")

    sub.add_parser("status", parents=[common])

    p_claim = sub.add_parser("claim", parents=[common])
    p_claim.add_argument("--instance-id", required=True)
    p_claim.add_argument("--expected-version", type=int, default=None)
    p_claim.add_argument("--takeover", action="store_true")
    p_claim.add_argument("--stale-sec", type=int, default=1200)
    p_claim.add_argument("--note", default="")

    p_hb = sub.add_parser("heartbeat", parents=[common])
    p_hb.add_argument("--lease-id", required=True)
    p_hb.add_argument("--note", default="")
    p_hb.add_argument("--pause-for-takeover", action="store_true")

    p_reset = sub.add_parser("reset-to-candidate", parents=[common])
    p_reset.add_argument("--lease-id", required=True)
    p_reset.add_argument("--reason", required=True)

    p_sub = sub.add_parser("submit", parents=[common])
    p_sub.add_argument("--phase", required=True)
    p_sub.add_argument("--gate", required=True, choices=VALID_GATES)
    p_sub.add_argument("--lease-id", required=True)
    p_sub.add_argument("--commit", required=True)
    p_sub.add_argument("--tree-sha", default="")
    p_sub.add_argument("--release-manifest-sha256", required=True)
    p_sub.add_argument("--workspace", default="")
    p_sub.add_argument("--branch", default="")
    p_sub.add_argument("--candidate-url", default="")
    p_sub.add_argument("--formal-url", default="")
    p_sub.add_argument("--git-tag", default="")
    p_sub.add_argument("--push-status", default="NOT_APPLICABLE")
    p_sub.add_argument("--receipt", default="")
    p_sub.add_argument("--summary", required=True)

    p_chk = sub.add_parser("agy-check", parents=[common])
    p_chk.add_argument("--stale-review-sec", type=int, default=1500)

    p_beg = sub.add_parser("agy-begin-review", parents=[common])
    p_beg.add_argument("--note", default="")

    p_ver = sub.add_parser("agy-verdict", parents=[common])
    p_ver.add_argument("--outcome", required=True)
    p_ver.add_argument("--reviewed-commit", default="")
    p_ver.add_argument("--approved-tree-sha", default="")
    p_ver.add_argument("--release-manifest-sha256", default="")
    p_ver.add_argument("--tier1", default="")
    p_ver.add_argument("--tier2", default="")
    p_ver.add_argument("--tier3", default="")
    p_ver.add_argument("--findings-json", default=None)
    p_ver.add_argument("--milestone", action="append", default=[])
    p_ver.add_argument("--summary", required=True)

    p_blk = sub.add_parser("block", parents=[common])
    p_blk.add_argument("--actor", required=True, choices=("CODEX", "ANTIGRAVITY"))
    p_blk.add_argument("--lease-id", default=None)
    p_blk.add_argument("--reason", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base_dir = (args.handoff_dir or Path.cwd()).resolve()
    state_file = (args.state_file or (base_dir / "handoff_state.json")).resolve()
    board_file = (args.board_file or (state_file.parent / "HANDOFF_BOARD.md")).resolve()

    handlers = {
        "init": cmd_init,
        "status": cmd_status,
        "claim": cmd_claim,
        "heartbeat": cmd_heartbeat,
        "reset-to-candidate": cmd_reset_to_candidate,
        "submit": cmd_submit,
        "agy-check": cmd_agy_check,
        "agy-begin-review": cmd_agy_begin_review,
        "agy-verdict": cmd_agy_verdict,
        "block": cmd_block,
    }
    with mailbox_lock(state_file.parent):
        return handlers[args.cmd](args, state_file, board_file)


if __name__ == "__main__":
    raise SystemExit(main())
