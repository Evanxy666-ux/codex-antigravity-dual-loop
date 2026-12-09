#!/usr/bin/env python3
"""Unit tests for the universal split-outbox Baidu Netdisk handoff controller and waiter."""

from __future__ import annotations

import io
import json
from pathlib import Path
import re
import os
from unittest import mock
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import compute_manifest_sha256  # noqa: E402
import netdisk_handoff_ctl as ctl  # noqa: E402
import wait_for_agy_verdict as waiter  # noqa: E402


def run_ctl(argv: list[str]) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = ctl.main(argv)
    return rc, out_buf.getvalue(), err_buf.getvalue()


def run_waiter(argv: list[str]) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = waiter.main(argv)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class UniversalNetdiskLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.netdisk = self.root / "mock_netdisk"
        self.agy_cache = self.root / "node_a_agy_cache"
        self.dsh_cache = self.root / "node_b_dsh_cache"
        self.node_a_ws = self.root / "node_a_ws"
        self.node_b_ws = self.root / "node_b_ws"
        self.node_a_ws.mkdir()
        self.node_b_ws.mkdir()

        self.plan_file = self.node_a_ws / "PLAN.md"
        self.plan_file.write_text("# Universal Project Plan\n- Phase 1: Core build\n- Phase 2: Release\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _agy(self, *args: str) -> tuple[int, str, str]:
        return run_ctl([*args, "--mock-netdisk-dir", str(self.netdisk), "--cache-dir", str(self.agy_cache)])

    def _dsh(self, *args: str) -> tuple[int, str, str]:
        return run_ctl([*args, "--mock-netdisk-dir", str(self.netdisk), "--cache-dir", str(self.dsh_cache)])

    def _make_deliverable(self, folder_name: str, content: str, commit: str) -> tuple[Path, str]:
        d = self.node_b_ws / folder_name
        d.mkdir(parents=True, exist_ok=True)
        (d / "result.json").write_text(json.dumps({"result": content}), encoding="utf-8")
        manifest_path = d / "manifest.json"
        manifest_bytes, digest = compute_manifest_sha256.build_manifest(
            [d], commit=commit, label=folder_name, exclude_file=manifest_path
        )
        manifest_path.write_bytes(manifest_bytes)
        return d, digest

    def test_full_two_phase_lifecycle_with_profiles_and_zero_download_noop(self) -> None:
        rc, out, err = run_ctl(
            [
                "--project",
                "sample-app",
                "--mock-netdisk-dir",
                str(self.netdisk),
                "--cache-dir",
                str(self.agy_cache),
                "init",
                "--plan-path",
                str(self.plan_file),
                "--phases",
                "PHASE_1,PHASE_2",
                "--gates",
                "CANDIDATE",
                "--audit-profile",
                "light-controller",
            ]
        )
        self.assertEqual(rc, 0, err)
        st = json.loads(out)
        self.assertEqual(st["status"], "PLAN_READY")
        self.assertEqual(st["audit_profile"], "light-controller")

        rc, out, _ = self._agy("agy-check", "--project", "sample-app")
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("ACTION=NO_OP"))
        self.assertEqual(json.loads(out.split("\n", 1)[1])["newly_downloaded_events"], 0)

        pulled_plan = self.node_b_ws / "pulled_PLAN.md"
        rc, out, err = self._dsh("pull-plan", "--project", "sample-app", "--out", str(pulled_plan))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["audit_profile"], "light-controller")

        rc, out, err = self._dsh("claim", "--project", "sample-app", "--instance-id", "dsh-worker-1")
        self.assertEqual(rc, 0, err)
        lease_id = json.loads(out)["lease_id"]

        d1, sha1 = self._make_deliverable("p1_r1", "draft_v1", "v1.0-r1")
        rc, _, err = self._dsh(
            "submit",
            "--project",
            "sample-app",
            "--phase",
            "PHASE_1",
            "--gate",
            "CANDIDATE",
            "--lease-id",
            lease_id,
            "--commit",
            "v1.0-r1",
            "--release-manifest-sha256",
            sha1,
            "--upload-dir",
            str(d1),
            "--remote-deliverable-dir",
            "/agent_bridge/sample-app/deliverables/p1_r1",
            "--remote-manifest-path",
            "/agent_bridge/sample-app/deliverables/p1_r1/manifest.json",
            "--summary",
            "Phase 1 initial build",
        )
        self.assertEqual(rc, 0, err)

        rc, out, err = self._agy("agy-check", "--project", "sample-app")
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith("ACTION=REVIEW_REQUIRED"))

        rc, meta_out, _ = self._agy("meta", "--remote-path", "/agent_bridge/sample-app/deliverables/p1_r1/result.json")
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(meta_out)["exists"])

        self._agy("agy-begin-review", "--project", "sample-app")
        findings_f = self.node_a_ws / "findings.json"
        findings_f.write_text(json.dumps([{"tier": 2, "issue": "Add edge-case test"}]), encoding="utf-8")
        rc, _, err = self._agy(
            "agy-verdict",
            "--project",
            "sample-app",
            "--verdict",
            "CHANGES_REQUESTED",
            "--reviewed-commit",
            "v1.0-r1",
            "--release-manifest-sha256",
            sha1,
            "--findings-file",
            str(findings_f),
            "--summary",
            "Missing edge-case test",
        )
        self.assertEqual(rc, 0, err)

        rc, w_out, w_err = run_waiter(
            [
                "--project",
                "sample-app",
                "--lease-id",
                lease_id,
                "--mock-netdisk-dir",
                str(self.netdisk),
                "--cache-dir",
                str(self.dsh_cache),
                "--poll-sec",
                "0.05",
                "--timeout-sec",
                "2",
            ]
        )
        self.assertEqual(rc, 0, w_err)
        self.assertTrue(w_out.startswith("WAIT_RESULT=VERDICT_RECEIVED"))

        d1_fix, sha1_fix = self._make_deliverable("p1_r2", "fixed", "v1.0-r2")
        self._dsh(
            "submit",
            "--project",
            "sample-app",
            "--phase",
            "PHASE_1",
            "--gate",
            "CANDIDATE",
            "--lease-id",
            lease_id,
            "--commit-sha",
            "v1.0-r2",
            "--release-manifest-sha256",
            sha1_fix,
            "--upload-dir",
            str(d1_fix),
            "--remote-deliverable-dir",
            "/agent_bridge/sample-app/deliverables/p1_r2",
            "--remote-manifest-path",
            "/agent_bridge/sample-app/deliverables/p1_r2/manifest.json",
            "--summary",
            "Added edge-case test",
        )
        rc, v_out, err = self._agy(
            "agy-verdict",
            "--project",
            "sample-app",
            "--verdict",
            "PHASE_APPROVED",
            "--reviewed-commit",
            "v1.0-r2",
            "--release-manifest-sha256",
            sha1_fix,
            "--summary",
            "Phase 1 clean",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(v_out)["phase"], "PHASE_2")

        d2, sha2 = self._make_deliverable("p2_r1", "final", "v2.0")
        self._dsh(
            "submit",
            "--project",
            "sample-app",
            "--phase",
            "PHASE_2",
            "--gate",
            "CANDIDATE",
            "--lease-id",
            lease_id,
            "--commit-sha",
            "v2.0",
            "--release-manifest-sha256",
            sha2,
            "--upload-dir",
            str(d2),
            "--remote-deliverable-dir",
            "/agent_bridge/sample-app/deliverables/p2_r1",
            "--remote-manifest-path",
            "/agent_bridge/sample-app/deliverables/p2_r1/manifest.json",
            "--summary",
            "Phase 2 complete",
        )
        rc, final_out, err = self._agy(
            "agy-verdict",
            "--project",
            "sample-app",
            "--verdict",
            "FINAL_APPROVED",
            "--reviewed-commit",
            "v2.0",
            "--release-manifest-sha256",
            sha2,
            "--summary",
            "All 3 tiers passed",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(final_out)["status"], "FINAL_APPROVED")

    def test_fencing_lease_takeover_blocks_stale_session_with_exit_3(self) -> None:
        self._agy("init", "--project", "fence-test", "--plan-path", str(self.plan_file))
        _, out1, _ = self._dsh("claim", "--project", "fence-test", "--instance-id", "dsh-old")
        old_lease = json.loads(out1)["lease_id"]

        rc_fail, _, _ = self._dsh("claim", "--project", "fence-test", "--instance-id", "dsh-new")
        self.assertEqual(rc_fail, 2)

        rc_ok, out2, _ = self._dsh("claim", "--project", "fence-test", "--instance-id", "dsh-new", "--takeover")
        self.assertEqual(rc_ok, 0)
        self.assertNotEqual(old_lease, json.loads(out2)["lease_id"])

        rc_hb, _, err_hb = self._dsh("heartbeat", "--project", "fence-test", "--lease-id", old_lease)
        self.assertEqual(rc_hb, 3)
        self.assertIn("FENCING_TOKEN_EXPIRED", err_hb)

    def test_custom_bridge_root_and_sandbox_and_secret_guards(self) -> None:
        rc_init, _, err_init = self._agy(
            "init", "--project", "sec-test", "--bridge-root", "/team_bridge", "--plan-path", str(self.plan_file)
        )
        self.assertEqual(rc_init, 0, err_init)
        _, out1, _ = self._dsh("claim", "--project", "sec-test", "--bridge-root", "/team_bridge", "--instance-id", "w1")
        lease_id = json.loads(out1)["lease_id"]

        dummy = self.node_b_ws / "a.txt"
        dummy.write_text("hi", encoding="utf-8")
        rc, _, err = self._dsh(
            "push", "--bridge-root", "/team_bridge", "--local-path", str(dummy), "--remote-dir", "/agent_bridge/other"
        )
        self.assertEqual(rc, 2)
        self.assertIn("SANDBOX_VIOLATION", err)

        d, sha = self._make_deliverable("sec_r1", "ok", "v1")
        rc_leak, _, err_leak = self._dsh(
            "submit",
            "--project",
            "sec-test",
            "--bridge-root",
            "/team_bridge",
            "--phase",
            "PHASE_1",
            "--gate",
            "CANDIDATE",
            "--lease-id",
            lease_id,
            "--commit-sha",
            "v1",
            "--release-manifest-sha256",
            sha,
            "--upload-dir",
            str(d),
            "--remote-deliverable-dir",
            "/team_bridge/sec-test/deliverables/sec_r1",
            "--remote-manifest-path",
            "/team_bridge/sec-test/deliverables/sec_r1/manifest.json",
            "--summary",
            "BDUSS=" + ("x" * 24),
        )
        self.assertEqual(rc_leak, 2)
        self.assertIn("CREDENTIAL_LEAK_BLOCKED", err_leak)

    def test_codex_gates_reset_and_waiter(self) -> None:
        box = ["--project", "patch", "--mock-netdisk-dir", str(self.netdisk),
               "--cache-dir", str(self.dsh_cache)]
        rc, out, err = run_ctl([*box, "init", "--executor", "codex", "--plan-path", str(self.plan_file),
                                "--gates", "CANDIDATE,TAG_AND_PUSH"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["active_owner"], "CODEX")
        self.assertEqual(run_ctl(["claim", *box, "--actor", "dsh", "--instance-id", "wrong"])[0], 2)
        rc, out, err = run_ctl(["claim", *box, "--actor", "codex", "--instance-id", "writer"])
        self.assertEqual(rc, 0, err)
        lease = json.loads(out)["lease_id"]
        folder, sha = self._make_deliverable("candidate", "data", "v1")
        remote = "/agent_bridge/patch/deliverables/candidate"
        submission = ["--phase", "PHASE_1", "--lease-id", lease, "--commit", "v1",
                      "--release-manifest-sha256", sha, "--remote-deliverable-dir", remote,
                      "--remote-manifest-path", remote + "/manifest.json", "--summary", "--project"]
        review = ["--reviewed-commit", "v1", "--release-manifest-sha256", sha, "--summary", "checked"]
        gates = (("CANDIDATE", "CANDIDATE_APPROVED"), ("CANDIDATE", "CANDIDATE_APPROVED"),
                 ("TAG_AND_PUSH", "FINAL_APPROVED"))
        for index, (gate, verdict) in enumerate(gates):
            rc, out, err = run_ctl([*box, "submit", "--gate", gate, "--upload-dir", str(folder), *submission])
            self.assertEqual(rc, 0, err)
            state = json.loads(out)
            sub = state["executor_submission"]
            self.assertEqual(sub, state["dsh_submission"])
            self.assertEqual(sub, state["codex_submission"])
            self.assertEqual(sub["summary"], "--project")
            self.assertEqual(run_ctl([*box, "agy-begin-review"])[0], 0)
            if gate == "CANDIDATE":
                self.assertEqual(run_ctl([*box, "agy-verdict", "--verdict", "FINAL_APPROVED", *review])[0], 2)
            rc, _, err = run_ctl([*box, "agy-verdict", "--verdict", verdict, *review])
            self.assertEqual(rc, 0, err)
            rc, result, err = run_waiter([*box, "--lease-id", lease, "--expected-commit", "v1",
                                          "--expected-manifest", sha, "--timeout-sec", "1"])
            self.assertEqual(rc, 0, err)
            self.assertTrue(result.startswith("WAIT_RESULT=VERDICT_RECEIVED"))
            if index == 0:
                self.assertEqual(run_ctl([*box, "reset-to-candidate", "--lease-id", "stale", "--reason", "redo"])[0], 3)
                rc, out, err = run_ctl([*box, "reset-to-candidate", "--lease-id", lease, "--reason", "redo"])
                self.assertEqual(rc, 0, err)
                reset = json.loads(out)
                self.assertEqual((reset["gate"], reset["active_owner"], reset["status"]),
                                 ("CANDIDATE", "CODEX", "CODEX_WORKING"))
                self.assertIsNone(reset["approved_artifact_lock"])

    def test_block_checks_writer_lease_and_accepts_reviewer(self) -> None:
        for actor in ("DSH", "CODEX", "ANTIGRAVITY"):
            slug = "block-" + actor.lower()
            box = ["--project", slug, "--mock-netdisk-dir", str(self.netdisk),
                   "--cache-dir", str(self.root / slug)]
            executor = "codex" if actor == "CODEX" else "dsh"
            self.assertEqual(run_ctl([*box, "init", "--executor", executor, "--plan-path", str(self.plan_file)])[0], 0)
            lease = json.loads(run_ctl([*box, "claim", "--instance-id", "writer"])[1])["lease_id"]
            block = ["block", *box, "--actor", actor, "--reason", "user decision"]
            if actor != "ANTIGRAVITY":
                self.assertEqual(run_ctl([*block, "--lease-id", "old"])[0], 3)
                block += ["--lease-id", lease]
            rc, out, err = run_ctl(block)
            self.assertEqual(rc, 0, err)
            self.assertEqual((json.loads(out)["status"], json.loads(out)["active_owner"]), ("BLOCKED_NEEDS_USER", "USER"))
            self.assertEqual(run_ctl([*box, "agy-check"])[1].splitlines()[0], "ACTION=TERMINAL_STOP")

    def test_default_cache_is_external_and_separates_bridge_roots(self) -> None:
        with mock.patch.dict(os.environ, DSH_NETDISK_BRIDGE_HOME=str(self.root / "external")):
            for bridge in ("/alpha", "/beta"):
                rc, _, err = run_ctl(["--mock-netdisk-dir", str(self.netdisk), "init", "--project", "demo",
                                      "--bridge-root", bridge, "--plan-path", str(self.plan_file)])
                self.assertEqual(rc, 0, err)
            dirs = list((self.root / "external" / "cache").glob("*/demo"))
            self.assertEqual(len(dirs), 2)
            self.assertEqual({json.loads((d / "handoff_state.json").read_bytes())["remote_root"] for d in dirs},
                             {"/alpha/demo", "/beta/demo"})
            self.assertFalse((SKILL_ROOT / ".bridge_cache").exists())

    def test_live_client_adapter_hides_account_details_and_handles_failure(self) -> None:
        import subprocess
        backend = ctl.BaiduPCSBackend(Path(sys.executable))
        with mock.patch("subprocess.run") as execute:
            execute.return_value = subprocess.CompletedProcess([], 0, b"uid: 42, account: sample", b"")
            self.assertEqual(backend.whoami(), {"authenticated": True, "backend": "baidupcs-go"})
            self.assertEqual(execute.call_args.args[0], [str(Path(sys.executable).resolve()), "who"])
            execute.return_value = subprocess.CompletedProcess([], 1, b"", b"private service response")
            with self.assertRaisesRegex(RuntimeError, "exit 1") as failed:
                backend.whoami()
            self.assertNotIn("private service response", str(failed.exception))

    def test_public_transfer_stays_in_project_deliverables(self) -> None:
        source = self.node_b_ws / "sample.txt"
        source.write_text("sample", encoding="utf-8")
        for remote in ("/agent_bridge/other/deliverables/x", "/agent_bridge/demo/outbox_agy"):
            rc, _, err = self._dsh("push", "--project", "demo", "--local-path", str(source), "--remote-dir", remote)
            self.assertEqual(rc, 2, err)
            self.assertIn("SANDBOX_VIOLATION", err)

    def test_package_portability_no_hardcoded_personal_paths(self) -> None:
        hardcoded_user_re = re.compile(r"(?:[A-Za-z]:[/\\]Users[/\\]|/mnt/[a-z]/Users/)(?!<|\$)([A-Za-z0-9._\-]+)", re.I)
        for p in SKILL_ROOT.rglob("*"):
            if not p.is_file() or any(part in {".git", ".bridge_cache", "__pycache__"} for part in p.parts):
                continue
            if p.suffix.lower() in {".py", ".md", ".ps1", ".sh"}:
                text = p.read_text(encoding="utf-8")
                m = hardcoded_user_re.search(text)
                self.assertIsNone(m, f"Found hardcoded OS user path '{m.group(0) if m else ''}' in {p}")


if __name__ == "__main__":
    unittest.main()
