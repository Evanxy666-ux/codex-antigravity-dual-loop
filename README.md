[English](README.md) | [简体中文](README.zh-CN.md)

# Codex ↔ Antigravity dual loop

Codex or DeepSeek Harness (dsh) implements the plan. Antigravity independently verifies and signs the submitted artifact. Choose the transport based on where the two agents run.

| Mode | Storage and coordination | Executor |
| --- | --- | --- |
| A · Local | Shared filesystem, OS lock and atomic writes. Python standard library. | Codex |
| B · Netdisk | Separate machines, Baidu Netdisk split outboxes and a logical sequence number. Requires BaiduPCS-Go for live access. | dsh (default) or Codex |

## How it works

| Feature | Behavior |
| --- | --- |
| Writer lease | An OS file lock serializes updates. A superseded writer stops on exit code 3. |
| Artifact identity | Reviews bind the submitted commit and manifest. A supplied Git tree stays locked across gates. |
| Local waiting | A Python process polls the mailbox between model turns. Antigravity checks for work every ten minutes. |
| Rework | The reviewer returns consolidated findings. The third rejection reaches the default circuit breaker. |

```mermaid
flowchart TD
    A[Choose transport] --> L[Local OS lock]
    A --> N[Netdisk split outboxes]
    L --> B[Executor claims lease and builds]
    N --> B
    B --> C[Submit candidate and wait locally]
    C --> D{Independent review}
    D -->|Changes requested| B
    D -->|Approved| E{Next gate}
    E -->|Cutover| F[Deploy locked artifact and submit evidence]
    E -->|Publication| G[Push approved tag and publish release]
    F --> H[Review live target]
    H --> E
    G --> I[Review remote refs and release]
    I --> J[Final approval and stop patrol]
    E -->|Last gate complete| J
```

## Requirements

Python 3.10+ with its standard library. Git is required for Git-based gates. Publishing also requires access to the configured remote. Both agents need access to the selected mailbox. Antigravity runs the patrol through its scheduler.

## Installation

Choose one method.

### 1. Skills CLI

```sh
npx skills add Evanxy666-ux/codex-antigravity-dual-loop
```

### 2. Clone directly into the skills directory

**macOS / Linux**

```sh
git clone https://github.com/Evanxy666-ux/codex-antigravity-dual-loop.git ~/.agents/skills/codex-antigravity-dual-loop
```

**Windows PowerShell**

```powershell
git clone https://github.com/Evanxy666-ux/codex-antigravity-dual-loop.git (Join-Path $env:USERPROFILE '.agents/skills/codex-antigravity-dual-loop')
```

Run `git pull` in that clone to upgrade.

### 3. One-step installer or offline ZIP

Clone the repository into a working folder or extract the ZIP from [Releases](https://github.com/Evanxy666-ux/codex-antigravity-dual-loop/releases). From the folder containing the installer, run:

**Windows PowerShell**

```powershell
.\install.ps1
```

**macOS / Linux**

```sh
bash ./install.sh
```

The installer stages the runtime payload under `~/.agents/skills`, activates it and runs the regression suite. A failed self-test restores the previous installation. For a separate target use `.\install.ps1 -TargetSkillsDir <directory>` or `bash ./install.sh <directory>`. PowerShell accepts `-PythonExe` and `-SkipTest`. Bash uses `PYTHON` to select an interpreter.

To install into Codex and DeepSeek Harness together, run `.\install.ps1 -InstallDsh` or `bash ./install.sh --dsh`. The second destination defaults to `~/.dsh/skills`. Select another directory with `-DshSkillsDir` or `--dsh-target`. Both installations roll back if either self-test fails.

### 4. Ask an agent or use Codex skill-installer

In Codex, enter `$skill-installer install Evanxy666-ux/codex-antigravity-dual-loop from path . as codex-antigravity-dual-loop`. With the bundled installer at its default location, the equivalent command is:

```sh
python "$HOME/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py" --repo Evanxy666-ux/codex-antigravity-dual-loop --path . --name codex-antigravity-dual-loop
```

## Local quick start

1. **Antigravity initializes.** Agree on the plan, checkout, mailbox and gate order. From the skill root, initialize an unused mailbox outside the checkout and start the [ten-minute patrol](references/prompt-templates.md).

```sh
python scripts/handoff_ctl.py --handoff-dir "<mailbox>" init --phases MAIN --gates CANDIDATE,TAG_AND_PUSH --terminal-verdicts FINAL_APPROVED
```

2. **Codex builds.** Use the [kickoff prompt](references/prompt-templates.md), claim a unique lease, test the candidate, then submit its commit, tree, manifest digest and receipt. Start the waiter with the same lease and expected hashes.
3. **Antigravity reviews.** Rerun the checks and sign the matching artifact or return findings. Codex advances the approved artifact to the next gate. Antigravity stops the patrol at the terminal verdict. See the [command sequence](SKILL.md).

## Cross-machine quick start

1. On each host, install a trusted BaiduPCS-Go client and point `BAIDUPCS_GO_BIN` at its executable or add it to PATH. Run `.\scripts\safe_login.ps1` on Windows or `bash scripts/safe_login.sh` on POSIX. The helper checks the existing session and starts the client's own interactive login when needed. Consult the [client documentation](https://github.com/qjfoidnh/BaiduPCS-Go).
2. Give the reviewer and executor access to the same dedicated project folder. A project has one reviewer and one active writer. Antigravity runs `init` once. Set `--executor codex` for Codex or use the default `dsh`. The executor runs the remaining commands from the skill root after preparing the candidate files.
3. Use `balanced` to download and independently verify SHA-256 and behavior. Use `light-controller` to compare cloud size/MD5 with the small downloaded manifest and inspect selected evidence. Report which tests actually ran. Receipts used for public releases still need independent SHA-256 verification.

```sh
python scripts/netdisk_handoff_ctl.py init --project demo --plan-path PLAN.md --executor codex --phases MAIN --gates CANDIDATE,TAG_AND_PUSH --audit-profile balanced
python scripts/netdisk_handoff_ctl.py pull-plan --project demo --out received-plan.md
python scripts/netdisk_handoff_ctl.py claim --project demo --instance-id "<unique-writer>"
python scripts/compute_manifest_sha256.py --paths build/candidate --commit "<commit>" --label candidate --out build/candidate/manifest.json
python scripts/netdisk_handoff_ctl.py submit --project demo --phase MAIN --gate CANDIDATE --lease-id "<lease>" --commit "<commit>" --release-manifest-sha256 "<digest>" --upload-dir build/candidate --remote-deliverable-dir /agent_bridge/demo/deliverables/candidate --remote-manifest-path /agent_bridge/demo/deliverables/candidate/manifest.json --summary "Candidate ready"
python scripts/wait_for_agy_verdict.py --project demo --lease-id "<lease>" --expected-commit "<commit>" --expected-manifest "<digest>"
```

Use the digest printed by the manifest command. The manifest excludes its own output. The local cache defaults to `~/.dsh-netdisk-bridge/cache/<bridge-hash>/<project>`. Set `DSH_NETDISK_BRIDGE_HOME` or `--cache-dir` to change it. Each role appends events to its own outbox. Both executors use the existing `outbox_dsh` directory. Run `agy-check` before each scheduled review and `agy-verdict` to bind a decision to a submission. See the [netdisk prompts](references/prompt-templates.md).

## Gate profiles

| `--gates` | Use |
| --- | --- |
| `CANDIDATE,FORMAL_CUTOVER,TAG_AND_PUSH` | Production cutover followed by publication. |
| `CANDIDATE,TAG_AND_PUSH` | Publish an approved repository snapshot. |
| `CANDIDATE` | Local delivery. Add `--allow-non-git` for a version plus manifest. |

## CLI reference

Run `python scripts/handoff_ctl.py <command> --help` for the command options. Place `--handoff-dir`, `--state-file` and `--board-file` on either side of the subcommand.

| Commands or script | Purpose |
| --- | --- |
| `init`, `status` | Create a mailbox or inspect its current state. |
| `claim`, `heartbeat` | Acquire the lease and keep it current. |
| `submit`, `reset-to-candidate` | Submit evidence or reopen the candidate for changes. |
| `agy-check`, `agy-begin-review`, `agy-verdict` | Poll, review and sign. |
| `block` | Record a blocker that requires the user. |
| `compute_manifest_sha256.py` | Write a deterministic file manifest and print its digest. |
| `wait_for_agy_review.py` | Wait for a matching verdict. Repeat on a timeout. |

For Mode B, run `python scripts/netdisk_handoff_ctl.py <command> --help`. Use `pull-plan` for the plan, `push` for deliverables, `meta` for cloud metadata and `pull` for selected evidence. Both controllers support `reset-to-candidate` and `block`. Mode B waits with `wait_for_agy_verdict.py`.

## Layout

```text
SKILL.md
README.md / README.zh-CN.md
LICENSE / .gitattributes / .gitignore
install.ps1 / install.sh
scripts/
  handoff_ctl.py           wait_for_agy_review.py
  compute_manifest_sha256.py
  install_payload.py       test_handoff_ctl.py
  netdisk_handoff_ctl.py    wait_for_agy_verdict.py
  safe_login.ps1            safe_login.sh
  test_netdisk_handoff_ctl.py
references/
  prompt-templates.md      lessons-log.md
.github/workflows/ci.yml
```

## License

Released under the [MIT License](LICENSE).
