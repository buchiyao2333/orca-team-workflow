# Orca 团队工作流

这是一套写给新手看的本地多智能体协作模板。它把“先审批再动手、五个角色分开干活、免费算力入口按规矩切换、代码合并不出错且能随时回退”整合成一套开箱即用的流程。

所有示例和演练都只依赖 Python 3.10+ 标准库，在本地沙箱文件夹里用虚构数据跑完，不会调用真实的 GitHub、CI、发布平台或外部算力服务，也不需要填写任何账号密码或密钥。

[English（含英文流程图）](README.en.md) · [MIT 许可](LICENSE) · [贡献指南](CONTRIBUTING.md) · [三端规则](docs/rules.md)

## 目录

[它能帮你做什么](#它能帮你做什么) · [快速上手](#快速上手) · [角色分工、审批与并行拆分](#角色分工审批与并行拆分) · [GitHub 离线演练](#github-离线演练) · [免费算力池路由](#免费算力池路由) · [冲突处理与恢复](#冲突处理与恢复) · [开箱即用：提示词与三端规则模板](#开箱即用提示词与三端规则模板) · [完整手册导航](#完整手册导航)

## 它能帮你做什么

| 常见痛点 | 这套工作流的做法 |
| :--- | :--- |
| AI 直接改代码，改坏了不好查 | 先提需求并得到批准，再安排架构、开发、测试、审查各司其职，合并与发布分别另行批准 |
| 同一个会话又写又测，容易“自己说自己对” | 测试和审查必须在独立会话里核对同一份冻结版本；小改动（例如不超过 3 个纯文档）可由开发自测加 1 路独立审查，代码与配置则要求三方独立会话 |
| 任务一多全排队，效率低 | 把没有依赖关系、不改同一文件的子任务拆开，跨渠道错峰交给多个轻量或免费模型并行完成 |
| 免费额度用完或报错就乱重试、乱切付费 | 内置 7 个通用免费入口，只有确定额度用尽且请求没被受理时才换下一个入口；状态不明或权限不足时立刻暂停并保留原连接 |
| 不敢在真实仓库里练手 | 提供完整的离线模拟脚本和本地体检工具，随时可以在空文件夹里反复试错、一键撤回 |

## 快速上手

### 运行前准备

- **Python 版本**：请先确认已安装 Python 3.10 或更高版本（运行 `python --version` 查看）。
- **终端环境**：推荐使用 PowerShell 7+ 或 Git Bash。Windows PowerShell 5.1 未纳入验收范围，本仓库也不会修改你的系统执行策略。
- **获取仓库**：可通过 `git clone <仓库地址>` 克隆本仓库，或下载 ZIP 解压到本地任意目录后，进入顶层的 `orca-team-workflow/` 文件夹。下面的 `../试验 一` 是将要新建的练习用沙箱目录（故意包含空格和中文，用来验证路径兼容性）。

### 使用 PowerShell 7+ 体验

~~~powershell
python --version
./init.ps1 --target '../试验 一' --preview
./init.ps1 --target '../试验 一' --apply --format json
python scripts/doctor.py --root '../试验 一' --format json
./init.ps1 --target '../试验 一' --apply --format json
~~~

### 使用 Git Bash 体验

~~~bash
python --version
bash ./init.sh --target '../试验 一' --preview
bash ./init.sh --target '../试验 一' --apply --format json
python scripts/doctor.py --root '../试验 一' --format json
bash ./init.sh --target '../试验 一' --apply --format json
~~~

### 看到这些结果就说明跑通了

- **预览命令（`--preview`）**：退出码为 `0`，目标目录 `../试验 一` 此时还没有被创建。
- **首次应用（`--apply`）**：退出码为 `0`，输出里包含 `result=ok`，并返回一个 32 位十六进制的 `run_id`。请保留这个编号，后面想撤回改动时会用到它。所有受管文件会写入目标目录，操作记录和备份保存在目标目录的 `.orca-workflow/run-<run_id>.json`。
- **体检命令（`doctor.py`）**：只读检查，不修改任何文件。正常会输出 `{"findings":[],"summary":{"errors":0,"exit_code":0}}`，退出码为 `0`。
- **再次应用**：由于没有新改动，退出码为 `0`，每个文件的动作都是 `unchanged`，`run_id` 为 `null`，也不会多出多余的历史记录。

仓库自带 44 项离线自动化测试，随时可在仓库根目录运行 `python -B -m unittest discover -s tests -v` 一键验证全部流程与边界。

## 角色分工、审批与并行拆分

下面这张图展示了从提出需求到最终发布的完整节奏：只有需求获得批准后才会开始派工；开发完成自测并冻结版本后，必须由独立会话对同一版本做测试和审查；只要发现问题就返工并重新冻结；即使全部通过，合并代码和正式发布仍然需要各自单独批准。

~~~mermaid
flowchart TD
  A[批准需求] --> B[派发角色] --> C[开发与冻结] --> D[同版独立测试与审查]
  D -->|发现问题| E[返工并重新冻结] --> D
  D -->|通过| F[另批合并] --> G[另批发布]
~~~

### 可以直接参考的项目经理提示词

如果你是第一次使用，可以像下面这样把需求交代给项目经理：

> 请帮我把登录页的“提交”按钮文案改成“立即登录”，只修改对应的页面文案和说明文档。先由开发完成自测并冻结版本，再安排独立的测试和审查会话核对同一份改动，最后把运行命令、退出码、版本号和检查记录整理给我。

### 流程状态怎么走

正常情况下，一条需求会按这个顺序推进：`draft → awaiting_approval → approved → implementing → frozen → independently_verified → accepted`。如果需求被拒绝会退回 `draft`，测试或审查没通过会进入 `rework` 返工，遇到外部卡点则进入 `paused` 等待处理。

### 各角色需要交出什么

| 角色 | 主要交付物 | 留证要求 |
| :--- | :--- | :--- |
| 架构 | 改动范围、依赖关系和验收条件 | 说清改什么、不改什么、怎么算做完 |
| 开发 | 具体变更、冻结摘要和回滚办法 | 附上冻结版本号（commit 或清单 SHA-256） |
| 测试 | 运行命令、退出码、平台信息和结果 | 在独立会话中核对同一冻结版本 |
| 审查 | 问题位置、影响说明和最终判定 | 与开发、测试保持会话独立，并保留证据路径 |

只要缺少任何一项关键信息、版本对不上，或者复用了同一个会话，这一步就不能算通过。平时优先选择已批准的轻量或免费模型，再按任务难度在 `low`、`medium`、`high`、`xhigh` 之间选择合适档位，不会悄悄升级成付费模型。

### 轻量模型并行拆分

当一个需求可以拆成好几块时，项目经理会先把需求拆成子任务，并给每一项写清楚输入内容、交付物、写入范围和验收标准：

- **什么情况可以并行**：各子任务之间没有先后依赖，写入范围也不重叠。此时可以根据当前可用额度，同时启动多个轻量或免费模型会话分别负责一部分（每个会话专注一项任务，不固定并发数，也不把私人配置写进仓库），尽量跨渠道错峰运行以减少排队或限流。
- **什么情况必须串行**：只要存在依赖关系、需要改同一个文件，或者涉及最后的合并操作，就按顺序串行执行，等全部子任务完成后再由项目经理逐项汇总核对，然后组织独立的测试和审查核对同一冻结版本。
- **遇到冲突怎么处理**：万一还是出现了同文件冲突，保留两份改动并交给项目经理按批准范围裁决，或者退回返工，绝不静默覆盖任何一方的成果。

举个简单例子：如果任务 A 只改 `docs/counter.md` 的按钮说明，任务 B 只改 `docs/quickstart.md` 的操作步骤，两者写入范围互不重叠也没有依赖，就可以并行交给两个轻量免费会话各自自测并提交摘要；如果 B 必须引用 A 刚改好的新文案，或者两者都要动同一个文件，就必须先做 A 再做 B 串行推进。

## GitHub 离线演练

仓库内置了一个虚构的练习项目：`example-team/offline-counter-demo`，包含 Issue 24、PR 24 和分支 `issue-24`。它按 [GitHub 协作手册](docs/github.md) 的顺序，把常见协作关卡在本地完整跑了一遍：先读 Issue 划清范围，建隔离分支，只提交获批文件并冻结版本，开 PR 后模拟首轮 CI 失败禁止合并，返工修复并用独立会话同版复验，分别批准合并与发布，最后再演示如何用 `git revert` 生成回退 PR 并发布修正版。

**说明**：手册里展示的 `gh`、`git`、CI 和发布命令只是真实场景的示例，真正执行需要对应权限和批准。下面的演练命令全部在本地离线运行，不会调用真实的 `gh`、GitHub 或 CI，本仓库也不附带 `.github/workflows` 文件。

~~~text
python scripts/offline_demo.py github --scenario full-cycle
python scripts/offline_demo.py github --scenario no-release
python scripts/offline_demo.py approvals --scenario recycle-due-no-confirm
~~~

| 演练场景 | 预期退出码 | 你会看到的结果 |
| :--- | :---: | :--- |
| `full-cycle` | 0 | `decision=completed`，8 个步骤完整走完，包括 CI 失败拦截合并、修复后同版复验 `same_version_verified`、发布 `v0.1.1` 以及回退修正版 `v0.1.2` |
| `no-release` | 3 | `decision=blocked`，原因 `release_approval_missing`，流程停在“已合并、等待发布批准” |
| `recycle-due-no-confirm` | 3 | 原因 `confirmation_missing`，依次输出 `register`、`reminder_due`、`retain`，不会执行任何模拟回收动作 |

除了上面的例子，`no-merge`、`old-sha`、`open-review`、`shared-session`、`revert-conflict` 等拒绝场景也会返回退出码 `3`，传入未知场景则返回 `2`。关于文件回收提醒（满三天且经过明确确认、路径和内容都没变时才模拟移入 Windows 回收站）以及真实回收后的还原步骤，可以查看 [审批与回收手册](docs/approvals.md)。

## 免费算力池路由

这张图说明了免费算力入口的选择原则：只使用已批准、明确免费且能力匹配的入口；只有在额度耗尽并且回执证明请求没有被受理时，才换下一个免费入口，每个入口只提交一次；遇到状态不明、权限被拒或切换失败，立即暂停并保留原连接。

~~~mermaid
flowchart TD
  A[选择已批准免费入口] --> B[同一请求仅提交一次]
  B -->|成功| C[检查清场权限] --> D[仅释放自有授权连接]
  B -->|额度耗尽且未受理| E[标记耗尽并换下一个免费入口] --> B
  B -->|状态不明或拒权或切换失败| F[暂停并保留原连接]
~~~

### 7 个通用入口一览

这 7 个名字代表通用的接入方式，不绑定任何具体厂商、账号、端口或私有工具。当前交付只包含离线的 `fixture` 适配器，方便你先理解路由逻辑：

| 入口名称 | 通用含义 | 适用场景 |
| :--- | :--- | :--- |
| `local_bridge` | 本地桥接 | 通过本地桥接转发请求 |
| `local_cdp` | 浏览器自动化 | 需要驱动本地浏览器页面交互时 |
| `web_direct` | 直接网页 | 走获批的网页端入口 |
| `provider_cli` | 提供方命令行 | 调用获批的官方命令行工具 |
| `ide_adapter` | IDE 集成 | 通过编辑器内置集成能力执行 |
| `free_api` | 免费 API 适配器 | 调用明确免费的 API 额度 |
| `local_runtime` | 本地模型运行时 | 适合优先考虑的确定性离线处理 |

### 跑三条离线路由命令试试

~~~text
python scripts/offline_demo.py compute --first local_bridge --scenario success
python scripts/offline_demo.py compute --first local_bridge --scenario quota
python scripts/offline_demo.py compute --first local_bridge --scenario missing
~~~

- **`success`**：退出码为 `0`，请求一次成功，记录 `simulated_release`。
- **`quota`**：退出码为 `0`，首个入口标记为 `quota_exhausted` 并保留原连接，确认未被受理后切换到下一个已批准免费入口并成功。
- **`missing`**：退出码为 `3`，只提交一次后记录 `paused_unknown` 并保留连接，不做重试、换路、断连或清场。

无论是超时、回执缺失或过期、权限拒绝、工作区冲突、切换失败，还是全部免费入口都耗尽，都不会自动切换到付费服务。`--first` 参数可以换成上面任意一个入口名称，其他测试场景请参考 [免费池手册](docs/compute.md)。

## 冲突处理与恢复

遇到问题时不用慌，这套工具默认不会覆盖你已有的不同内容。你可以按下面这张表快速定位和处理：

| 情况 | 怎么排查与处理 |
| :--- | :--- |
| 预览或应用返回退出码 `3` | 查看输出 JSON 里的 `files[].action=conflict` 找到冲突文件。如果是首次应用前就存在的同名不同内容文件，可以手工合并或换一个新目标目录；如果是受管文件被改动了，先恢复成原内容再重试 |
| 想要撤回某次应用 | 在**同一个入口和同一个目标目录**上，把 `--apply` 换成 `--restore <run_id>`。如果恢复时遇到冲突，工具会整批保留文件并在 `issues` 里列出相对路径，处理后再重试；同一个 `run_id` 重复恢复会退出 `0` 且无变化 |
| 看到遗留锁文件提示 | 先确认原来的进程确实已经退出，再由人工处理，不要靠猜超时时间强行删锁 |
| 想用自定义模型配置做体检 | 只有在显式传入 `--models` 时才会读取工作区内的覆盖文件，例如 `python scripts/doctor.py --root . --models models.local.json --format json`。格式要求见 [体检手册](docs/doctor.md) |
| 常用工具退出码速查 | `doctor.py`：配置错误返回 `1`，读写失败返回 `2`。`scripts/init_workspace.py`：参数或路径错误返回 `2`，冲突返回 `3`，读写失败返回 `4` |

## 开箱即用：提示词与三端规则模板

如果你想直接把这套协作规则用到自己的工具里，下面这些模板已经做好脱敏，可直接复制并按需调整：

| 模板文件 | 适用位置与说明 |
| :--- | :--- |
| [项目经理完整提示词](templates/roles/pm.md) | 含可直接复制到 Orca Bot `SOUL.md` 的完整提示词（其余 4 角色见 [架构](templates/roles/architect.md) / [开发](templates/roles/developer.md) / [测试](templates/roles/tester.md) / [审查](templates/roles/reviewer.md)） |
| [Codex 规则模板](AGENTS.md) | 复制到 Codex 工作区或全局规则目录 |
| [Claude 规则模板](CLAUDE.md) | 复制到 Claude 工作区或全局规则目录 |
| [Antigravity 规则模板](.agent/rules/orca-team-workflow.md) | 复制到 Antigravity 工作区规则目录 |

## 完整手册导航

想深入了解某一部分，可以直接打开下面对应的手册：

| 手册 | 内容简介 |
| :--- | :--- |
| [快速开始](docs/quickstart.md) | 详细的本地初始化、沙箱验证与常用命令 |
| [三端规则](docs/rules.md) | 工作区规则入口说明与开源检索边界 |
| [Orca 五角色](docs/orca.md) | 角色职责、分级验收、并行拆分与派工规范 |
| [审批与回收](docs/approvals.md) | 审批关卡、回收提醒条件与还原流程 |
| [免费池](docs/compute.md) | 七入口路由、异常暂停规则与脱敏诊断建议 |
| [GitHub 协作](docs/github.md) | 分支隔离、CI 拦截、独立复验与回退发布流程 |
| [体检](docs/doctor.md) | `doctor.py` 检查项、模型覆盖格式与排错指南 |

说明：仓库里的三个规则入口文件 `AGENTS.md`、`CLAUDE.md` 和 `.agent/rules/orca-team-workflow.md` 目前只完成了静态核对，不代表各客户端已经实际加载它们。需要恢复工作时，请回到原工作区并核对对应入口文件。

MIT © 2026 Orca Team Workflow contributors
