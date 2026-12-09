---
name: codex-antigravity-dual-loop
description: Coordinate a Codex or dsh executor and independent Antigravity review through a local filesystem or Baidu Netdisk mailbox.
whenToUse: Use for staged delivery, review, rework and approved releases between agents on one or two machines.
license: MIT
github: https://github.com/Evanxy666-ux/codex-antigravity-dual-loop
---

# Codex ↔ Antigravity dual loop

Choose a **writer** (Codex for local delivery, Codex or dsh for netdisk delivery), an **independent reviewer** (Antigravity), a shared plan and a mailbox outside the tracked source. Use Python 3.10+ and the scripts in this skill. Resolve the installed skill directory before running commands. The shell examples below assume the current directory is the skill root.

## Choose the engine

- **Mode A · Local OS-Lock.** Two agents share a filesystem. Use `handoff_ctl.py` and `wait_for_agy_review.py`. The local controller and waiter retain the v1.0.1 interface.
- **Mode B · Cross-machine Baidu Netdisk.** Use `netdisk_handoff_ctl.py` and `wait_for_agy_verdict.py`. On both hosts, use the safe_login helper to check the BaiduPCS-Go session or start its interactive login. Keep the reviewed plan and artifacts in a dedicated trusted project. Each role has a single writer to its own outbox.
- Antigravity initializes Mode B with `--executor dsh` (default) or `--executor codex` and `--audit-profile balanced` or `light-controller`. The balanced reviewer downloads artifacts and reruns tests. A light controller verifies size/MD5 from cloud metadata, downloads the small manifest and selected evidence, and records the limits of its checks.
- The executor claims once, uploads its deliverables and manifest, submits their identifiers and waits locally. Both modes fence obsolete leases with exit code 3. For complete netdisk commands see the [quick start](README.md#cross-machine-quick-start) and [bilingual prompts](references/prompt-templates.md).

## 1. Antigravity opens the local mailbox

Choose the phase names, gate order and terminal verdict before initializing.

| Delivery | Gates |
| --- | --- |
| Production cutover and publication | `CANDIDATE,FORMAL_CUTOVER,TAG_AND_PUSH` |
| Repository release | `CANDIDATE,TAG_AND_PUSH` |
| Local deliverable | `CANDIDATE` (add `--allow-non-git` for a versioned non-Git artifact) |

```sh
python scripts/handoff_ctl.py --handoff-dir "<mailbox>" init --project-name "<project>" --plan-path "<plan>" --phases MAIN --gates CANDIDATE,TAG_AND_PUSH --terminal-verdicts FINAL_APPROVED
```

Use `--include-drill` for a rehearsal of rejection and explicit writer takeover. Configure the reviewer’s scheduler for a ten-minute patrol using the [prompt templates](references/prompt-templates.md).

## 2. Codex builds and submits

1. Claim the mailbox with a unique instance ID. Keep the returned lease in the active session. Use that lease for every heartbeat, reset and submission. Exit code 3 means stop immediately.
2. Work in the candidate checkout. Test the actual installer, migration or release command on an isolated target. Sanitize all publication artifacts and record the checks in an external receipt.
3. Record the full Git commit and tree, then generate the manifest with the commit, a stable label and the same source directory. For non-Git work, use a stable version identifier.
4. Submit the artifact and receipt. Block locally with the waiter until a matching reviewer verdict arrives.

```sh
python scripts/handoff_ctl.py claim --handoff-dir "<mailbox>" --instance-id "<writer-id>"
python scripts/handoff_ctl.py heartbeat --handoff-dir "<mailbox>" --lease-id "<lease>" --note "Running candidate checks"
python scripts/compute_manifest_sha256.py --paths "<source>" --commit "<commit>" --label "<version>" --out "<mailbox>/manifest.json"
python scripts/handoff_ctl.py submit --handoff-dir "<mailbox>" --lease-id "<lease>" --phase MAIN --gate CANDIDATE --commit "<commit>" --tree-sha "<tree>" --release-manifest-sha256 "<digest>" --workspace "<source>" --receipt "<receipt>" --summary "Candidate ready"
python scripts/wait_for_agy_review.py --handoff-dir "<mailbox>" --lease-id "<lease>" --expected-commit "<commit>" --expected-manifest "<digest>"
```

A timeout prints `STILL_WAITING_FOR_ANTIGRAVITY`. Repeat the wait with the same arguments. On `CHANGES_REQUESTED`, read all findings, repair the candidate and submit updated evidence. A change to a locked artifact requires a reset to `CANDIDATE` before rebuilding.

## 3. Antigravity reviews and signs

Run `agy-check` before every patrol. For `NO_OP`, report the state and end the tick. For `REVIEW_REQUIRED`, enter `agy-begin-review`, verify each applicable tier and issue one bound verdict.

| Tier | Evidence |
| --- | --- |
| 1. Identity and integrity | Recompute the commit, tree and manifest. Inspect the clean checkout, package, privacy scan and target configuration. |
| 2. Behavior | Independently rerun tests, installation or migration, and exercise applicable failure paths. |
| 3. User-visible result | Follow real entry points. For a repository, inspect the bilingual docs and release page. Verify remote refs and attached assets after publication. |

Bind the verdict with `--reviewed-commit`, `--approved-tree-sha` and `--release-manifest-sha256`. Record tier results and combine defects in `--findings-json`. The third rejection reaches the default rework limit. Keep external milestones pending until directly verified.

## 4. Advance the approved artifact

A nonfinal candidate gate returns `CANDIDATE_APPROVED`. For a formal cutover submit the actual `--formal-url`. For an authorized public release check the locked tuple and public destination, tag the approved commit, push and verify the remote. Submit `TAG_AND_PUSH` with `--git-tag`, `--push-status PUSHED` and the publication receipt. Wait again. A phase-ending gate advances with `PHASE_APPROVED` when another phase remains. The final gate uses a configured terminal verdict.

On `TERMINAL_STOP`, Antigravity stops its patrol. Policy or permission changes during a run need both a written mailbox record and direct user confirmation to the active writer. Use the [engineering notes and /learn template](references/lessons-log.md) for reusable improvements.
