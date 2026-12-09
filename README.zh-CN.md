[English](README.md) | [简体中文](README.zh-CN.md)

# Codex ↔ Antigravity 双智能体协作

Codex 或 DeepSeek Harness（dsh）按计划实施；Antigravity 独立复测并对具体产物签字。按两端的运行位置选择引擎。

| 模式 | 存储与协调方式 | 执行端 |
| --- | --- | --- |
| A · Local | 共享文件系统，操作系统文件锁和原子写入。只需 Python 标准库。 | Codex |
| B · Netdisk | 跨机百度网盘、双发件箱和逻辑序号。连接真实网盘需 BaiduPCS-Go。 | dsh（默认）或 Codex |

## 工作方式

| 功能 | 行为 |
| --- | --- |
| 写入租约 | 操作系统文件锁将状态变更串行化。旧会话收到退出码 3 时立即停止。 |
| 产物绑定 | 裁决绑定提交与清单哈希；提交时提供的 Git 树也会在后续关卡锁定。 |
| 本地等待 | Python 在模型调用之间轮询信箱。Antigravity 每十分钟巡检一次。 |
| 返工 | 验收方合并问题后打回。默认第三次打回触发熔断。 |

```mermaid
flowchart TD
    A[选择引擎] --> L[本地文件锁]
    A --> N[网盘双发件箱]
    L --> B[执行端领取租约并构建]
    N --> B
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

同时安装到 Codex 和 DeepSeek Harness，可执行 `.\install.ps1 -InstallDsh` 或 `bash ./install.sh --dsh`。第二个目标默认为 `~/.dsh/skills`，也可用 `-DshSkillsDir` 或 `--dsh-target` 指定。任一目标自检失败，两端一并回滚。

### 4. 让智能体安装或使用 Codex skill-installer

在 Codex 中输入 `$skill-installer 请从 Evanxy666-ux/codex-antigravity-dual-loop 的根目录 . 安装技能，命名为 codex-antigravity-dual-loop`。使用默认位置的安装器时，等效命令如下。

```sh
python "$HOME/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py" --repo Evanxy666-ux/codex-antigravity-dual-loop --path . --name codex-antigravity-dual-loop
```

## 本地模式三步上手

1. **Antigravity 初始化。** 双方确定计划、候选仓库、信箱和关卡。在技能根目录执行下方命令，把信箱放在仓库以外的空目录，然后启动[十分钟巡检](references/prompt-templates.md)。

```sh
python scripts/handoff_ctl.py --handoff-dir "<mailbox>" init --phases MAIN --gates CANDIDATE,TAG_AND_PUSH --terminal-verdicts FINAL_APPROVED
```

2. **Codex 构建。** 使用[开工模板](references/prompt-templates.md)领取唯一租约，复测候选物，提交 commit、tree、清单哈希和回执。用同一租约与预期哈希运行等待器。
3. **Antigravity 验收。** 独立复跑检查，签发绑定产物的裁决或合并打回。Codex 按批准的产物推进下一关；终态由 Antigravity 停表。完整命令见[技能入口](SKILL.md)。

## 跨机快速上手

1. 在两台机器安装可信的 BaiduPCS-Go 客户端，将可执行文件加入 PATH，或用 `BAIDUPCS_GO_BIN` 指定路径。Windows 运行 `.\scripts\safe_login.ps1`，其他系统运行 `bash scripts/safe_login.sh`。脚本优先复用已有会话，需要登录时由客户端直接交互。[客户端文档](https://github.com/qjfoidnh/BaiduPCS-Go)
2. 双方使用同一专用项目目录，每个角色同时仅运行一个写入者。Antigravity 在技能根目录执行下面第一条命令初始化，Codex 执行端指定 `--executor codex`，dsh 使用默认值。其余命令由执行端运行；生成清单前先准备候选文件。
3. `balanced` 下载产物、复算 SHA-256 并独立复测；`light-controller` 下载小清单和选定证据，用云端大小及 MD5 核对大文件。回执应写清实测范围，公开发布仍需独立核对 SHA-256。

```sh
python scripts/netdisk_handoff_ctl.py init --project demo --plan-path PLAN.md --executor codex --phases MAIN --gates CANDIDATE,TAG_AND_PUSH --audit-profile balanced
python scripts/netdisk_handoff_ctl.py pull-plan --project demo --out received-plan.md
python scripts/netdisk_handoff_ctl.py claim --project demo --instance-id "<unique-writer>"
python scripts/compute_manifest_sha256.py --paths build/candidate --commit "<commit>" --label candidate --out build/candidate/manifest.json
python scripts/netdisk_handoff_ctl.py submit --project demo --phase MAIN --gate CANDIDATE --lease-id "<lease>" --commit "<commit>" --release-manifest-sha256 "<digest>" --upload-dir build/candidate --remote-deliverable-dir /agent_bridge/demo/deliverables/candidate --remote-manifest-path /agent_bridge/demo/deliverables/candidate/manifest.json --summary "Candidate ready"
python scripts/wait_for_agy_verdict.py --project demo --lease-id "<lease>" --expected-commit "<commit>" --expected-manifest "<digest>"
```

提交时填写清单命令打印的摘要；清单自动排除自身。默认缓存为 `~/.dsh-netdisk-bridge/cache/<桥接根哈希>/<项目>`，可用 `DSH_NETDISK_BRIDGE_HOME` 或 `--cache-dir` 指定位置。双方分别追加事件，Codex 和 dsh 共用兼容目录名 `outbox_dsh`。验收方每轮先执行 `agy-check`，再通过 `agy-verdict` 签发绑定提交的裁决。[跨机开工模板](references/prompt-templates.md)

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

跨机模式用 `python scripts/netdisk_handoff_ctl.py <子命令> --help` 查参数。`pull-plan` 获取计划，`push` 上传交付物，`meta` 查元数据，`pull` 下载选定证据。两种控制器都支持 `reset-to-candidate` 和 `block`；跨机等待器为 `wait_for_agy_verdict.py`。

## 目录结构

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

## 许可证

本技能使用 [MIT 许可证](LICENSE)。
