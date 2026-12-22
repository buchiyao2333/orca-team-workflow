# Orca Team Workflow v2.1.0

A local workflow kit: approve scope, develop, independently test and review, then approve merge and release.

[中文](README.md) · [English](README.en.md)
Python 3.10+, CPython for the contract demo; standard library only. PowerShell 7+ or Git Bash.

## Complete workflow

~~~mermaid
flowchart TD
  A[PM scope and approval] --> B[Architect design] --> C[Developer freeze]
  C --> D[Independent tester] --> F[PM evidence acceptance]
  C --> E[Independent reviewer] --> F
  F -->|Fail| C
  F -->|Pass| G[Separate merge approval] --> H[Separate release approval]
~~~

The PM fixes scope and acceptance; the architect checks interfaces and risks.
The developer self-tests and freezes a version; separate tester and reviewer sessions verify that same version.
Failures return to development and a new freeze; missing evidence or version drift blocks acceptance.
Lightweight parallel split: each subtask has input, write scope, deliverable and acceptance criteria.
Disjoint tasks are dispatched concurrently, never a fixed concurrency count; dependencies stay serial.
A same-file conflict returns to the PM, never silently overwriting. New tasks, phases and roles use fresh sessions.
Quick fixes reuse a session at most twice; handoffs use files. Merge and release each need separate approval.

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

## Two offline demos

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

## Manuals and recovery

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
