# GitHub 从 Issue 到回退

[首页](../README.md) · [English](../README.en.md)

## 前提

单一虚构案例 example-team/offline-counter-demo 的 Issue 24「离线计数器文案」、PR 24、分支 issue-24。表里的真实命令只给已授权操作者参考，使用相应仓库权限，每个远端动作检查授权。

## 步骤

按下表顺序阅读。同一冻结版做独立测试与审查。

## 示例

`python scripts/offline_demo.py github --scenario full-cycle` 在本地读取夹具，输出八步，包含 CI 失败、开发返工、独立审查修复和同版再验。

| 步骤 | 真实命令示例 | 预期与异常处理 |
| --- | --- | --- |
| 1 Issue | `gh issue view 24` | 核对事项、负责人、范围。权限或范围不符即停。 |
| 2 隔离 | `git worktree add -b issue-24 ../issue-24 main` | 核对基线和目录，已有目录或分支先查归属，另选隔离位置。 |
| 3 提交 | `git diff -- docs/counter.md` → `git add docs/counter.md` → `git commit -m "Clarify counter label"` → `git rev-parse HEAD` | 自测，检查暂存内容，记 SHA。剔除无关变更。 |
| 4 PR | `git push -u origin issue-24` → `gh pr create --base main --head issue-24 --body "Closes #24"` | 获准推送后关联 Issue，远端失败保留本地分支。 |
| 5 CI | `gh pr checks 24` | 首次失败禁止合并。定位文案断言，修复后冻结新版。 |
| 6 审查 | `gh pr diff 24` → `gh pr view 24 --json headRefOid` | 修复重置按钮语境，再冻结，核对该 SHA 的 CI、测试与审查。 |
| 7 合并与发布 | `gh pr merge 24 --merge` → `gh release create v0.1.1 --target "$approved_commit"` | 合并和发布分开审批，先将 approved_commit 设为批准的合并 SHA，并记录提交和标签。 |
| 8 回退 | `git revert -m 1 "$approved_commit"` | 开新分支和 PR，复验、另批合并与修正版。先核查父提交，再决定 -m 的主线。冲突时停报。 |

## 验收

`decision=completed` 退出 0，同一案例贯穿八步，具备冻结版本、三个独立合成会话、CI 失败阻止合并与返工、同版独立复验、合并提交、发布 `v0.1.1`、回退 PR 和修正版 `v0.1.2`；`no-merge`、`no-release`、`old-sha`、`open-review`、`shared-session`、`revert-conflict` 均退出 3。演练只读取本地 JSON，不执行表中真实命令。

## 排错

no-merge、no-release、old-sha、open-review、shared-session、revert-conflict 均退出 3，核对未越过对应关卡。未知场景退出 2。

## 恢复

CI 或审查失败保留旧证据并生成新冻结版；回退冲突停报，核实确为未完成 revert 后可执行 `git revert --abort`。已发布版本另发获批修正版，保留旧标签和共享历史。
