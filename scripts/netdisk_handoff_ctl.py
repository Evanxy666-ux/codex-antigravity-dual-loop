#!/usr/bin/env python3
"""Coordinate a reviewer and a single executor via separate Baidu Netdisk outboxes.

Logical sequence numbers order events across hosts. An offline backend exercises
the same protocol without a cloud account.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid

from handoff_ctl import atomic_write_text, mailbox_lock

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCHEMA_VERSION = "1.1-netdisk-universal"
DEFAULT_BRIDGE_ROOT = "/agent_bridge"
VALID_GATES = ("CANDIDATE", "FORMAL_CUTOVER", "TAG_AND_PUSH")
VALID_AUDIT_PROFILES = ("balanced", "light-controller")
HEX_SHA256 = re.compile(r"\A[0-9a-f]{64}\Z")
SLUG_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._\-]{0,63}\Z")
EVENT_FILE_RE = re.compile(r"\Aevt_(\d{6})_(AGY|DSH|CODEX)_([A-Z0-9_]+)\.json\Z")

SENSITIVE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("baidu_bduss_kv", re.compile(r"\bBDUSS(?:_BFESS)?\s*[:=]\s*[A-Za-z0-9\-_~%]{20,}", re.IGNORECASE)),
    ("baidu_stoken_kv", re.compile(r"\bSTOKEN\s*[:=]\s*[A-Za-z0-9\-_~%]{16,}", re.IGNORECASE)),
    ("baidu_access_token", re.compile(r"\bBAIDU_(?:ACCESS|REFRESH)_TOKEN\s*[:=]\s*\S+", re.IGNORECASE)),
    ("pcs_config_bduss_json", re.compile(r'"bduss"\s*:\s*"[^"]{20,}"', re.IGNORECASE)),
    ("google_oauth_url", re.compile(r"https?://accounts\.google\.com/o/oauth2/\S+", re.IGNORECASE)),
    ("google_access_token", re.compile(r"\bya29\.[0-9A-Za-z\-_]{16,}")),
]

TRANSIENT_NET_KEYWORDS = (
    "timeout",
    "网络错误",
    "eof",
    "connection reset",
    "temporary failure",
    "tls handshake",
    "bad gateway",
    "service unavailable",
)


class SandboxViolationError(RuntimeError):
    """Raised when a remote path escapes the configured bridge root."""


class CredentialLeakError(RuntimeError):
    """Raised when sensitive tokens appear in state, summaries, or findings."""


class FencingTokenExpiredError(RuntimeError):
    """Raised when a superseded lease attempts to mutate state (exit 3)."""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def normalize_remote_path(remote_path: str) -> str:
    raw = (remote_path or "").strip().replace("\\", "/")
    if not raw.startswith("/"):
        raw = "/" + raw
    norm = posixpath.normpath(raw)
    if not norm.startswith("/"):
        norm = "/" + norm
    return norm


def normalize_bridge_root(bridge_root: str | None = None) -> str:
    root = normalize_remote_path(bridge_root or os.environ.get("NETDISK_BRIDGE_ROOT") or DEFAULT_BRIDGE_ROOT)
    parts = [p for p in root.split("/") if p]
    if len(parts) != 1 or ".." in parts or not re.match(r"\A[A-Za-z0-9._\-]+\Z", parts[0]):
        raise SandboxViolationError(
            f"SANDBOX_VIOLATION: Bridge root '{bridge_root}' must be a single dedicated top-level Netdisk directory (e.g. '/agent_bridge')."
        )
    return "/" + parts[0]


def assert_bridge_write_allowed(remote_path: str, bridge_root: str = DEFAULT_BRIDGE_ROOT) -> str:
    b_root = normalize_bridge_root(bridge_root)
    norm = normalize_remote_path(remote_path)
    root_name = b_root.lstrip("/")
    if norm == b_root or not norm.startswith(b_root + "/"):
        raise SandboxViolationError(
            f"SANDBOX_VIOLATION: Write/delete target '{remote_path}' (normalized '{norm}') is outside '{b_root}/<project>/'."
        )
    parts = [p for p in norm.split("/") if p]
    if len(parts) < 2 or parts[0] != root_name or ".." in parts:
        raise SandboxViolationError(f"SANDBOX_VIOLATION: Invalid bridge target '{remote_path}'.")
    return norm


def validate_project_slug(slug: str) -> str:
    s = (slug or "").strip()
    if not SLUG_RE.match(s) or s.startswith("_"):
        raise ValueError(
            f"Invalid --project slug '{slug}'. Use letters, digits, '.', '_', '-' (cannot start with '_')."
        )
    return s


def scan_for_secrets(value: Any, context_label: str = "payload") -> None:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    for rule_name, pattern in SENSITIVE_PATTERNS:
        if pattern.search(text):
            raise CredentialLeakError(
                f"CREDENTIAL_LEAK_BLOCKED: Detected '{rule_name}' in {context_label}. Never include Cookies/BDUSS/tokens."
            )


def to_windows_path_if_needed(local_path: Path, exe_is_windows: bool) -> str:
    resolved = str(local_path.resolve())
    if not exe_is_windows or os.name == "nt":
        return resolved
    m = re.match(r"\A/mnt/([a-zA-Z])/(.*)\Z", resolved)
    if m:
        drive = m.group(1).upper()
        rest = m.group(2).replace("/", "\\")
        return f"{drive}:\\{rest}"
    raise RuntimeError(
        f"WSL path '{resolved}' cannot be accessed by Windows BaiduPCS-Go.exe. Place scratch/cache under /mnt/<drive>/... or install Linux BaiduPCS-Go."
    )


def _adapt_path_for_runtime(raw_path: str) -> Path:
    s = raw_path.strip()
    if os.name != "nt":
        m = re.match(r"\A([A-Za-z]):[/\\](.*)\Z", s)
        if m:
            return Path(f"/mnt/{m.group(1).lower()}/{m.group(2).replace(chr(92), '/')}")
    return Path(s)


def discover_pcs_binary(explicit: str | None = None) -> Path:
    configured = explicit or os.environ.get("BAIDUPCS_GO_BIN")
    if configured:
        path = _adapt_path_for_runtime(configured)
        if path.is_file():
            return path.resolve()
        raise FileNotFoundError("Configured BaiduPCS-Go executable does not exist.")
    for name in ("BaiduPCS-Go", "BaiduPCS-Go.exe", "baidupcs-go"):
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    raise FileNotFoundError("Set BAIDUPCS_GO_BIN, supply --pcs-bin or put BaiduPCS-Go on PATH.")


class NetdiskBackend:
    """Abstract interface over `<bridge_root>/` operations."""

    def __init__(self, bridge_root: str = DEFAULT_BRIDGE_ROOT):
        self.bridge_root = normalize_bridge_root(bridge_root)

    def whoami(self) -> dict[str, Any]:
        raise NotImplementedError

    def mkdir(self, remote_dir: str) -> None:
        raise NotImplementedError

    def list_names(self, remote_dir: str) -> list[str]:
        raise NotImplementedError

    def meta(self, remote_path: str) -> dict[str, Any]:
        raise NotImplementedError

    def upload_file(self, local_file: Path, remote_dir: str) -> dict[str, Any]:
        raise NotImplementedError

    def upload_tree(self, local_dir: Path, remote_parent_dir: str) -> None:
        raise NotImplementedError

    def download_file(self, remote_file: str, local_dest_dir: Path) -> Path:
        raise NotImplementedError


class LocalMockNetdiskBackend(NetdiskBackend):
    """Deterministic filesystem-backed mock of Baidu Netdisk for offline unit tests."""

    def __init__(self, root_dir: Path, bridge_root: str = DEFAULT_BRIDGE_ROOT):
        super().__init__(bridge_root=bridge_root)
        self.root_dir = root_dir.resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def _map(self, remote_path: str) -> Path:
        norm = normalize_remote_path(remote_path)
        target = (self.root_dir / norm.lstrip("/")).resolve()
        if target != self.root_dir and self.root_dir not in target.parents:
            raise SandboxViolationError("Mock path would escape the storage root.")
        return target

    def whoami(self) -> dict[str, Any]:
        return {"authenticated": True, "backend": "mock"}

    def mkdir(self, remote_dir: str) -> None:
        norm = assert_bridge_write_allowed(remote_dir, self.bridge_root)
        self._map(norm).mkdir(parents=True, exist_ok=True)

    def list_names(self, remote_dir: str) -> list[str]:
        target = self._map(remote_dir)
        if not target.exists() or not target.is_dir():
            return []
        return [child.name + ("/" if child.is_dir() else "") for child in sorted(target.iterdir(), key=lambda p: p.name)]

    def meta(self, remote_path: str) -> dict[str, Any]:
        norm = normalize_remote_path(remote_path)
        target = self._map(norm)
        if not target.exists():
            return {"exists": False, "remote_path": norm}
        if target.is_dir():
            return {"exists": True, "type": "dir", "remote_path": norm, "name": target.name}
        md5 = hashlib.md5(target.read_bytes()).hexdigest()
        return {
            "exists": True,
            "type": "file",
            "remote_path": norm,
            "name": target.name,
            "size_bytes": target.stat().st_size,
            "md5": md5,
        }

    def upload_file(self, local_file: Path, remote_dir: str) -> dict[str, Any]:
        norm_dir = assert_bridge_write_allowed(remote_dir, self.bridge_root)
        dest_dir = self._map(norm_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_file, dest_dir / local_file.name)
        return self.meta(f"{norm_dir}/{local_file.name}")

    def upload_tree(self, local_dir: Path, remote_parent_dir: str) -> None:
        norm_parent = assert_bridge_write_allowed(remote_parent_dir, self.bridge_root)
        dest_root = self._map(norm_parent) / local_dir.name
        shutil.copytree(local_dir, dest_root, dirs_exist_ok=True)

    def download_file(self, remote_file: str, local_dest_dir: Path) -> Path:
        norm = normalize_remote_path(remote_file)
        src = self._map(norm)
        if not src.exists() or not src.is_file():
            raise FileNotFoundError(f"Remote file not found in mock netdisk: {norm}")
        local_dest_dir.mkdir(parents=True, exist_ok=True)
        out = local_dest_dir / src.name
        shutil.copy2(src, out)
        return out


class BaiduPCSBackend(NetdiskBackend):
    """Use the configured network settings, WSL paths and bounded retries."""

    def __init__(self, pcs_bin: Path, bridge_root: str = DEFAULT_BRIDGE_ROOT, retries: int = 3):
        super().__init__(bridge_root=bridge_root)
        self.pcs_bin = pcs_bin.resolve()
        self.exe_is_windows = self.pcs_bin.name.lower().endswith(".exe")
        self.retries = max(1, retries)

    def _run(self, args: list[str], *, timeout_sec: int = 120) -> str:
        for attempt in range(self.retries):
            try:
                proc = subprocess.run([str(self.pcs_bin), *args], capture_output=True, timeout=timeout_sec)
                output = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", errors="replace")
                missing = args[0] in ("ls", "meta") and ("31066" in output or "不存在" in output)
                transient = any(word in output.lower() for word in TRANSIENT_NET_KEYWORDS)
                if missing or (proc.returncode == 0 and not transient):
                    return output
                if not transient:
                    raise RuntimeError(f"BaiduPCS-Go {args[0]} failed (exit {proc.returncode}).")
            except subprocess.TimeoutExpired:
                pass
            if attempt + 1 < self.retries:
                time.sleep(2 ** attempt)
        raise RuntimeError(f"BaiduPCS-Go {args[0]} timed out or reported a transient network error.")

    def whoami(self) -> dict[str, Any]:
        if not re.search(r"\buid:\s*[1-9]\d*", self._run(["who"], timeout_sec=30), re.I):
            raise RuntimeError("BaiduPCS-Go is not logged in. Run the safe_login helper.")
        return {"authenticated": True, "backend": "baidupcs-go"}

    def mkdir(self, remote_dir: str) -> None:
        norm = assert_bridge_write_allowed(remote_dir, self.bridge_root)
        out = self._run(["mkdir", norm], timeout_sec=45)
        if "成功" in out or "已存在" in out or "exist" in out.lower():
            return
        if not self.meta(norm).get("exists"):
            raise RuntimeError(f"Could not create the remote directory.")

    def list_names(self, remote_dir: str) -> list[str]:
        norm = normalize_remote_path(remote_dir)
        out = self._run(["ls", norm], timeout_sec=45)
        if "不存在" in out or "31066" in out:
            return []
        names: list[str] = []
        row_re = re.compile(r"^\s*\d+\s+(?:\S+)\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+(.+?)\s*$")
        for line in out.splitlines():
            m = row_re.match(line)
            if m and m.group(1).strip():
                names.append(m.group(1).strip())
        return sorted(names)

    def meta(self, remote_path: str) -> dict[str, Any]:
        norm = normalize_remote_path(remote_path)
        out = self._run(["meta", norm], timeout_sec=45)
        if "不存在" in out or "31066" in out:
            return {"exists": False, "remote_path": norm}
        if "遇到错误" in out:
            raise RuntimeError("Remote metadata lookup failed.")
        t_match = re.search(r"类型\s+(\S+)", out)
        if bool(t_match and "目录" in t_match.group(1)):
            return {"exists": True, "type": "dir", "remote_path": norm, "name": posixpath.basename(norm)}
        size_m = re.search(r"文件大小\s+(\d+)", out)
        md5_m = re.search(r"md5[^\r\n]*?\s+([0-9a-fA-F]{32})", out, re.IGNORECASE)
        fsid_m = re.search(r"fs_id\s+(\d+)", out)
        if not size_m or not md5_m:
            raise RuntimeError("Could not verify file metadata.")
        return {
            "exists": True,
            "type": "file",
            "remote_path": norm,
            "name": posixpath.basename(norm),
            "size_bytes": int(size_m.group(1)) if size_m else None,
            "md5": md5_m.group(1).lower() if md5_m else None,
            "fs_id": fsid_m.group(1) if fsid_m else None,
        }

    def upload_file(self, local_file: Path, remote_dir: str) -> dict[str, Any]:
        if not local_file.exists() or not local_file.is_file():
            raise FileNotFoundError(f"Local file not found: {local_file}")
        norm_dir = assert_bridge_write_allowed(remote_dir, self.bridge_root)
        self.mkdir(norm_dir)
        local_arg = to_windows_path_if_needed(local_file, self.exe_is_windows)
        remote_file = f"{norm_dir}/{local_file.name}"
        from compute_manifest_sha256 import hash_file_dual
        expected_md5, _ = hash_file_dual(local_file)
        for attempt in range(1, self.retries + 1):
            self._run(["upload", local_arg, norm_dir], timeout_sec=600)
            info = self.meta(remote_file)
            if (info.get("exists") and info.get("size_bytes") == local_file.stat().st_size and
                    info.get("md5") == expected_md5):
                return info
            if attempt < self.retries:
                time.sleep(1.5 * attempt)
        raise RuntimeError(f"Remote file verification failed.")

    def upload_tree(self, local_dir: Path, remote_parent_dir: str) -> None:
        if not local_dir.exists() or not local_dir.is_dir():
            raise FileNotFoundError(f"Local directory not found: {local_dir}")
        norm_parent = assert_bridge_write_allowed(remote_parent_dir, self.bridge_root)
        self.mkdir(norm_parent)
        local_arg = to_windows_path_if_needed(local_dir, self.exe_is_windows)
        out = self._run(["upload", local_arg, norm_parent], timeout_sec=1800)
        if not self.meta(f"{norm_parent}/{local_dir.name}").get("exists"):
            raise RuntimeError(f"Remote directory verification failed.")

    def download_file(self, remote_file: str, local_dest_dir: Path) -> Path:
        norm = normalize_remote_path(remote_file)
        local_dest_dir.mkdir(parents=True, exist_ok=True)
        name = posixpath.basename(norm)
        if not name or name in (".", "..") or ":" in name:
            raise SandboxViolationError("Invalid remote filename.")
        expected = local_dest_dir / name
        with tempfile.TemporaryDirectory(dir=local_dest_dir) as td:
            scratch = Path(td)
            self._run(["download", norm, "--saveto", to_windows_path_if_needed(scratch, self.exe_is_windows)], timeout_sec=600)
            hits = [f for f in scratch.rglob("*") if f.name == name and f.is_file() and scratch.resolve() in f.resolve().parents]
            if len(hits) != 1:
                raise RuntimeError("Remote download did not produce exactly one expected file.")
            os.replace(hits[0], expected)
        return expected


def project_paths(project: str, bridge_root: str = DEFAULT_BRIDGE_ROOT) -> dict[str, str]:
    slug = validate_project_slug(project)
    b_root = normalize_bridge_root(bridge_root)
    root = f"{b_root}/{slug}"
    return {
        "slug": slug,
        "bridge_root": b_root,
        "root": root,
        "plan_dir": f"{root}/plan",
        "outbox_agy": f"{root}/outbox_agy",
        "findings_dir": f"{root}/outbox_agy/findings",
        "outbox_dsh": f"{root}/outbox_dsh",
        "heartbeats_dir": f"{root}/outbox_dsh/heartbeats",
        "deliverables_dir": f"{root}/deliverables",
    }


def resolve_cache_dir(project: str, explicit_cache_dir: Path | None, bridge_root: str = DEFAULT_BRIDGE_ROOT) -> Path:
    slug = validate_project_slug(project)
    if explicit_cache_dir is not None:
        base = explicit_cache_dir.resolve()
    else:
        home = Path(os.environ.get("DSH_NETDISK_BRIDGE_HOME") or (Path.home() / ".dsh-netdisk-bridge"))
        bridge_hash = hashlib.sha256(normalize_bridge_root(bridge_root).encode()).hexdigest()[:16]
        base = (home.expanduser() / "cache" / bridge_hash / slug).resolve()
    (base / "events").mkdir(parents=True, exist_ok=True)
    (base / "tmp").mkdir(parents=True, exist_ok=True)
    return base


def staging_tempdir(cache_dir: Path) -> tempfile.TemporaryDirectory[str]:
    tmp_parent = cache_dir / "tmp"
    tmp_parent.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=str(tmp_parent))


def sync_and_fold_state(backend: NetdiskBackend, project: str, cache_dir: Path) -> dict[str, Any]:
    """List both single-writer outboxes, download ONLY unseen event JSONs, and fold deterministic state."""
    p = project_paths(project, backend.bridge_root)
    events_cache = cache_dir / "events"
    events_cache.mkdir(parents=True, exist_ok=True)

    remote_events: list[tuple[int, int, str, str, str]] = []
    for actor_prio, (actor, box_key) in enumerate((("AGY", "outbox_agy"), ("DSH", "outbox_dsh"))):
        box_path = p[box_key]
        for name in backend.list_names(box_path):
            if name.endswith("/"):
                continue
            m = EVENT_FILE_RE.match(name)
            if m:
                if (m[2] == "AGY") != (actor == "AGY"):
                    raise ValueError("Event in wrong role outbox.")
                remote_events.append((int(m.group(1)), actor_prio, name, actor, f"{box_path}/{name}"))

    remote_events.sort(key=lambda item: (item[0], item[1], item[2]))
    downloaded_new = 0
    parsed_events: list[dict[str, Any]] = []

    for seq_num, _, fname, _, remote_full in remote_events:
        cached_file = events_cache / fname
        if not cached_file.exists():
            with staging_tempdir(cache_dir) as td:
                fetched = backend.download_file(remote_full, Path(td))
                json.loads(fetched.read_bytes())
                os.replace(fetched, cached_file)
            downloaded_new += 1
        data = json.loads(cached_file.read_text(encoding="utf-8"))
        match = EVENT_FILE_RE.fullmatch(fname)
        if (data.get("project") != project or data.get("seq") != seq_num or
                data.get("actor") != match[2] or data.get("kind") != match[3]):
            raise ValueError("Event metadata differs from its project, role or filename.")
        scan_for_secrets(data, "remote event")
        data["_filename"] = fname
        data["_seq"] = seq_num
        parsed_events.append(data)

    if not parsed_events:
        raise RuntimeError(
            f"Project '{project}' has no INIT event on Netdisk ({p['outbox_agy']}). Run `init` from Antigravity first."
        )

    state = fold_events(project, p["root"], parsed_events)
    state["_sync_meta"] = {
        "cached_event_count": len(parsed_events),
        "newly_downloaded_events": downloaded_new,
        "local_cache_dir": str(cache_dir),
    }

    atomic_write_text(cache_dir / "handoff_state.json", json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(cache_dir / "HANDOFF_BOARD.md", render_board_markdown(state))
    return state


def fold_events(project: str, remote_root: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    init_ev = events[0]
    if init_ev.get("kind") != "INIT":
        raise RuntimeError(f"Corrupt event stream for '{project}': first event is {init_ev.get('kind')}, expected INIT.")

    cfg = init_ev["config"]
    executor = cfg.get("executor", "dsh").upper()
    if executor not in ("DSH", "CODEX") or init_ev.get("actor") != "AGY":
        raise ValueError("Unsupported executor or initializer.")
    phases: list[str] = list(cfg["phases"])
    gates: list[str] = list(cfg["gates"])
    terminal_verdicts: list[str] = list(cfg.get("terminal_verdicts") or ["FINAL_APPROVED"])
    max_rework = int(cfg.get("max_rework_rounds", 3))

    state: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "project": project,
        "remote_root": remote_root,
        "audit_profile": cfg.get("audit_profile", "balanced"),
        "config": cfg,
        "last_seq": int(init_ev["_seq"]),
        "phase_index": 0,
        "gate_index": 0,
        "phase": phases[0],
        "gate": gates[0],
        "status": "PLAN_READY",
        "executor": executor,
        "active_owner": executor,
        "active_instance_id": None,
        "active_lease_id": None,
        "rework_round": 0,
        "max_rework_rounds": max_rework,
        "approved_artifact_lock": None,
        "executor_submission": None,
        "dsh_submission": None,
        "agy_review": None,
        "blocker": None,
        "milestones": [],
        "updated_at": init_ev.get("timestamp"),
        "history_tail": [],
    }

    if executor == "CODEX":
        state["codex_submission"] = None

    for ev in events:
        seq = int(ev["_seq"])
        kind = ev.get("kind")
        ts = ev.get("timestamp")
        state["last_seq"] = max(state["last_seq"], seq)
        state["updated_at"] = ts
        state["history_tail"].append(
            {"seq": seq, "actor": ev.get("actor"), "kind": kind, "timestamp": ts, "summary": ev.get("summary", "")}
        )
        if len(state["history_tail"]) > 16:
            state["history_tail"] = state["history_tail"][-16:]

        actor = ev.get("actor")
        if actor not in ("AGY", executor):
            raise ValueError("Event role differs from the configured executor.")
        if kind in ("INIT", "VERDICT", "BEGIN_REVIEW") and actor != "AGY":
            raise ValueError("Reviewer event in executor outbox.")
        if kind in ("CLAIM", "SUBMIT", "RESET_TO_CANDIDATE") and actor != executor:
            raise ValueError("Executor event in reviewer outbox.")
        if state["active_owner"] in ("NONE", "USER"):
            continue
        if kind == "INIT":
            continue

        elif kind == "CLAIM":
            if state["active_owner"] != executor:
                continue
            if state["active_lease_id"] and ev["instance_id"] != state["active_instance_id"] and not ev.get("takeover"):
                continue
            state["active_instance_id"] = ev["instance_id"]
            state["active_lease_id"] = ev["lease_id"]
            if state["status"] in ("PLAN_READY", f"{executor}_PAUSED"):
                state["status"] = f"{executor}_WORKING"
                state["active_owner"] = executor

        elif kind == "BLOCK":
            if actor == executor and (not ev.get("lease_id") or ev["lease_id"] != state["active_lease_id"]):
                continue
            state.update(status="BLOCKED_NEEDS_USER", active_owner="USER", blocker=ev["reason"])

        elif kind == "RESET_TO_CANDIDATE":
            if state["active_owner"] != executor or not ev.get("lease_id") or ev["lease_id"] != state["active_lease_id"]:
                continue
            state.update(gate_index=0, gate=gates[0], approved_artifact_lock=None,
                         status=f"{executor}_WORKING", executor_submission=None, dsh_submission=None, agy_review=None)
            if executor == "CODEX":
                state["codex_submission"] = None

        elif kind == "SUBMIT":
            if (state["active_owner"] != executor or not ev.get("lease_id") or ev["lease_id"] != state["active_lease_id"]
                    or ev["gate"] != state["gate"] or ev["phase"] != state["phase"]):
                continue
            gate = ev["gate"]
            ready_map = {
                "CANDIDATE": "READY_FOR_CANDIDATE_REVIEW",
                "FORMAL_CUTOVER": "READY_FOR_FORMAL_REVIEW",
                "TAG_AND_PUSH": "READY_FOR_TAG_REVIEW",
            }
            state["dsh_submission"] = {
                "seq": seq,
                "phase": ev["phase"],
                "gate": gate,
                "commit_sha": ev["commit_sha"],
                "release_manifest_sha256": ev["release_manifest_sha256"],
                "remote_deliverable_dir": ev["remote_deliverable_dir"],
                "remote_manifest_path": ev["remote_manifest_path"],
                "summary": ev.get("summary", ""),
                "submitted_with_lease_id": ev["lease_id"],
                "submitted_by_instance": ev.get("instance_id"),
                "submitted_at": ts,
            }
            state["executor_submission"] = state["dsh_submission"]
            if executor == "CODEX":
                state["codex_submission"] = state["executor_submission"]
            state["status"] = ready_map[gate]
            state["active_owner"] = "ANTIGRAVITY"

        elif kind == "BEGIN_REVIEW":
            if state["active_owner"] == "ANTIGRAVITY":
                state["status"] = "AGY_REVIEWING"

        elif kind == "VERDICT":
            sub = state["executor_submission"]
            if (state["active_owner"] != "ANTIGRAVITY" or not sub or
                    (ev["reviewed_phase"], ev["reviewed_gate"], ev["reviewed_commit_sha"], ev["release_manifest_sha256"])
                    != (sub["phase"], sub["gate"], sub["commit_sha"], sub["release_manifest_sha256"])):
                continue
            verdict = ev["verdict"]
            validate_verdict(state, verdict)
            state["agy_review"] = {
                "seq": seq,
                "verdict": verdict,
                "reviewed_phase": ev["reviewed_phase"],
                "reviewed_gate": ev["reviewed_gate"],
                "reviewed_commit_sha": ev["reviewed_commit_sha"],
                "release_manifest_sha256": ev["release_manifest_sha256"],
                "remote_findings_path": ev.get("remote_findings_path", ""),
                "findings": ev.get("findings", []),
                "audit_locus": ev.get("audit_locus", "standard"),
                "summary": ev.get("summary", ""),
                "reviewed_at": ts,
            }

            if verdict == "CHANGES_REQUESTED":
                state["rework_round"] += 1
                if state["rework_round"] >= max_rework:
                    state["status"] = "BLOCKED_NEEDS_USER"
                    state["active_owner"] = "USER"
                    state["blocker"] = (
                        f"Rework circuit breaker tripped ({state['rework_round']}/{max_rework} rounds) at "
                        f"{state['phase']}/{state['gate']}."
                    )
                else:
                    state["status"] = "CHANGES_REQUESTED"
                    state["active_owner"] = executor

            elif verdict == "BLOCKED_NEEDS_USER":
                state["status"] = "BLOCKED_NEEDS_USER"
                state["active_owner"] = "USER"
                state["blocker"] = ev.get("summary", "Blocked pending user decision.")

            elif verdict in terminal_verdicts:
                state["status"] = verdict
                state["active_owner"] = "NONE"
                state["milestones"].append(
                    {"phase": state["phase"], "gate": state["gate"], "verdict": verdict, "seq": seq, "at": ts}
                )

            else:
                state["milestones"].append(
                    {"phase": state["phase"], "gate": state["gate"], "verdict": verdict, "seq": seq, "at": ts}
                )
                if state["gate"] == "CANDIDATE" and len(gates) > 1:
                    state["approved_artifact_lock"] = {
                        "commit_sha": ev["reviewed_commit_sha"],
                        "release_manifest_sha256": ev["release_manifest_sha256"],
                    }
                next_gate_idx = state["gate_index"] + 1
                if next_gate_idx < len(gates):
                    state["gate_index"] = next_gate_idx
                    state["gate"] = gates[next_gate_idx]
                    state["status"] = verdict
                    state["active_owner"] = executor
                else:
                    next_phase_idx = state["phase_index"] + 1
                    if next_phase_idx < len(phases):
                        state["phase_index"] = next_phase_idx
                        state["phase"] = phases[next_phase_idx]
                        state["gate_index"] = 0
                        state["gate"] = gates[0]
                        state["rework_round"] = 0
                        state["approved_artifact_lock"] = None
                        state["status"] = verdict
                        state["active_owner"] = executor
                    else:
                        state["status"] = terminal_verdicts[0]
                        state["active_owner"] = "NONE"

    return state


def validate_verdict(state: dict[str, Any], verdict: str) -> None:
    cfg = state["config"]
    allowed = {"CHANGES_REQUESTED", "BLOCKED_NEEDS_USER"}
    if state["gate_index"] < len(cfg["gates"]) - 1:
        allowed.add({"CANDIDATE": "CANDIDATE_APPROVED", "FORMAL_CUTOVER": "FORMAL_APPROVED"}[state["gate"]])
    elif state["phase_index"] < len(cfg["phases"]) - 1:
        allowed.add("PHASE_APPROVED")
    else:
        allowed.update(cfg["terminal_verdicts"])
    if verdict not in allowed:
        raise ValueError("Verdict is not valid for the current phase and gate.")


def render_board_markdown(state: dict[str, Any]) -> str:
    sub = state.get("executor_submission") or {}
    rev = state.get("agy_review") or {}
    lines = [
        f"# Netdisk Handoff Board · `{state['project']}`",
        "",
        f"- **Remote Root**: `{state['remote_root']}`",
        f"- **Audit Profile**: `{state.get('audit_profile', 'balanced')}`",
        f"- **Phase / Gate**: `{state['phase']}` / `{state['gate']}`",
        f"- **Status**: `{state['status']}`",
        f"- **Active Owner**: `{state['active_owner']}`",
        f"- **Active executor lease**: `{state.get('active_instance_id')}` (`{state.get('active_lease_id')}`)",
        f"- **Rework Round**: `{state['rework_round']} / {state['max_rework_rounds']}`",
        f"- **Last Seq / Updated**: `{state['last_seq']}` / `{state.get('updated_at')}`",
        "",
        "## Latest executor submission",
        f"- Commit/Version: `{sub.get('commit_sha', '-')}`",
        f"- Manifest SHA-256: `{sub.get('release_manifest_sha256', '-')}`",
        f"- Deliverable Dir: `{sub.get('remote_deliverable_dir', '-')}`",
        f"- Summary: {sub.get('summary', '-')}",
        "",
        "## Latest Antigravity Verdict",
        f"- Verdict: `{rev.get('verdict', '-')}`",
        f"- Audit Locus: `{rev.get('audit_locus', '-')}`",
        f"- Findings Path: `{rev.get('remote_findings_path', '-')}`",
        f"- Summary: {rev.get('summary', '-')}",
        "",
    ]
    return "\n".join(lines)


def publish_event(
    backend: NetdiskBackend,
    project: str,
    cache_dir: Path,
    *,
    actor: str,
    kind: str,
    next_seq: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    scan_for_secrets(payload, context_label=f"{actor}:{kind}")
    p = project_paths(project, backend.bridge_root)
    outbox = p["outbox_agy"] if actor == "AGY" else p["outbox_dsh"]
    fname = f"evt_{next_seq:06d}_{actor}_{kind}.json"

    record = {
        "schema_version": SCHEMA_VERSION,
        "project": project,
        "seq": next_seq,
        "actor": actor,
        "kind": kind,
        "timestamp": now_iso(),
        **payload,
    }
    raw_bytes = (json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

    with staging_tempdir(cache_dir) as td:
        local_tmp = Path(td) / fname
        local_tmp.write_bytes(raw_bytes)
        if backend.meta(f"{outbox}/{fname}").get("exists"):
            raise RuntimeError("Event already exists. Resync the mailbox before retrying.")
        backend.upload_file(local_tmp, outbox)

    return sync_and_fold_state(backend, project, cache_dir)


def build_backend(args: argparse.Namespace) -> NetdiskBackend:
    b_root = normalize_bridge_root(getattr(args, "bridge_root", None))
    if getattr(args, "mock_netdisk_dir", None):
        return LocalMockNetdiskBackend(Path(args.mock_netdisk_dir), bridge_root=b_root)
    pcs_bin = discover_pcs_binary(getattr(args, "pcs_bin", None))
    return BaiduPCSBackend(pcs_bin, bridge_root=b_root)


def cmd_whoami(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    print(json.dumps(backend.whoami(), ensure_ascii=False, indent=2))
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    p = project_paths(slug, backend.bridge_root)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)

    existing = [n for n in backend.list_names(p["outbox_agy"]) if EVENT_FILE_RE.match(n)]
    if existing:
        raise RuntimeError(
            f"Project '{slug}' already exists at {p['root']} ({len(existing)} AGY events). Choose a new --project slug."
        )

    phases = [x.strip() for x in args.phases.split(",") if x.strip()]
    gates = [x.strip() for x in args.gates.split(",") if x.strip()]
    if not phases:
        raise ValueError("At least one phase is required.")
    if not gates or gates[0] != "CANDIDATE" or gates != [g for g in VALID_GATES if g in gates]:
        raise ValueError("Gates must start with CANDIDATE and follow release order.")
    for g in gates:
        if g not in VALID_GATES:
            raise ValueError(f"Unsupported gate '{g}'. Valid gates: {VALID_GATES}")
    terminals = [x.strip() for x in args.terminal_verdicts.split(",") if x.strip()] or ["FINAL_APPROVED"]
    ro_sources = [normalize_remote_path(x) for x in args.readonly_sources.split(",") if x.strip()]

    plan_file = Path(args.plan_path).resolve()
    if not plan_file.exists() or not plan_file.is_file():
        raise FileNotFoundError(f"PLAN file not found: {plan_file}")
    scan_for_secrets(plan_file.read_text(encoding="utf-8"), context_label="PLAN.md")

    for d in (
        p["root"],
        p["plan_dir"],
        p["outbox_agy"],
        p["findings_dir"],
        p["outbox_dsh"],
        p["heartbeats_dir"],
        p["deliverables_dir"],
    ):
        backend.mkdir(d)

    cached = [item for item in (cache_dir / "events").iterdir() if EVENT_FILE_RE.fullmatch(item.name)]
    if cached and not args.force_new:
        raise ValueError("Choose an empty cache directory or specify --force-new for this project's cache.")
    for item in cached:
        if json.loads(item.read_bytes()).get("project") != slug:
            raise ValueError("Cache belongs to another project.")
    for item in cached:
        item.unlink()

    with staging_tempdir(cache_dir) as td:
        canonical_plan = Path(td) / "PLAN.md"
        shutil.copy2(plan_file, canonical_plan)
        backend.upload_file(canonical_plan, p["plan_dir"])

    cfg = {
        "project": slug,
        "bridge_root": p["bridge_root"],
        "executor": args.executor,
        "audit_profile": args.audit_profile,
        "phases": phases,
        "gates": gates,
        "terminal_verdicts": terminals,
        "max_rework_rounds": args.max_rework_rounds,
        "readonly_netdisk_sources": ro_sources,
        "remote_plan_path": f"{p['plan_dir']}/PLAN.md",
        "created_at": now_iso(),
    }
    with staging_tempdir(cache_dir) as td:
        cfg_path = Path(td) / "project_config.json"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        backend.upload_file(cfg_path, p["root"])

    state = publish_event(
        backend,
        slug,
        cache_dir,
        actor="AGY",
        kind="INIT",
        next_seq=1,
        payload={"config": cfg, "summary": f"Initialized project '{slug}' (profile={args.audit_profile})."},
    )
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_pull_plan(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    p = project_paths(slug, backend.bridge_root)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)
    state = sync_and_fold_state(backend, slug, cache_dir)

    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with staging_tempdir(cache_dir) as td:
        dl = backend.download_file(f"{p['plan_dir']}/PLAN.md", Path(td))
        shutil.copy2(dl, out_path)

    print(
        json.dumps(
            {
                "project": slug,
                "plan_saved_to": str(out_path),
                "audit_profile": state.get("audit_profile", "balanced"),
                "phase": state["phase"],
                "gate": state["gate"],
                "status": state["status"],
                "config": state["config"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)
    print(json.dumps(sync_and_fold_state(backend, slug, cache_dir), ensure_ascii=False, indent=2))
    return 0


def cmd_claim(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)
    state = sync_and_fold_state(backend, slug, cache_dir)

    executor = state["executor"]
    if args.actor and args.actor.upper() != executor:
        raise ValueError("Claim actor differs from the configured executor.")
    if state["active_owner"] != executor:
        raise RuntimeError("Executor cannot claim during review or after a terminal verdict.")
    curr_inst = state.get("active_instance_id")
    curr_lease = state.get("active_lease_id")
    if curr_lease and curr_inst != args.instance_id and not args.takeover:
        raise RuntimeError("Writer lease is held by another instance. Use --takeover for a stale session.")

    if curr_inst == args.instance_id and curr_lease:
        print(json.dumps({"project": slug, "instance_id": curr_inst, "lease_id": curr_lease,
                          "phase": state["phase"], "gate": state["gate"], "status": state["status"],
                          "active_owner": executor}))
        return 0
    new_lease = f"lease_{uuid.uuid4().hex[:12]}"
    updated = publish_event(
        backend,
        slug,
        cache_dir,
        actor=state["executor"],
        kind="CLAIM",
        next_seq=int(state["last_seq"]) + 1,
        payload={
            "instance_id": args.instance_id,
            "lease_id": new_lease,
            "takeover": bool(args.takeover),
            "summary": f"{executor} instance claimed the writer lease.",
        },
    )
    print(
        json.dumps(
            {
                "project": slug,
                "instance_id": args.instance_id,
                "lease_id": new_lease,
                "phase": updated["phase"],
                "gate": updated["gate"],
                "status": updated["status"],
                "active_owner": updated["active_owner"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_heartbeat(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)
    state = sync_and_fold_state(backend, slug, cache_dir)

    if state.get("active_lease_id") != args.lease_id:
        raise FencingTokenExpiredError(
            "FENCING_TOKEN_EXPIRED: Writer lease is no longer active."
        )
    if state["active_owner"] != state["executor"]:
        raise RuntimeError("Heartbeats require an active writer turn.")
    scan_for_secrets(args.note, context_label="heartbeat note")
    p = project_paths(slug, backend.bridge_root)
    hb = {
        "project": slug,
        "lease_id": args.lease_id,
        "instance_id": state.get("active_instance_id"),
        "phase": state["phase"],
        "gate": state["gate"],
        "note": args.note,
        "timestamp": now_iso(),
    }
    with staging_tempdir(cache_dir) as td:
        f = Path(td) / f"hb_{args.lease_id}.json"
        f.write_text(json.dumps(hb, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        backend.upload_file(f, p["heartbeats_dir"])
    print(json.dumps(hb, ensure_ascii=False, indent=2))
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    p = project_paths(slug, backend.bridge_root)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)
    state = sync_and_fold_state(backend, slug, cache_dir)

    if state.get("active_lease_id") != args.lease_id:
        raise FencingTokenExpiredError(
            "FENCING_TOKEN_EXPIRED: Writer lease is no longer active."
        )
    if state["active_owner"] != state["executor"]:
        raise RuntimeError(f"Cannot submit while active_owner is '{state['active_owner']}' (status={state['status']}).")
    if args.phase != state["phase"] or args.gate != state["gate"]:
        raise RuntimeError(
            f"Phase/Gate mismatch: submitting {args.phase}/{args.gate}, expected {state['phase']}/{state['gate']}."
        )

    manifest_sha = args.release_manifest_sha256.strip().lower()
    if not HEX_SHA256.match(manifest_sha):
        raise ValueError("--release-manifest-sha256 must be a 64-char lowercase hex SHA-256.")

    lock = state.get("approved_artifact_lock")
    if lock and args.gate in ("FORMAL_CUTOVER", "TAG_AND_PUSH"):
        if args.commit_sha != lock["commit_sha"] or manifest_sha != lock["release_manifest_sha256"]:
            raise RuntimeError(
                f"Artifact lock violation on {args.gate}: must match CANDIDATE_APPROVED commit/manifest {lock}."
            )

    remote_deliv = assert_bridge_write_allowed(args.remote_deliverable_dir, backend.bridge_root)
    remote_manifest = assert_bridge_write_allowed(args.remote_manifest_path, backend.bridge_root)
    if not remote_deliv.startswith(p["deliverables_dir"] + "/"):
        raise SandboxViolationError(f"Deliverable dir '{remote_deliv}' must stay inside '{p['root']}/'.")
    if not remote_manifest.startswith(remote_deliv + "/"):
        raise SandboxViolationError(f"Manifest path '{remote_manifest}' must stay inside '{p['root']}/'.")

    scan_for_secrets(args.summary, context_label="submit summary")

    if args.upload_dir:
        local_up = Path(args.upload_dir).resolve()
        if local_up.name != posixpath.basename(remote_deliv):
            raise ValueError("Uploaded directory name must match the remote deliverable directory.")
        parent_remote = posixpath.dirname(remote_deliv.rstrip("/"))
        if not local_up.is_dir() or any(item.is_symlink() for item in local_up.rglob("*")):
            raise ValueError("Upload a regular directory without linked entries.")
        backend.upload_tree(local_up, parent_remote)

    m_info = backend.meta(remote_manifest)
    if not m_info.get("exists") or m_info.get("type") != "file":
        raise RuntimeError(
            f"ATOMIC_SUBMIT_BLOCKED: Remote manifest '{remote_manifest}' not found on Baidu Netdisk. "
            "Upload all deliverables and manifest.json BEFORE calling submit."
        )

    with staging_tempdir(cache_dir) as td:
        observed = backend.download_file(remote_manifest, Path(td))
        if hashlib.sha256(observed.read_bytes()).hexdigest() != manifest_sha:
            raise ValueError("Remote manifest does not match the submitted SHA-256.")

    updated = publish_event(
        backend,
        slug,
        cache_dir,
        actor=state["executor"],
        kind="SUBMIT",
        next_seq=int(state["last_seq"]) + 1,
        payload={
            "phase": args.phase,
            "gate": args.gate,
            "lease_id": args.lease_id,
            "instance_id": state.get("active_instance_id"),
            "commit_sha": args.commit_sha.strip(),
            "release_manifest_sha256": manifest_sha,
            "remote_deliverable_dir": remote_deliv,
            "remote_manifest_path": remote_manifest,
            "remote_manifest_size_bytes": m_info.get("size_bytes"),
            "remote_manifest_md5": m_info.get("md5"),
            "summary": args.summary.strip(),
        },
    )
    print(json.dumps(updated, ensure_ascii=False, indent=2))
    return 0


def cmd_agy_check(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)
    state = sync_and_fold_state(backend, slug, cache_dir)

    terminals = set(state["config"].get("terminal_verdicts") or ["FINAL_APPROVED"])
    status = state["status"]
    owner = state["active_owner"]

    if status in terminals or status == "BLOCKED_NEEDS_USER":
        action = "TERMINAL_STOP"
    elif owner == "ANTIGRAVITY" and status in (
        "READY_FOR_CANDIDATE_REVIEW",
        "READY_FOR_FORMAL_REVIEW",
        "READY_FOR_TAG_REVIEW",
        "AGY_REVIEWING",
    ):
        action = "REVIEW_REQUIRED"
    else:
        action = "NO_OP"

    print(f"ACTION={action}")
    print(
        json.dumps(
            {
                "action": action,
                "project": slug,
                "audit_profile": state.get("audit_profile", "balanced"),
                "phase": state["phase"],
                "gate": state["gate"],
                "status": status,
                "active_owner": owner,
                "rework_round": state["rework_round"],
                "last_seq": state["last_seq"],
                "newly_downloaded_events": state["_sync_meta"]["newly_downloaded_events"],
                "executor_submission": state.get("executor_submission"),
                "dsh_submission": state.get("dsh_submission"),
                **({"codex_submission": state["codex_submission"]} if state["executor"] == "CODEX" else {}),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_agy_begin_review(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)
    state = sync_and_fold_state(backend, slug, cache_dir)

    if state["active_owner"] != "ANTIGRAVITY":
        raise RuntimeError(f"No pending review for Antigravity (status={state['status']}, owner={state['active_owner']}).")
    if state["status"] == "AGY_REVIEWING":
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0

    updated = publish_event(
        backend,
        slug,
        cache_dir,
        actor="AGY",
        kind="BEGIN_REVIEW",
        next_seq=int(state["last_seq"]) + 1,
        payload={"phase": state["phase"], "gate": state["gate"], "summary": "Antigravity started 3-tier audit."},
    )
    print(json.dumps(updated, ensure_ascii=False, indent=2))
    return 0


def cmd_agy_verdict(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    cache_dir = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)
    state = sync_and_fold_state(backend, slug, cache_dir)
    p = project_paths(slug, backend.bridge_root)

    if state["active_owner"] != "ANTIGRAVITY":
        raise RuntimeError(f"Cannot record verdict when active_owner is '{state['active_owner']}'.")
    sub = state.get("executor_submission")
    if not sub:
        raise RuntimeError("No dsh_submission found to review.")

    rev_commit = args.reviewed_commit.strip()
    rev_manifest = args.release_manifest_sha256.strip().lower()
    if rev_commit != sub["commit_sha"] or rev_manifest != sub["release_manifest_sha256"]:
        raise RuntimeError(
            f"Cryptographic binding mismatch! Verdict targets ({rev_commit}, {rev_manifest}), "
            f"but active submission is ({sub['commit_sha']}, {sub['release_manifest_sha256']})."
        )

    validate_verdict(state, args.verdict)
    findings_list: list[Any] = []
    remote_findings_path = ""
    next_seq = int(state["last_seq"]) + 1

    if args.findings_file:
        ff = Path(args.findings_file).resolve()
        raw_findings = json.loads(ff.read_text(encoding="utf-8"))
        scan_for_secrets(raw_findings, context_label="findings_file")
        findings_list = raw_findings if isinstance(raw_findings, list) else raw_findings.get("findings", [raw_findings])
        with staging_tempdir(cache_dir) as td:
            dest_f = Path(td) / f"findings_seq_{next_seq:06d}.json"
            dest_f.write_text(json.dumps(findings_list, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            backend.upload_file(dest_f, p["findings_dir"])
            remote_findings_path = f"{p['findings_dir']}/{dest_f.name}"

    if args.verdict == "CHANGES_REQUESTED" and not findings_list and not args.summary.strip():
        raise ValueError("CHANGES_REQUESTED requires actionable findings (--findings-file) or detailed --summary.")

    updated = publish_event(
        backend,
        slug,
        cache_dir,
        actor="AGY",
        kind="VERDICT",
        next_seq=next_seq,
        payload={
            "verdict": args.verdict,
            "reviewed_phase": sub["phase"],
            "reviewed_gate": sub["gate"],
            "reviewed_commit_sha": rev_commit,
            "release_manifest_sha256": rev_manifest,
            "remote_findings_path": remote_findings_path,
            "findings": findings_list,
            "audit_locus": args.audit_locus,
            "summary": args.summary.strip(),
        },
    )
    print(json.dumps(updated, ensure_ascii=False, indent=2))
    return 0


def cmd_control_event(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    slug = validate_project_slug(args.project)
    cache = resolve_cache_dir(slug, args.cache_dir, backend.bridge_root)
    state = sync_and_fold_state(backend, slug, cache)
    reset = args.subcommand == "reset-to-candidate"
    actor = state["executor"] if reset else args.actor
    if actor != "ANTIGRAVITY":
        if actor != state["executor"]:
            raise ValueError("Wrong executor for this project.")
        if not args.lease_id or state["active_lease_id"] != args.lease_id:
            raise FencingTokenExpiredError("FENCING_TOKEN_EXPIRED: Writer lease is no longer active.")
    if state["active_owner"] in ("NONE", "USER") or (reset and state["active_owner"] != actor):
        raise ValueError("Action is not valid in the current state.")
    reason = args.reason.strip()
    if not reason:
        raise ValueError("Provide a reason.")
    data = {"reason": reason, "summary": reason}
    if actor != "ANTIGRAVITY":
        data["lease_id"] = args.lease_id
    updated = publish_event(backend, slug, cache, actor="AGY" if actor == "ANTIGRAVITY" else actor,
                            kind="RESET_TO_CANDIDATE" if reset else "BLOCK",
                            next_seq=state["last_seq"] + 1, payload=data)
    print(json.dumps(updated, ensure_ascii=False, indent=2))
    return 0


def cmd_meta(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    print(json.dumps(backend.meta(args.remote_path), ensure_ascii=False, indent=2))
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    out = backend.download_file(args.remote_path, Path(args.dest_dir).resolve())
    print(json.dumps({"downloaded_to": str(out), "size_bytes": out.stat().st_size}, ensure_ascii=False, indent=2))
    return 0


def cmd_push(args: argparse.Namespace) -> int:
    backend = build_backend(args)
    local_p = Path(args.local_path).resolve()
    remote_dir = assert_bridge_write_allowed(args.remote_dir, backend.bridge_root)
    rel = remote_dir[len(backend.bridge_root) + 1:].split("/")
    slug = validate_project_slug(args.project or rel[0])
    if rel[0] != slug or len(rel) < 2 or rel[1] != "deliverables":
        raise SandboxViolationError("SANDBOX_VIOLATION: Push must stay inside this project's deliverables.")
    if local_p.is_dir():
        if any(item.is_symlink() for item in local_p.rglob("*")):
            raise ValueError("Upload a regular directory without linked entries.")
        backend.upload_tree(local_p, remote_dir)
        print(json.dumps({"uploaded_tree": str(local_p), "remote_parent_dir": remote_dir}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(backend.upload_file(local_p, remote_dir), ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Split-outbox Baidu Netdisk handoff controller.")
    common = argparse.ArgumentParser(add_help=False)
    for name, datatype, default, description in (
        ("--project", str, "", "Project slug."),
        ("--bridge-root", str, None, "Dedicated remote root."),
        ("--cache-dir", Path, None, "Optional local event cache."),
        ("--pcs-bin", str, None, "BaiduPCS-Go executable."),
        ("--mock-netdisk-dir", str, None, "Offline storage for tests."),
    ):
        parser.add_argument(name, type=datatype, default=default, help=description)
        common.add_argument(name, type=datatype, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="subcommand", required=True)

    sub.add_parser("whoami", parents=[common], help="Check the active BaiduPCS-Go session.")

    p_init = sub.add_parser("init", parents=[common], help="Initialize <bridge_root>/<project>/ split outboxes (Antigravity).")
    p_init.add_argument("--executor", choices=("dsh", "codex"), default="dsh")
    p_init.add_argument("--plan-path", required=True, help="Local path to PLAN.md to publish to Netdisk.")
    p_init.add_argument("--phases", default="PHASE_1", help="Comma-separated phase names.")
    p_init.add_argument("--gates", default="CANDIDATE", help="Comma-separated gates (default: CANDIDATE).")
    p_init.add_argument(
        "--audit-profile",
        default="balanced",
        choices=VALID_AUDIT_PROFILES,
        help="Verification resource profile: 'balanced' (full pull & re-run) or 'light-controller' (0-download meta + light pull).",
    )
    p_init.add_argument("--readonly-sources", default="", help="Comma-separated read-only Netdisk source dirs.")
    p_init.add_argument("--terminal-verdicts", default="FINAL_APPROVED", help="Comma-separated terminal verdicts.")
    p_init.add_argument("--max-rework-rounds", type=int, default=3)
    p_init.add_argument("--force-new", action="store_true", help="Reset local cache if re-initializing.")

    p_plan = sub.add_parser("pull-plan", parents=[common], help="Download PLAN.md from Netdisk (dsh).")
    p_plan.add_argument("--out", required=True, help="Local destination file path for PLAN.md.")

    sub.add_parser("status", parents=[common], help="Sync unseen outbox events and print folded state JSON.")

    p_claim = sub.add_parser("claim", parents=[common], help="Claim an exclusive fencing lease (dsh).")
    p_claim.add_argument("--actor", choices=("dsh", "codex"), default=None)
    p_claim.add_argument("--instance-id", required=True, help="Unique dsh session identifier.")
    p_claim.add_argument("--takeover", action="store_true", help="Supersede an existing stale lease.")

    p_hb = sub.add_parser("heartbeat", parents=[common], help="Publish liveness heartbeat during long runs (dsh).")
    p_hb.add_argument("--lease-id", required=True)
    p_hb.add_argument("--note", default="working")

    p_sub = sub.add_parser("submit", parents=[common], help="Atomically submit verified Netdisk deliverables for review (dsh).")
    p_sub.add_argument("--phase", required=True)
    p_sub.add_argument("--gate", default="CANDIDATE", choices=VALID_GATES)
    p_sub.add_argument("--lease-id", required=True)
    p_sub.add_argument("--commit", "--commit-sha", dest="commit_sha", required=True)
    p_sub.add_argument("--release-manifest-sha256", required=True)
    p_sub.add_argument("--remote-deliverable-dir", required=True)
    p_sub.add_argument("--remote-manifest-path", required=True)
    p_sub.add_argument("--upload-dir", default="", help="Optional local deliverable folder to upload first.")
    p_sub.add_argument("--summary", required=True)

    sub.add_parser("agy-check", parents=[common], help="Zero-download 10-min patrol status check (Antigravity).")
    sub.add_parser("agy-begin-review", parents=[common], help="Mark submission as AGY_REVIEWING (Antigravity).")

    p_ver = sub.add_parser("agy-verdict", parents=[common], help="Publish cryptographically bound audit verdict (Antigravity).")
    p_ver.add_argument("--verdict", required=True)
    p_ver.add_argument("--reviewed-commit", required=True)
    p_ver.add_argument("--release-manifest-sha256", required=True)
    p_ver.add_argument("--findings-file", default="", help="Optional local JSON findings file to upload first.")
    p_ver.add_argument("--audit-locus", default="standard-3tier")
    p_ver.add_argument("--summary", required=True)

    p_reset = sub.add_parser("reset-to-candidate", parents=[common])
    p_reset.add_argument("--lease-id", required=True)
    p_reset.add_argument("--reason", required=True)
    p_block = sub.add_parser("block", parents=[common])
    p_block.add_argument("--actor", type=str.upper, choices=("DSH", "CODEX", "ANTIGRAVITY"), required=True)
    p_block.add_argument("--lease-id")
    p_block.add_argument("--reason", required=True)
    p_meta = sub.add_parser("meta", parents=[common], help="Zero-download remote Netdisk file size & MD5 check.")
    p_meta.add_argument("--remote-path", required=True)

    p_pull = sub.add_parser("pull", parents=[common], help="Download a single file from Netdisk to local dir.")
    p_pull.add_argument("--remote-path", required=True)
    p_pull.add_argument("--dest-dir", required=True)

    p_push = sub.add_parser("push", parents=[common], help="Upload file or folder strictly inside <bridge_root>/<project>/.")
    p_push.add_argument("--local-path", required=True)
    p_push.add_argument("--remote-dir", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    # argparse normally treats an option-shaped summary as a flag. Bind only this
    # literal-value case, leaving mailbox flags and their precedence to argparse.
    for index in range(len(raw_argv) - 1):
        if raw_argv[index] == "--summary" and raw_argv[index + 1] == "--project":
            raw_argv[index:index + 2] = ["--summary=" + raw_argv[index + 1]]
            break
    args = parser.parse_args(raw_argv)

    dispatch = {
        "whoami": cmd_whoami,
        "init": cmd_init,
        "pull-plan": cmd_pull_plan,
        "status": cmd_status,
        "claim": cmd_claim,
        "heartbeat": cmd_heartbeat,
        "submit": cmd_submit,
        "agy-check": cmd_agy_check,
        "agy-begin-review": cmd_agy_begin_review,
        "agy-verdict": cmd_agy_verdict,
        "reset-to-candidate": cmd_control_event,
        "block": cmd_control_event,
        "meta": cmd_meta,
        "pull": cmd_pull,
        "push": cmd_push,
    }
    try:
        if args.project and args.subcommand not in ("meta", "pull", "push", "whoami"):
            cache = resolve_cache_dir(args.project, args.cache_dir, normalize_bridge_root(args.bridge_root))
            with mailbox_lock(cache):
                return dispatch[args.subcommand](args)
        return dispatch[args.subcommand](args)
    except FencingTokenExpiredError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 3
    except (SandboxViolationError, CredentialLeakError, ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
