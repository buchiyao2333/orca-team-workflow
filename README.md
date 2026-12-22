# Orca Team Workflow v2.1.0

面向新手的本地多角色工作流。先批准范围，再开发、独立测试和审查，最后单独批准合并与发布。

[中文](README.md) · [English](README.en.md)
Python 3.10+, CPython for the contract demo; standard library only. PowerShell 7+ or Git Bash.

## 完整工作流

~~~mermaid
flowchart TD
  A[PM scope and approval] --> B[Architect design] --> C[Developer freeze]
  C --> D[Independent tester] --> F[PM evidence acceptance]
  C --> E[Independent reviewer] --> F
  F -->|Fail| C
  F -->|Pass| G[Separate merge approval] --> H[Separate release approval]
~~~

项目经理澄清目标、写入范围、交付物、验收标准；架构师核对接口与风险。
开发者自测后冻结版本，独立测试与独立审查分别在新会话核验同一版本与证据。
失败返回开发并重新冻结；缺证据或版本不一致停报；合并与发布各需批准。
轻量模型并行拆分：无依赖时同时启动多个轻量或免费模型会话，不固定并发数。
有依赖和共享写入时串行；同文件冲突交项目经理裁决，不静默覆盖。
换子任务、阶段或角色开新会话；同子任务快修最多复用两轮，跨任务用落盘摘要交接。

~~~mermaid
flowchart TD
  A[Approved free route] --> B[Submit once]
  B -->|Success| C[Authorized cleanup only]
  B -->|Quota exhausted and not accepted| D[Next approved free route] --> B
  B -->|Unknown or denied| E[Pause and retain connection]
~~~

Seven generic fixture routes: local_bridge, local_cdp, web_direct, provider_cli,
ide_adapter, free_api, local_runtime. No accounts are bound; no silent paid fallback.
Preview initialization, apply to a fresh directory, then run doctor; restore by transaction ID.
Conflicts retain files and locks require operator inspection. The original tutorials are preserved below.

## 两个离线演示

~~~sh
python -B tools/dispatch_usage/demo.py
python -B extras/offline_contract_test.py
~~~

1. Usage: `summary=PASS`, `external_calls=0`, two fictional dispatches, one follow-up.
   Temporary data is deleted; missing Token/Tonken values stay `null` (unknown), never estimated as zero.
2. Contract: final `summary=PASS`, `scenarios=91`. Pure memory simulation only;
   no real entrypoint enforcement or model understanding is verified. Non-production only.
   `array.array` in-place mutations evade the diagnostic snapshot; see the usage manual.

Usage defaults to manual/offline; only explicit `--fetch` queries local Orca with exact task/dispatch checks.
Projects must be direct real directories under repository-relative `projects/`; ledgers and locks are ignored.
Keep existing gate switches `PATH_ONLY` and `production_enabled=false`.

## 公开手册与恢复

[Quick start](docs/quickstart.md)
[Rules](docs/rules.md)
[Orca](docs/orca.md)
[Approvals](docs/approvals.md)
[Compute](docs/compute.md)
[GitHub](docs/github.md)
[Doctor](docs/doctor.md)
[Gate](docs/orca-gate.md)
[中文教程](docs/tutorial-zh.md)
[English tutorial](docs/tutorial-en.md)
[Usage](docs/dispatch-usage.md)

[Contributing](CONTRIBUTING.md) · [v2.1.0](docs/releases/v2.1.0.md)
MIT © 2026 Orca Team Workflow contributors.
