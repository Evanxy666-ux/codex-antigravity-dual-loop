[English](README.md) | [简体中文](README.zh-CN.md)

# Codex ↔ Antigravity dual loop

A local handoff protocol for two agents. Codex implements and publishes. Antigravity independently tests each candidate and signs off on the exact artifact. Both agents work from one plan and a shared filesystem.

## How it works

| Feature | Behavior |
| --- | --- |
| Writer lease | An OS file lock serializes updates. A superseded writer stops on exit code 3. |
| Artifact identity | Reviews bind the submitted commit and manifest. A supplied Git tree stays locked across gates. |
| Local waiting | A Python process polls the mailbox between model turns. Antigravity checks for work every ten minutes. |
| Rework | The reviewer returns consolidated findings. The third rejection reaches the default circuit breaker. |

```mermaid
flowchart TD
    A[Antigravity initializes mailbox] --> B[Codex claims lease and builds]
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

Python 3.10+ with its standard library. Git is required for Git-based gates. Publishing also requires access to the configured remote. Both agents need access to the mailbox. Antigravity runs the patrol through its scheduler.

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

### 4. Ask an agent or use Codex skill-installer

In Codex, enter `$skill-installer install Evanxy666-ux/codex-antigravity-dual-loop from path . as codex-antigravity-dual-loop`. With the bundled installer at its default location, the equivalent command is:

```sh
python "$HOME/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py" --repo Evanxy666-ux/codex-antigravity-dual-loop --path . --name codex-antigravity-dual-loop
```

## Quick start

1. **Antigravity initializes.** Agree on the plan, checkout, mailbox and gate order. From the skill root, initialize an unused mailbox outside the checkout and start the [ten-minute patrol](references/prompt-templates.md).

```sh
python scripts/handoff_ctl.py --handoff-dir "<mailbox>" init --phases MAIN --gates CANDIDATE,TAG_AND_PUSH --terminal-verdicts FINAL_APPROVED
```

2. **Codex builds.** Use the [kickoff prompt](references/prompt-templates.md), claim a unique lease, test the candidate, then submit its commit, tree, manifest digest and receipt. Start the waiter with the same lease and expected hashes.
3. **Antigravity reviews.** Rerun the checks and sign the matching artifact or return findings. Codex advances the approved artifact to the next gate. Antigravity stops the patrol at the terminal verdict. See the [command sequence](SKILL.md).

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

## Layout

```text
SKILL.md
README.md / README.zh-CN.md
LICENSE
install.ps1 / install.sh
scripts/
  handoff_ctl.py           wait_for_agy_review.py
  compute_manifest_sha256.py
  install_payload.py       test_handoff_ctl.py
references/
  prompt-templates.md      lessons-log.md
.github/workflows/ci.yml
```

## License

Released under the [MIT License](LICENSE).
