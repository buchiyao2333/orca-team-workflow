# Dispatch usage and contract demos / 派工用量与契约演练

[中文首页](../README.md) · [English home](../README.en.md)

## 前提

Python 3.10+, standard library only. Contract simulation requires CPython behavior.
Only synthetic data is used by the demos. These prototypes are non-production.
The original gate retains `PATH_ONLY` and `production_enabled=false`.

## 步骤

Run both commands below from the repository root. Usage data lives only in a temporary
`projects/fictional` directory and is removed on exit. Normal CLI use requires an existing,
absolute project directory directly under this repository's `projects/` directory.
Nested paths, symbolic redirects and stale locks are rejected. The repository ignores
`projects/`, `dispatch_usage.json`, `.dispatch_usage.lock` and atomic temporary files.

`usage.py record --project ABSOLUTE_PROJECT --task demo_task --dispatch demo_dispatch`
records manual metadata. `usage.py summary --project ABSOLUTE_PROJECT` aggregates it.
Replace ABSOLUTE_PROJECT with that real directory; these are syntax examples, not demo commands.
Default record/summary never call Orca. `--runtime-stdin` reads only the runtime allowlist.
Only explicit `record --fetch` calls local `orca orchestration dispatch-show --task ... --json`.
It requires executable `orca` on PATH, and rejects both task and dispatch mismatches.
Receipt fields and manual nonempty values must agree; raw receipts are never persisted.

## 示例

~~~sh
python -B tools/dispatch_usage/demo.py
python -B extras/offline_contract_test.py
python -B -m unittest discover -s tools/dispatch_usage -p test_usage.py -v
~~~

## 验收

Usage prints `summary=PASS`, `external_calls=0`, two dispatches and one follow-up.
Contract ends with `summary=PASS`, `scenarios=91` and a pure memory scope statement.
Manual entries merge idempotently by dispatch ID; conflicting task/metadata is rejected.
Only allowlisted metadata is stored. Locks are exclusive; fsync plus atomic replacement
preserves the previous ledger on failed writes. Missing Token/Tonken counts remain unknown
(`null`); known sums include coverage, and follow-ups are not inferred retries.

## 排错

A rejection is deliberately generic: inspect inputs and lock ownership locally without
sharing raw receipts. The 91 scenarios exercise an in-memory business state machine,
not real Orca entrypoints, gateways, model understanding or production persistence.
Its object capability references are process-local simulation objects.
`array.array` is opaque to the diagnostic snapshot: append, element assignment or deletion
can leave that snapshot unchanged. Other native buffers may have the same limitation.
The snapshot is not a sandbox or a production authorization guarantee.

## 恢复

Do not forcibly remove a lock while another process could own it. Inspect and preserve
the previous ledger before manual recovery. Demos clean their temporary directories;
repository code rollback uses a separate approved revert, never production enablement.
