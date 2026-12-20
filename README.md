# Orca 团队工作流

给新手的本地工作流入门：从需求审批、五角色独立协作，到免费算力入口选择和 GitHub 合并回退，全部可用 Python 3.10+ 标准库在本地演练。验收环境为 PowerShell 7+ 或 Git Bash；Windows PowerShell 5.1 未纳入验收，本仓库不改执行策略。示例只使用合成数据和本地沙箱，不调用真实 GitHub、CI、发布或算力服务。[English](README.en.md) · [MIT](LICENSE) · [贡献指南](CONTRIBUTING.md) · [三端规则](docs/rules.md)

## 快速上手

把 ZIP 解压到本地目录并进入顶层 `orca-team-workflow/`（PowerShell：`Expand-Archive ../orca-team-workflow-R1.zip -DestinationPath .`；Git Bash：`unzip ../orca-team-workflow-R1.zip`）。该顶层目录就是工作目录，`../试验 一` 是待新建的目标沙箱；先确认 `python --version` 为 3.10+。

~~~powershell
python --version
./init.ps1 --target '../试验 一' --preview
./init.ps1 --target '../试验 一' --apply --format json
python scripts/doctor.py --root '../试验 一' --format json
./init.ps1 --target '../试验 一' --apply --format json
~~~

~~~bash
python --version
bash ./init.sh --target '../试验 一' --preview
bash ./init.sh --target '../试验 一' --apply --format json
python scripts/doctor.py --root '../试验 一' --format json
bash ./init.sh --target '../试验 一' --apply --format json
~~~

核对要点：预览退出 0 且目标目录仍不存在；首次应用退出 0，`result=ok`，返回 32 位十六进制 `run_id`（恢复时要用），受管文件写入目标目录，备份与事务记录在目标的 `.orca-workflow/run-<run_id>.json`，无变化时不新增历史。`doctor` 只读输出 `{"findings":[],"summary":{"errors":0,"exit_code":0}}` 并退出 0。再次应用退出 0，全部 `unchanged`，`run_id` 为 null。

## 目录
[快速上手](#快速上手) · [角色与审批](#角色与审批) · [GitHub 离线演练](#github-离线演练) · [免费池路由](#免费池路由) · [恢复与手册](#恢复与手册)

## 角色与审批

图 1：事项先获批准再按角色派发；开发自测冻结后由独立会话对同一版本做测试与审查，有问题返工重冻，全部通过后合并与发布仍各自另批。

~~~mermaid
flowchart TD
  A[Approve requirement] --> B[Dispatch roles] --> C[Develop and freeze] --> D[Independent test and review of same version]
  D -->|Issues found| E[Rework and refreeze] --> D
  D -->|Pass| F[Separate merge approval] --> G[Separate release approval]
~~~

给项目经理的具体提示词：「事项 24，把离线计数器的重置按钮文案改为『重新开始』，只改 `docs/counter.md`；开发自测并冻结后，请用独立会话做测试和审查，最后交命令、退出码、版本和证据。」流程状态为 `draft → awaiting_approval → approved → implementing → frozen → independently_verified → accepted`，拒绝回 `draft`，测试或审查未通过进 `rework`，阻塞进 `paused`。开发交变更、冻结摘要和回滚办法；架构交范围、依赖与验收条件；测试交命令、退出码、平台与结果；审查交问题位置、影响与判定。测试和审查须用不同会话，并与开发证据注明同一冻结版（commit 或文件清单 SHA-256）、会话 ID、命令、退出码、通过项、失败项和证据路径；任一缺失、版本漂移或会话复用都不得通过。轻量模型并行拆分：项目经理先把需求拆成子任务，每项写明输入、交付物、写入范围和验收标准；写入范围不重叠且互不依赖的子任务，按当前可用额度同时启动多个轻量或免费模型会话分别负责一部分（每个会话负责一项，不固定并发数，不写私人配置）；存在依赖、共享文件写入或合并操作时串行，全部完成后由项目经理逐项汇总核对，再组织独立测试和独立审查核对同一冻结版。例：把需求拆为 A「只改 `docs/counter.md` 的重置按钮文案与说明」和 B「只改 `docs/quickstart.md` 的对应说明」——两者写入范围不同且无依赖，可同时派两个轻量免费会话各自自测并交摘要；若 B 需引用 A 的新文案，或两者都要改同一文件，则先 A 后 B 串行；若仍出现同文件冲突，保留两份改动并按批准范围由项目经理裁决或退回返工，不静默覆盖；开发按模块使用不同会话，测试和审查仍独立于全部开发会话。优先获批的轻量免费模型，按任务需要在 low、medium、high、xhigh 中选档，不静默升到付费。

## GitHub 离线演练

单一下载即用的虚构案例：`example-team/offline-counter-demo` 的 Issue 24「离线计数器文案」、PR 24、分支 `issue-24`。按 [GitHub 协作手册](docs/github.md) 的顺序：读 Issue 与分工 → 建隔离分支/worktree → 只提交批准文件并冻结 SHA → 推送开 PR → CI 首轮失败禁止合并 → 返工与独立审查修复并同版复验 → 另批合并与发布 → `git revert` 生成回退 PR 并另批发布修正版。**手册中的 `gh`、`git`、CI 和发布命令是真实服务示例，只在有对应权限和批准时由获授权者执行；下列演练全部离线模拟，不调用 `gh`、GitHub 或 CI。** 真实 CI 依赖仓库的分支保护与必过检查设置，本交付不附带 `.github/workflows`；离线演练只用本地夹具验证失败关卡。

~~~text
python scripts/offline_demo.py github --scenario full-cycle
python scripts/offline_demo.py github --scenario no-release
python scripts/offline_demo.py approvals --scenario recycle-due-no-confirm
~~~

运行核对：`full-cycle` 退出 0，`decision=completed`，八步记录同一案例，含 CI 失败阻止合并、修复断言、审查返工、同版独立验证 `same_version_verified`、合并提交、发布 `v0.1.1`、回退 PR 与修正版 `v0.1.2`；`no-release` 退出 3，`decision=blocked`，原因 `release_approval_missing`，停在已合并；`recycle-due-no-confirm` 退出 3，原因 `confirmation_missing`，先输出 `register`，再输出 `reminder_due`、`retain`，无 `simulated_recycle`，零回收动作。拒绝场景 `no-merge`、`old-sha`、`open-review`、`shared-session`、`revert-conflict` 同样退出 3，未知场景退出 2。回收候选只在到期（满三天，脚本判定 `days` 大于等于 3）、明确确认且路径、归属、内容均未变时模拟进入 Windows 回收站；未到期、成品保护、内容变化都保留并记录，回收失败由真实通道处理，离线夹具不模拟此分支，真实回收后的还原见 [审批与回收手册](docs/approvals.md)。

## 免费池路由

图 2：只选已批准、明确免费且能力匹配的入口；额度耗尽且回执证明请求未被受理时，才换下一个已批准免费入口且每路只提交一次；状态不明、权限拒绝或切换失败立即暂停并保留原连接。

~~~mermaid
flowchart TD
  A[Choose approved free route] --> B[Send same request once]
  B -->|Success| C[Check cleanup permission] --> D[Release only own authorized connection]
  B -->|Quota exhausted and not accepted| E[Mark exhausted and try next approved free route] --> B
  B -->|Unknown or denied or switch failed| F[Pause and retain connection]
~~~

七个入口是通用接入方式，不是七个具体厂商服务：`local_bridge` 本地桥接、`local_cdp` 浏览器自动化、`web_direct` 直接网页、`provider_cli` 提供方命令行、`ide_adapter` IDE 集成、`free_api` 免费 API 适配器、`local_runtime` 本地模型运行时。按任务类型、批准范围和额度选择：需要浏览器交互时选经批准的浏览器入口，确定性离线处理优先已就绪的本地运行时；真实通道映射、账号和收尾须另批，本交付仅含离线 `fixture` 适配器，不绑定账号、端口或私有工具。

~~~text
python scripts/offline_demo.py compute --first local_bridge --scenario success
python scripts/offline_demo.py compute --first local_bridge --scenario quota
python scripts/offline_demo.py compute --first local_bridge --scenario missing
~~~

运行核对（`--first` 可换任一入口；其余输入 `permission`、`stale`、`unknown`、`disconnected`、`exhausted`、`no-eligible`、`workspace-conflict`、`switch-failed`、`shared`、`cleanup-denied` 见 [免费池手册](docs/compute.md)）：`success` 退出 0，记录 `simulated_release`；`quota` 退出 0，首个入口 `quota_exhausted` 且 `retained`，确定未受理后只换下一个已批准免费入口并成功；`missing` 退出 3，只提交一次并 `paused_unknown`、`retained`，无重试、换路、断连或清场。超时、回执缺失/过期、权限拒绝、工作区冲突、切换失败和全池耗尽都不得故障转移到付费服务。

## 恢复与手册
冲突与恢复：预览或应用返回 3 时，查看 JSON 中 `files[].action=conflict` 定位冲突文件，`restore` 冲突路径见 `issues`，待恢复事务也按 `issues` 查，绝不覆盖不同内容；首次应用前已有的同名不同内容需手工归并或换新目标，已管理文件被改动时先修回摘要。撤回时在**同一入口和同一目标**上把 `--apply` 换成 `--restore <run_id>`；恢复冲突会整批保留文件并列出相对路径，人工处理后再重试；同一 ID 再次恢复退出 0 且无变化。遗留锁须先核实原进程已退出，再由操作者处理，禁止按超时猜测强拆。退出码按工具分列：`doctor` 对坏模型覆盖返回 1、I/O 失败返回 2；`scripts/init_workspace.py` 对参数或路径错误返回 2、I/O 失败返回 4。公开模型覆盖只在显式 `--models` 下读取工作区内文件并校验合并结果，例如 `python scripts/doctor.py --root . --models models.local.json --format json`，格式与排错见 [体检手册](docs/doctor.md)。

完整手册：[快速开始](docs/quickstart.md) · [三端规则](docs/rules.md) · [Orca 五角色](docs/orca.md) · [审批与回收](docs/approvals.md) · [免费池](docs/compute.md) · [GitHub 协作](docs/github.md) · [体检](docs/doctor.md)。三端规则入口 `AGENTS.md`、`CLAUDE.md`、`.agent/rules/orca-team-workflow.md` 仅完成静态核对，不声称客户端已实际加载；问题恢复请回到原工作区并核对入口。MIT © 2026 Orca Team Workflow contributors。
