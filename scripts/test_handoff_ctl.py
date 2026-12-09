"""Regression tests for the cross-project codex-antigravity-dual-loop scripts."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import compute_manifest_sha256
import handoff_ctl
import install_payload
import wait_for_agy_review


SHA1 = "1" * 40
SHA2 = "2" * 40
SHA3 = "3" * 40
TREE1 = "a" * 40
TREE2 = "b" * 40
MANIFEST1 = "c" * 64
MANIFEST2 = "d" * 64


class DualLoopControllerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dual-loop-test-")
        self.addCleanup(self._tmp.cleanup)
        self.handoff_dir = Path(self._tmp.name)

    def run_ctl(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = handoff_ctl.main(["--handoff-dir", str(self.handoff_dir), *args])
        return code, out.getvalue(), err.getvalue()

    def run_wait(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wait_for_agy_review.main(["--handoff-dir", str(self.handoff_dir), *args])
        return code, out.getvalue(), err.getvalue()

    def test_stage0_drill_takeover_and_full_3gate_multiphase_lifecycle(self) -> None:
        code, _, _ = self.run_ctl(
            "init",
            "--project-name", "demo-platform",
            "--plan-path", "plans/example.md",
            "--phases", "PHASE_A,PHASE_B",
            "--gates", "CANDIDATE,FORMAL_CUTOVER,TAG_AND_PUSH",
            "--include-drill",
            "--terminal-verdicts", "ENGINEERING_LOOP_APPROVED,LIVE_CLOUD_APPROVED",
        )
        self.assertEqual(code, 0)

        code, out, _ = self.run_ctl("claim", "--instance-id", "codex-1")
        self.assertEqual(code, 0)
        lease1 = json.loads(out)["active_lease_id"]

        # Submit Stage 0 SHA1 -> Antigravity rejects
        code, _, _ = self.run_ctl(
            "submit", "--phase", "STAGE_0_DRILL", "--gate", "CANDIDATE", "--lease-id", lease1,
            "--commit", SHA1, "--tree-sha", TREE1, "--release-manifest-sha256", MANIFEST1,
            "--candidate-url", "http://localhost:8081", "--summary", "drill r1",
        )
        self.assertEqual(code, 0)
        code, out, _ = self.run_ctl("agy-check")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("ACTION=REVIEW_REQUIRED"))
        self.assertEqual(self.run_ctl("agy-begin-review")[0], 0)
        code, _, _ = self.run_ctl(
            "agy-verdict", "--outcome", "CHANGES_REQUESTED",
            "--reviewed-commit", SHA1, "--release-manifest-sha256", MANIFEST1,
            "--summary", "intentional drill finding",
        )
        self.assertEqual(code, 0)

        # Pause for takeover -> new instance takes over -> old lease fenced with exit 3
        self.assertEqual(self.run_ctl("heartbeat", "--lease-id", lease1, "--pause-for-takeover")[0], 0)
        code, out, _ = self.run_ctl("claim", "--instance-id", "codex-2", "--takeover")
        self.assertEqual(code, 0)
        lease2 = json.loads(out)["active_lease_id"]
        self.assertNotEqual(lease1, lease2)

        code, _, err = self.run_ctl("heartbeat", "--lease-id", lease1)
        self.assertEqual(code, 3)
        self.assertIn("FENCING_TOKEN_EXPIRED", err)

        # Waiter also detects superseded lease immediately (exit 3)
        code, out, _ = self.run_wait("--lease-id", lease1, "--timeout-sec", "2", "--poll-sec", "0.05")
        self.assertEqual(code, 3)
        self.assertTrue(out.startswith("WAIT_RESULT=FENCING_TOKEN_SUPERSEDED"))

        # Stage 0 Round 2 by codex-2 passes -> enters PHASE_A / CANDIDATE
        self.assertEqual(
            self.run_ctl(
                "submit", "--phase", "STAGE_0_DRILL", "--gate", "CANDIDATE", "--lease-id", lease2,
                "--commit", SHA2, "--tree-sha", TREE2, "--release-manifest-sha256", MANIFEST2,
                "--candidate-url", "http://localhost:8081", "--summary", "drill r2",
            )[0],
            0,
        )
        self.assertEqual(self.run_ctl("agy-begin-review")[0], 0)
        code, out, _ = self.run_ctl(
            "agy-verdict", "--outcome", "DRILL_APPROVED",
            "--reviewed-commit", SHA2, "--release-manifest-sha256", MANIFEST2,
            "--summary", "drill passed",
        )
        self.assertEqual(code, 0)
        state = json.loads(out)
        self.assertEqual((state["phase"], state["gate"]), ("PHASE_A", "CANDIDATE"))

        # PHASE_A: CANDIDATE -> FORMAL_CUTOVER (rejects mismatched SHA!) -> TAG_AND_PUSH -> PHASE_APPROVED
        self.assertEqual(
            self.run_ctl(
                "submit", "--phase", "PHASE_A", "--gate", "CANDIDATE", "--lease-id", lease2,
                "--commit", SHA2, "--tree-sha", TREE2, "--release-manifest-sha256", MANIFEST2,
                "--candidate-url", "http://localhost:8081", "--summary", "phase A cand",
            )[0],
            0,
        )
        self.assertEqual(self.run_ctl("agy-begin-review")[0], 0)
        self.assertEqual(
            self.run_ctl(
                "agy-verdict", "--outcome", "CANDIDATE_APPROVED",
                "--reviewed-commit", SHA2, "--approved-tree-sha", TREE2,
                "--release-manifest-sha256", MANIFEST2, "--summary", "phase A cand ok",
            )[0],
            0,
        )

        # Mismatched commit SHA on FORMAL_CUTOVER must be blocked
        code, _, err = self.run_ctl(
            "submit", "--phase", "PHASE_A", "--gate", "FORMAL_CUTOVER", "--lease-id", lease2,
            "--commit", SHA3, "--tree-sha", TREE2, "--release-manifest-sha256", MANIFEST2,
            "--formal-url", "http://localhost:8080", "--summary", "wrong sha",
        )
        self.assertEqual(code, 2)
        self.assertIn("COMMIT_SHA_MISMATCH_WITH_APPROVED_LOCK", err)

        # Exact locked SHA succeeds across FORMAL_CUTOVER and TAG_AND_PUSH
        self.assertEqual(
            self.run_ctl(
                "submit", "--phase", "PHASE_A", "--gate", "FORMAL_CUTOVER", "--lease-id", lease2,
                "--commit", SHA2, "--tree-sha", TREE2, "--release-manifest-sha256", MANIFEST2,
                "--formal-url", "http://localhost:8080", "--summary", "formal ok",
            )[0],
            0,
        )
        self.assertEqual(self.run_ctl("agy-begin-review")[0], 0)
        self.assertEqual(
            self.run_ctl(
                "agy-verdict", "--outcome", "FORMAL_APPROVED",
                "--reviewed-commit", SHA2, "--release-manifest-sha256", MANIFEST2,
                "--summary", "endpoint verified",
            )[0],
            0,
        )
        self.assertEqual(
            self.run_ctl(
                "submit", "--phase", "PHASE_A", "--gate", "TAG_AND_PUSH", "--lease-id", lease2,
                "--commit", SHA2, "--tree-sha", TREE2, "--release-manifest-sha256", MANIFEST2,
                "--git-tag", "v0.1.0", "--push-status", "PUSHED", "--summary", "tagged",
            )[0],
            0,
        )
        self.assertEqual(self.run_ctl("agy-begin-review")[0], 0)
        code, out, _ = self.run_ctl(
            "agy-verdict", "--outcome", "PHASE_APPROVED",
            "--reviewed-commit", SHA2, "--release-manifest-sha256", MANIFEST2,
            "--summary", "phase A complete",
        )
        self.assertEqual(code, 0)
        self.assertEqual((json.loads(out)["phase"], json.loads(out)["gate"]), ("PHASE_B", "CANDIDATE"))

        # PHASE_B completes to terminal verdict ENGINEERING_LOOP_APPROVED with external milestone PENDING
        for gate, extra, verdict in (
            ("CANDIDATE", ["--candidate-url", "http://localhost:8081"], "CANDIDATE_APPROVED"),
            ("FORMAL_CUTOVER", ["--formal-url", "http://localhost:8080"], "FORMAL_APPROVED"),
            ("TAG_AND_PUSH", ["--git-tag", "v0.2.0", "--push-status", "PUSHED"], "ENGINEERING_LOOP_APPROVED"),
        ):
            self.assertEqual(
                self.run_ctl(
                    "submit", "--phase", "PHASE_B", "--gate", gate, "--lease-id", lease2,
                    "--commit", SHA3, "--tree-sha", TREE2, "--release-manifest-sha256", MANIFEST2,
                    *extra, "--summary", f"phase B {gate}",
                )[0],
                0,
            )
            self.assertEqual(self.run_ctl("agy-begin-review")[0], 0)
            code, out, _ = self.run_ctl(
                "agy-verdict", "--outcome", verdict,
                "--reviewed-commit", SHA3, "--approved-tree-sha", TREE2,
                "--release-manifest-sha256", MANIFEST2,
                "--milestone", "live_cloud_gpu=PENDING",
                "--summary", f"ok {verdict}",
            )
            self.assertEqual(code, 0)

        final_state = json.loads(out)
        self.assertEqual(final_state["status"], "ENGINEERING_LOOP_APPROVED")
        self.assertEqual(final_state["milestones"]["live_cloud_gpu"], "PENDING")
        code, out, _ = self.run_ctl("agy-check")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("ACTION=TERMINAL_STOP"))

    def test_lightweight_single_gate_non_git_mode_and_waiter_wakeup(self) -> None:
        code, _, _ = self.run_ctl(
            "init",
            "--project-name", "data-analysis",
            "--phases", "CLEAN,MODEL",
            "--gates", "CANDIDATE",
            "--allow-non-git",
            "--terminal-verdicts", "FINAL_APPROVED",
        )
        self.assertEqual(code, 0)
        lease = json.loads(self.run_ctl("claim", "--instance-id", "codex-data")[1])["active_lease_id"]

        # NO_OP before submit
        code, out, _ = self.run_ctl("agy-check")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("ACTION=NO_OP"))

        self.assertEqual(
            self.run_ctl(
                "submit", "--phase", "CLEAN", "--gate", "CANDIDATE", "--lease-id", lease,
                "--commit", "dataset-v1", "--release-manifest-sha256", MANIFEST1,
                "--summary", "cleaned csv",
            )[0],
            0,
        )

        # Waiter runs in background thread while Antigravity approves PHASE_APPROVED
        result_box: dict[str, Any] = {}

        def waiter() -> None:
            result_box["res"] = self.run_wait(
                "--lease-id", lease, "--expected-commit", "dataset-v1",
                "--expected-manifest", MANIFEST1, "--timeout-sec", "5", "--poll-sec", "0.05",
            )

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.15)
        self.assertEqual(self.run_ctl("agy-begin-review")[0], 0)
        self.assertEqual(
            self.run_ctl(
                "agy-verdict", "--outcome", "PHASE_APPROVED",
                "--reviewed-commit", "dataset-v1", "--release-manifest-sha256", MANIFEST1,
                "--summary", "clean phase ok",
            )[0],
            0,
        )
        t.join(timeout=5)
        wcode, wout, _ = result_box["res"]
        self.assertEqual(wcode, 0)
        self.assertTrue(wout.startswith("WAIT_RESULT=VERDICT_RECEIVED"))

        # Final phase MODEL -> FINAL_APPROVED directly from CANDIDATE
        self.assertEqual(
            self.run_ctl(
                "submit", "--phase", "MODEL", "--gate", "CANDIDATE", "--lease-id", lease,
                "--commit", "model-v1", "--release-manifest-sha256", MANIFEST2,
                "--summary", "model report",
            )[0],
            0,
        )
        self.assertEqual(self.run_ctl("agy-begin-review")[0], 0)
        code, out, _ = self.run_ctl(
            "agy-verdict", "--outcome", "FINAL_APPROVED",
            "--reviewed-commit", "model-v1", "--release-manifest-sha256", MANIFEST2,
            "--summary", "all verified",
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "FINAL_APPROVED")

    def test_circuit_breaker_after_three_rejections(self) -> None:
        self.assertEqual(self.run_ctl("init", "--phases", "MAIN", "--gates", "CANDIDATE", "--max-rework-rounds", "3")[0], 0)
        lease = json.loads(self.run_ctl("claim", "--instance-id", "codex-cb")[1])["active_lease_id"]
        for i in range(3):
            self.assertEqual(
                self.run_ctl(
                    "submit", "--phase", "MAIN", "--gate", "CANDIDATE", "--lease-id", lease,
                    "--commit", SHA1, "--release-manifest-sha256", MANIFEST1, "--summary", f"try {i+1}",
                )[0],
                0,
            )
            self.assertEqual(self.run_ctl("agy-begin-review")[0], 0)
            code, out, _ = self.run_ctl(
                "agy-verdict", "--outcome", "CHANGES_REQUESTED",
                "--reviewed-commit", SHA1, "--release-manifest-sha256", MANIFEST1,
                "--summary", f"reject {i+1}",
            )
            self.assertEqual(code, 0)
            state = json.loads(out)
            if i < 2:
                self.assertEqual(state["status"], "CHANGES_REQUESTED")
            else:
                self.assertEqual(state["status"], "BLOCKED_NEEDS_USER")
                self.assertTrue(state["agy_review"]["circuit_breaker_tripped"])

    def test_path_options_before_and_after_commands(self) -> None:
        for after in (False, True):
            with self.subTest(options_after_command=after):
                box = self.handoff_dir / str(after)
                state_path = box / "state.json"
                board_path = box / "board.md"
                paths = ["--handoff-dir", str(box), "--state-file", str(state_path),
                         "--board-file", str(board_path)]

                def invoke(command: str, *args: str, expected: int = 0) -> str:
                    argv = [command, *args, *paths] if after else [*paths, command, *args]
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        self.assertEqual(handoff_ctl.main(argv), expected, stderr.getvalue())
                    return stdout.getvalue()

                invoke("init", "--phases", "MAIN", "--gates", "CANDIDATE,TAG_AND_PUSH")
                lease = json.loads(invoke("claim", "--instance-id", "writer"))["active_lease_id"]
                invoke("heartbeat", "--lease-id", lease)
                submit = ["--phase", "MAIN", "--lease-id", lease, "--commit", SHA1,
                          "--release-manifest-sha256", MANIFEST1, "--summary", "ready"]
                review = ["--reviewed-commit", SHA1, "--release-manifest-sha256", MANIFEST1,
                          "--summary", "checked"]
                invoke("submit", "--gate", "CANDIDATE", "--tree-sha", TREE1, *submit)
                self.assertTrue(invoke("agy-check").startswith("ACTION=REVIEW_REQUIRED"))
                invoke("agy-begin-review")
                invoke("agy-verdict", "--outcome", "CANDIDATE_APPROVED",
                       "--approved-tree-sha", TREE2, *review, expected=2)
                invoke("agy-verdict", "--outcome", "CANDIDATE_APPROVED",
                       "--approved-tree-sha", TREE1, *review)
                for tree, expected in ((TREE2, 2), (TREE1, 0)):
                    invoke("submit", "--gate", "TAG_AND_PUSH", "--git-tag", "v1.0.0",
                           "--push-status", "PUSHED", "--tree-sha", tree, *submit, expected=expected)
                invoke("agy-begin-review")
                invoke("agy-verdict", "--outcome", "FINAL_APPROVED",
                       "--approved-tree-sha", TREE1, *review)
                self.assertEqual(json.loads(invoke("status"))["status"], "FINAL_APPROVED")
                self.assertTrue(board_path.is_file())
                self.assertFalse((box / "handoff_state.json").exists())

    def test_handoff_dir_alone_and_mixed_path_positions(self) -> None:
        for after in (False, True):
            box = self.handoff_dir / str(after)
            args = ["--handoff-dir", str(box)]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(handoff_ctl.main(["init", *args] if after else [*args, "init"]), 0)
                self.assertEqual(handoff_ctl.main([*args, "status", "--board-file", str(box / "notes")]), 0)
            self.assertTrue((box / "handoff_state.json").is_file())

    def test_install_filters_payload_and_restores_previous_on_failed_self_test(self) -> None:
        source = self.handoff_dir / "source"
        # Keep the input noncanonical on every OS, even when the temp root has no alias.
        target = source / ".." / "skills"
        for name in install_payload.REQUIRED:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SCRIPTS_DIR.parent / name, path)
        for name in ("README.md", ".git/config", ".github/example", "scripts/__pycache__/a.pyc",
                     "scripts/junk.tmp", "references/.git/config"):
            item = source / name
            item.parent.mkdir(parents=True, exist_ok=True)
            item.touch()
        dest = target / install_payload.NAME
        install_payload.install(source, target, skip_test=True)
        self.assertEqual({p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()},
                         set(install_payload.REQUIRED))
        (dest / "SKILL.md").write_text("previous", encoding="utf-8")
        failure = subprocess.CalledProcessError(1, "unittest")
        with mock.patch.object(install_payload.subprocess, "run", side_effect=failure) as runner:
            with self.assertRaises(subprocess.CalledProcessError):
                install_payload.install(source, target)
        invoked = runner.call_args.args[0]
        scripts_path = dest / "scripts"
        self.assertNotEqual(str(scripts_path), str(scripts_path.resolve()))
        self.assertEqual(Path(invoked[invoked.index("-s") + 1]), scripts_path.resolve())
        self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "previous")
        (source / "scripts/handoff_ctl.py").unlink()
        with self.assertRaises(ValueError):
            install_payload.install(source, target)
        self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "previous")
        self.assertFalse(list(target.glob("*.staging-*")))

    def test_dual_target_upgrade_rolls_back_both_destinations(self) -> None:
        first, second = self.handoff_dir / "primary", self.handoff_dir / "dsh"
        install_payload.install(SCRIPTS_DIR.parent, first, True, second)
        for root in (first, second):
            dest = root / install_payload.NAME
            self.assertEqual({p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()},
                             set(install_payload.REQUIRED))
            (dest / "SKILL.md").write_text(root.name, encoding="utf-8")
        failure = subprocess.CalledProcessError(1, "unittest")
        with mock.patch.object(install_payload.subprocess, "run", side_effect=[None, failure]):
            with self.assertRaises(subprocess.CalledProcessError):
                install_payload.install(SCRIPTS_DIR.parent, first, False, second)
        for root in (first, second):
            self.assertEqual((root / install_payload.NAME / "SKILL.md").read_text(encoding="utf-8"), root.name)
            self.assertFalse(list(root.glob("*.staging-*")))

    def test_secondary_install_arguments(self) -> None:
        first, second = self.handoff_dir / "primary", self.handoff_dir / "secondary"
        for flags, want in ((["--dsh-target", str(second)], second),
                            (["--also-dsh"], Path.home() / ".dsh" / "skills")):
            with mock.patch.object(sys, "argv", ["installer", "--target", str(first), *flags]), \
                    mock.patch.object(install_payload, "install") as install, contextlib.redirect_stdout(io.StringIO()):
                install_payload.main()
            self.assertEqual(install.call_args.args[1:], (first, False, want))

    def test_concurrent_file_lock_preserves_every_heartbeat(self) -> None:
        self.assertEqual(self.run_ctl("init", "--phases", "MAIN", "--gates", "CANDIDATE")[0], 0)
        lease = json.loads(self.run_ctl("claim", "--instance-id", "codex-race")[1])["active_lease_id"]

        def beat(idx: int) -> int:
            return handoff_ctl.main(
                ["--handoff-dir", str(self.handoff_dir), "heartbeat", "--lease-id", lease, "--note", f"beat-{idx}"]
            )

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with ThreadPoolExecutor(max_workers=8) as pool:
                codes = list(pool.map(beat, range(24)))
        self.assertTrue(all(c == 0 for c in codes))
        state = json.loads(self.run_ctl("status")[1])
        # init (1) + claim (2) + 24 heartbeats = 26
        self.assertEqual(state["state_version"], 26)

    def test_compute_manifest_sha256_deterministic_and_sensitive(self) -> None:
        payload_dir = self.handoff_dir / "deliverable"
        payload_dir.mkdir()
        (payload_dir / "a.txt").write_text("hello", encoding="utf-8")
        (payload_dir / "__pycache__").mkdir()
        (payload_dir / "__pycache__" / "skip.pyc").write_bytes(b"ignored")

        out1, out2 = io.StringIO(), io.StringIO()
        manifest_path = self.handoff_dir / "manifest.json"
        with contextlib.redirect_stdout(out1):
            code1 = compute_manifest_sha256.main(
                ["--paths", str(payload_dir), "--out", str(manifest_path), "--commit", SHA1]
            )
        with contextlib.redirect_stdout(out2):
            code2 = compute_manifest_sha256.main(["--paths", str(payload_dir), "--commit", SHA1])
        self.assertEqual((code1, code2), (0, 0))
        h1, h2 = out1.getvalue().strip(), out2.getvalue().strip()
        self.assertEqual(len(h1), 64)
        self.assertEqual(h1, h2)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["file_count"], 1)
        self.assertEqual(manifest["total_size_bytes"], 5)
        self.assertEqual(manifest["files"][0]["md5"], "5d41402abc4b2a76b9719d911017c592")
        embedded = payload_dir / "manifest.json"
        cli = ["--paths", str(payload_dir), "--out", str(embedded), "--commit", SHA1]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(compute_manifest_sha256.main(cli), 0)
            self.assertEqual(compute_manifest_sha256.main(cli), 0)
        self.assertEqual(embedded.read_bytes(), manifest_path.read_bytes())
        self.assertEqual(manifest["files"][0]["path"], "deliverable/a.txt")

        (payload_dir / "a.txt").write_text("hello-changed", encoding="utf-8")
        out3 = io.StringIO()
        with contextlib.redirect_stdout(out3):
            code3 = compute_manifest_sha256.main(["--paths", str(payload_dir), "--commit", SHA1])
        self.assertEqual(code3, 0)
        self.assertNotEqual(h1, out3.getvalue().strip())


if __name__ == "__main__":
    unittest.main(verbosity=2)
