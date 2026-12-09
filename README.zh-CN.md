[English](README.md) | [简体中文](README.zh-CN.md)

# Codex ↔ Antigravity 双智能体协作

这项技能让两个智能体按同一份计划交接工作。Codex 实施并发布，Antigravity 独立复测并对具体产物签字。双方通过本地共享目录交换状态和验收证据。

## 工作方式

| 功能 | 行为 |
| --- | --- |
| 写入租约 | 操作系统文件锁将状态变更串行化。旧会话收到退出码 3 时立即停止。 |
| 产物绑定 | 裁决绑定提交与清单哈希；提交时提供的 Git 树也会在后续关卡锁定。 |
| 本地等待 | Python 在模型调用之间轮询信箱。Antigravity 每十分钟巡检一次。 |
| 返工 | 验收方合并问题后打回。默认第三次打回触发熔断。 |

```mermaid
flowchart TD
    A[Antigravity 初始化信箱] --> B[Codex 领取租约并构建]
    B --> C[提交候选并本地等待]
    C --> D{独立验收}
    D -->|打回| B
    D -->|通过| E{下一关}
    E -->|正式切换| F[部署锁定产物并提交证据]
    E -->|公开发布| G[推送批准的标签并发布]
    F --> H[核验实际部署]
    H --> E
    G --> I[核验远端引用及附件]
    I --> J[终审签字并停表]
    E -->|末关完成| J
```

## 环境要求

运行需要 Python 3.10+ 及其标准库。使用 Git 关卡需要 Git，发布还需要目标远端的访问权限。双方都要能访问信箱目录，由 Antigravity 的调度器运行巡检。

## 安装

任选一种方式。

### 1. 使用 Skills CLI

```sh
npx skills add Evanxy666-ux/codex-antigravity-dual-loop
```

### 2. 直接克隆到技能目录

**macOS / Linux**

```sh
git clone https://github.com/Evanxy666-ux/codex-antigravity-dual-loop.git ~/.agents/skills/codex-antigravity-dual-loop
```

**Windows PowerShell**

```powershell
git clone https://github.com/Evanxy666-ux/codex-antigravity-dual-loop.git (Join-Path $env:USERPROFILE '.agents/skills/codex-antigravity-dual-loop')
```

后续在该克隆目录执行 `git pull` 即可升级。

### 3. 一键脚本或离线 ZIP

将仓库克隆到工作目录，或解压 [Releases](https://github.com/Evanxy666-ux/codex-antigravity-dual-loop/releases) 中的 ZIP。在安装脚本所在目录执行以下命令。

**Windows PowerShell**

```powershell
.\install.ps1
```

**macOS / Linux**

```sh
bash ./install.sh
```

脚本先在 `~/.agents/skills` 下暂存运行文件，再切换到新版本并运行单测。自检失败会恢复旧版本。可用 `.\install.ps1 -TargetSkillsDir <目录>` 或 `bash ./install.sh <目录>` 指定其他位置。PowerShell 支持 `-PythonExe` 和 `-SkipTest`，Bash 可通过 `PYTHON` 指定解释器。

### 4. 让智能体安装或使用 Codex skill-installer

在 Codex 中输入 `$skill-installer 请从 Evanxy666-ux/codex-antigravity-dual-loop 的根目录 . 安装技能，命名为 codex-antigravity-dual-loop`。使用默认位置的安装器时，等效命令如下。

```sh
python "$HOME/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py" --repo Evanxy666-ux/codex-antigravity-dual-loop --path . --name codex-antigravity-dual-loop
```

## 三步上手

1. **Antigravity 初始化。** 双方确定计划、候选仓库、信箱和关卡。在技能根目录执行下方命令，把信箱放在仓库以外的空目录，然后启动[十分钟巡检](references/prompt-templates.md)。

```sh
python scripts/handoff_ctl.py --handoff-dir "<mailbox>" init --phases MAIN --gates CANDIDATE,TAG_AND_PUSH --terminal-verdicts FINAL_APPROVED
```

2. **Codex 构建。** 使用[开工模板](references/prompt-templates.md)领取唯一租约，复测候选物，提交 commit、tree、清单哈希和回执。用同一租约与预期哈希运行等待器。
3. **Antigravity 验收。** 独立复跑检查，签发绑定产物的裁决或合并打回。Codex 按批准的产物推进下一关；终态由 Antigravity 停表。完整命令见[技能入口](SKILL.md)。

## 关卡配置

| `--gates` | 适用场景 |
| --- | --- |
| `CANDIDATE,FORMAL_CUTOVER,TAG_AND_PUSH` | 正式部署后发布。 |
| `CANDIDATE,TAG_AND_PUSH` | 发布独立验收过的仓库快照。 |
| `CANDIDATE` | 本地交付。非 Git 产物加 `--allow-non-git`，用版本号及清单标识。 |

## CLI 速查

用 `python scripts/handoff_ctl.py <子命令> --help` 查看参数。`--handoff-dir`、`--state-file`、`--board-file` 均可放在子命令前或后。

| 命令或脚本 | 用途 |
| --- | --- |
| `init`、`status` | 初始化或查询信箱。 |
| `claim`、`heartbeat` | 领取租约、发送心跳。 |
| `submit`、`reset-to-candidate` | 提交证据或回到候选关重做。 |
| `agy-check`、`agy-begin-review`、`agy-verdict` | 巡检、开始验收、签发裁决。 |
| `block` | 登记需要用户处理的阻塞。 |
| `compute_manifest_sha256.py` | 生成确定性文件清单，输出哈希。 |
| `wait_for_agy_review.py` | 等待与提交匹配的裁决。超时后继续运行。 |

## 目录结构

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

## 许可证

本技能使用 [MIT 许可证](LICENSE)。
