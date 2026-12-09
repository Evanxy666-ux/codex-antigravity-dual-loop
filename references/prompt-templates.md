# Copyable kickoff and patrol prompts

Replace each angle-bracket field with a value from the agreed plan. Keep the mailbox outside the checkout. Antigravity initializes it and starts its patrol before handing the writer prompt to Codex.

## 1. Full release / 完整三关

```text
Codex: implement <plan> in <candidate checkout>. Use mailbox <mailbox>, phase <phase>,
gates CANDIDATE,FORMAL_CUTOVER,TAG_AND_PUSH. Claim a unique writer lease and heartbeat.
Rehearse migration and rollback on <isolated target>. Submit the commit, tree, manifest and receipt.
Wait for independent approval at each gate. Cut over only to <authorized target> and publish
only to <authorized remote> on the approved commit. Stop immediately on fencing exit code 3.
```

```text
Codex：按 <计划> 在 <候选仓库> 实施，使用 <信箱>、<阶段> 和三关
CANDIDATE,FORMAL_CUTOVER,TAG_AND_PUSH。领取唯一租约并发送心跳。
在 <隔离目标> 演练迁移和回滚，提交 commit、tree、manifest 和回执。每关等待独立签字；
仅向 <已授权目标> 切换，仅将批准的提交推到 <已授权远端>。围栏退出码 3 时立即停手。
```

## 2. Repository publication / 仓库两关发布

```text
Codex: release <version> from <checkout> under <plan>. Use <mailbox>, <phase>,
CANDIDATE,TAG_AND_PUSH. Claim and retain one lease. Run tests, scan history and the offline
package, exercise its installer and submit a sealed candidate. After CANDIDATE_APPROVED,
verify the locked commit/tree/manifest and the user's authorization for <visibility and remote>.
Tag, push, verify refs and publish the package. Submit the receipt and wait for FINAL_APPROVED.
```

```text
Codex：按 <计划> 从 <仓库> 发布 <版本>。使用 <信箱>、<阶段> 和 CANDIDATE,TAG_AND_PUSH。
每次提交使用同一租约。跑单测、扫描 Git 历史和离线包、演练安装，提交候选回执。
收到 CANDIDATE_APPROVED 后核对三项锁值及用户对 <可见性与远端> 的授权。
打标、推送、核对远端引用并发布附件，提交发布回执并等待 FINAL_APPROVED。
```

## 3. Local deliverable / 轻量单关

```text
Codex: complete <deliverable> under <plan> in <workspace>. Use <mailbox>, <phase> and CANDIDATE.
For non-Git inputs have Antigravity initialize with --allow-non-git. Claim your lease, test,
hash the deliverable and submit <commit or version>, manifest and receipt. Wait for <terminal verdict>.
```

```text
Codex：在 <工作区> 按 <计划> 完成 <交付物>。使用 <信箱>、<阶段> 和单关 CANDIDATE。
非 Git 交付由 Antigravity 初始化时指定 --allow-non-git。领取租约，测试并生成清单，
提交 <commit 或版本号>、清单哈希与回执，等待 <终态裁决>。
```

## 4. Confirm a policy change / 策略变更双通道确认

```text
Antigravity: record <old scope>, <new scope>, <destination> and <limits> in <authorization file>.
User to active Codex: I authorize <exact change> for the writer instance and lease identified
in <authorization file>. Verify both identifiers against your claim before acting.
```

```text
Antigravity：将 <原范围>、<新范围>、<接收方> 和 <限制> 写入 <授权文件>。
用户向当前 Codex 确认：我授权 <精确变更>，仅适用于 <授权文件> 对应的实例和租约；
执行前核对两项标识与本会话领取记录一致。
```

## 5. Ten-minute patrol / 十分钟巡检

```text
Antigravity: every ten minutes run agy-check in <mailbox> first. On NO_OP report phase, gate
and status, then end this tick. On REVIEW_REQUIRED enter agy-begin-review; independently inspect
integrity, rerun tests and follow user-facing entry points. Record one SHA-bound verdict covering
all three tiers. Verify live refs, release assets and CI at the publication gate.
On TERMINAL_STOP remove this patrol and report the final evidence to the user.
```

```text
Antigravity：每十分钟先对 <信箱> 执行 agy-check。NO_OP 时报告阶段、关卡和状态后结束本轮。
REVIEW_REQUIRED 时执行 agy-begin-review，独立核对完整性、复跑测试并从用户入口验收，
合并三层发现后签发绑定哈希的裁决。发布关实查远端引用、Release 附件和 CI。
TERMINAL_STOP 时移除巡检任务，并向用户报告验收结果。
```

## 6. Netdisk kickoff / 跨机网盘开工

```text
Antigravity: initialize project <slug> under <bridge root> with --executor <dsh|codex>,
--audit-profile <balanced|light-controller>, phases <phases> and gates <gates>. Start a ten-minute patrol.
Executor: pull the plan, claim a unique lease, build in <checkout>, generate the dual-hash manifest,
upload <deliverable> into the project, submit its commit and manifest SHA-256, then run wait_for_agy_verdict.py.
Balanced reviewer: download the approved scope, recompute SHA-256 and rerun tests.
Light controller: verify remote size/MD5, pull the small manifest and evidence, and name each untested step.
For a policy change, record the exact scope in the mailbox and obtain direct user confirmation.
```

```text
Antigravity：在 <桥接根> 建立 <项目>，指定 --executor <dsh|codex>、--audit-profile <balanced|light-controller>、
<阶段> 和 <关卡>，启动十分钟巡检。执行端拉取计划、领取租约、构建 <交付物> 并生成双哈希清单。
上传到项目交付目录后，提交 commit 和清单 SHA-256，再运行 wait_for_agy_verdict.py。
balanced 验收方下载授权范围内的完整产物，复算 SHA-256 并复跑测试；light-controller 核对云端大小和 MD5，
下载小清单与选定证据，逐项记录未实测部分。权限变更须写入信箱，并由用户在执行端会话直接确认。
```
