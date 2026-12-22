# Original tutorial / 原版教程

[首页](../README.md) · [English](../README.en.md)

## 前提

Python 3.10+, standard library only.

## 步骤

# Orca Team Workflow

A beginner-friendly local workflow kit: requirement approval, five independent roles, free compute routing and a GitHub merge-and-revert flow, all using only the Python 3.10+ standard library. Acceptance uses PowerShell 7+ or Git Bash; Windows PowerShell 5.1 is not covered, and this repository never changes execution policy. Examples use synthetic data and local sandboxes only; no real GitHub, CI, release or compute service is called. [中文](../README.md) · [MIT](../LICENSE) · [Contributing](../CONTRIBUTING.md) · [Repository rules](../docs/rules.md)

## Quick start

Unzip the archive and enter the top-level `orca-team-workflow/` folder (PowerShell: `Expand-Archive ../orca-team-workflow-R1.zip -DestinationPath .`; Git Bash: `unzip ../orca-team-workflow-R1.zip`). This folder is your working directory and `../sandbox one` is a fresh target sandbox. Check that `python --version` is 3.10+.

~~~powershell
python --version
./init.ps1 --target '../sandbox one' --preview
./init.ps1 --target '../sandbox one' --apply --format json
python scripts/doctor.py --root '../sandbox one' --format json
./init.ps1 --target '../sandbox one' --apply --format json
~~~

~~~bash
python --version
bash ./init.sh --target '../sandbox one' --preview
bash ./init.sh --target '../sandbox one' --apply --format json
python scripts/doctor.py --root '../sandbox one' --format json
bash ./init.sh --target '../sandbox one' --apply --format json
~~~

What to check: preview exits 0 and leaves the target absent; first apply exits 0 with `result=ok` and a 32-hex `run_id` (keep it for restore), writes managed files into the target and stores transactions and backups in the target's `.orca-workflow/run-<run_id>.json`, adding no history when nothing changes. `doctor` is read-only, prints `{"findings":[],"summary":{"errors":0,"exit_code":0}}` and exits 0. The second apply exits 0 with every file `unchanged` and a null `run_id`.

## Contents
[Quick start](#quick-start) · [Roles and approvals](#roles-and-approvals) · [Offline GitHub demo](#offline-github-demo) · [Free compute routing](#free-compute-routing) · [Recovery and manuals](#recovery-and-manuals)

## Roles and approvals

Figure 1: approve the requirement before dispatching roles; after the developer freezes a version, separate sessions test and review that same version. Problems trigger rework and a new freeze; merge and release still need separate approvals.

~~~mermaid
flowchart TD
  A[Approve requirement] --> B[Dispatch roles] --> C[Develop and freeze] --> D[Independent test and review of same version]
  D -->|Issues found| E[Rework and refreeze] --> D
  D -->|Pass| F[Separate merge approval] --> G[Separate release approval]
~~~

A concrete prompt for the project manager: “For Issue 24, change the offline counter reset button label to Restart. Only edit `docs/counter.md`. Freeze your version after self-testing, then verify it in separate test and review sessions and report commands, exit codes, version and evidence.” States are `draft → awaiting_approval → approved → implementing → frozen → independently_verified → accepted`; rejection returns to `draft`, failed test or review enters `rework`, and blockers enter `paused`. The developer delivers changes, frozen digest and rollback steps; the architect delivers scope, dependencies and acceptance checks; the tester delivers commands, exit codes, platform and results; the reviewer delivers finding locations, impact and verdict. Test and review use different sessions and all three records must name the same frozen version (commit or manifest SHA-256), session ID, command, exit code, passed and failed items, and evidence path; missing evidence, version drift or reused sessions block approval. Lightweight parallel split: the project manager first splits the requirement into subtasks, each naming its input, deliverable, write scope and acceptance criteria. Independent subtasks with disjoint write scopes are dispatched concurrently, within the currently available quota, to several lightweight or free model sessions, each owning one part (never a fixed concurrency count, and no private configuration is written); dependencies, shared-file writes and merges stay serial. When all parts are done the manager aggregates and checks each one, then organizes independent test and review against the same frozen version. Example: split a requirement into A “change only the reset button label and explanation in `docs/counter.md`” and B “change only the matching note in `docs/quickstart.md`”. Their write scopes differ and neither depends on the other, so two lightweight free sessions may run at the same time, each self-testing and reporting its digest. If B must quote A’s new wording, or both need the same file, run A then B serially; if a same-file conflict remains, keep both edits and let the manager decide within the approved scope or return the part for rework, never silently overwriting. Different modules use different developer sessions, and test and review stay independent of every developer session. Prefer an approved lightweight free model and pick low, medium, high or xhigh effort as the task needs, never silently upgrading to a paid one. Session isolation: within one subtask, quick fixes may reuse a session at most twice; a new subtask, phase or role starts a clean session, and cross-task handoff uses only on-disk files and frozen versions; once every subtask is closed and nothing runs, start a new chat context. Prefer free or lightweight routes, staggering development, test and review across channels so they never pile onto one quota pool.

## Offline GitHub demo

One fictional case: Issue 24 “offline counter label” in `example-team/offline-counter-demo`, PR 24 and branch `issue-24`. Follow [the GitHub manual](../docs/github.md): read the Issue and scope → create an isolated branch/worktree → commit only approved files and freeze the SHA → push and open a PR → stop on the first CI failure → fix assertions and review findings in rework and re-verify the same version independently → separate merge and release approvals → `git revert` on a new PR with an approved corrective release. **The `gh`, `git`, CI and release commands in the manual are real-service examples for authorized operators with the required permissions and approvals; the commands below are offline simulations only and never call `gh`, GitHub or CI.** Real CI depends on repository branch protection and required-check settings; this delivery ships no `.github/workflows`, and the offline demo verifies gates only with local fixtures.

~~~text
python scripts/offline_demo.py github --scenario full-cycle
python scripts/offline_demo.py github --scenario no-release
python scripts/offline_demo.py approvals --scenario recycle-due-no-confirm
~~~

Verified results: `full-cycle` exits 0 with `decision=completed`; its eight steps cover the same case, including CI failure blocking merge, the assertion fix, review rework, same-version `same_version_verified`, merge commit, release `v0.1.1`, revert PR and corrective release `v0.1.2`. `no-release` exits 3 with `decision=blocked`, reason `release_approval_missing`, stopping after merge; `recycle-due-no-confirm` exits 3 with reason `confirmation_missing`, emitting `register` first, then `reminder_due` and `retain`, with zero recycle actions and no `simulated_recycle`. Rejections `no-merge`, `old-sha`, `open-review`, `shared-session` and `revert-conflict` also exit 3; unknown scenarios exit 2. A recycle candidate is simulated into the Windows Recycle Bin only after three days, explicit confirmation, and unchanged path, ownership and content; not-yet-due, protected artifacts and changed content retain and log the candidate; recycle failures are handled by real channels and are not simulated by the offline fixtures. See [approvals and recycling](../docs/approvals.md) for real Recycle Bin restore steps.

## Free compute routing

Figure 2: choose only an approved, explicitly free, capability-matching route. Switch to the next approved free route only when quota is exhausted and the receipt proves the request was not accepted, with one submission per route. Unknown state, permission denial or a failed switch pauses at once and retains the original connection.

~~~mermaid
flowchart TD
  A[Choose approved free route] --> B[Send same request once]
  B -->|Success| C[Check cleanup permission] --> D[Release only own authorized connection]
  B -->|Quota exhausted and not accepted| E[Mark exhausted and try next approved free route] --> B
  B -->|Unknown or denied or switch failed| F[Pause and retain connection]
~~~

The seven entries are generic integration styles, not seven vendor services: `local_bridge` local bridge, `local_cdp` browser automation, `web_direct` direct web page, `provider_cli` provider command line, `ide_adapter` IDE integration, `free_api` free API adapter, and `local_runtime` local model runtime. Choose by task type, approved scope and quota: use an approved browser entry for interactive pages and a ready local runtime for deterministic offline work. Real channel mappings, accounts and teardown need separate approval; this release ships only offline `fixture` adapters and binds no account, port or private tool. The seven IDs are a generic abstraction (bridge, browser, web, CLI, IDE, free API, local runtime) and bind no vendor; prefer free or lightweight routes and stagger channels so development, test and review never pile onto one quota pool.

~~~text
python scripts/offline_demo.py compute --first local_bridge --scenario success
python scripts/offline_demo.py compute --first local_bridge --scenario quota
python scripts/offline_demo.py compute --first local_bridge --scenario missing
~~~

Verified results (`--first` accepts any entry; other inputs `permission`, `stale`, `unknown`, `disconnected`, `exhausted`, `no-eligible`, `workspace-conflict`, `switch-failed`, `shared` and `cleanup-denied` are described in [the free compute manual](../docs/compute.md)): `success` exits 0 with `simulated_release`; `quota` exits 0, records `quota_exhausted` and `retained` on the first entry, then switches once to the next approved free entry and succeeds; `missing` exits 3 after a single submission with `paused_unknown` and `retained`, and no retry, switch, disconnect or cleanup. Timeouts, missing or stale receipts, permission denial, workspace conflicts, failed switches and an exhausted pool never fall back to a paid service.

## Recovery and manuals
Conflicts and recovery: when preview or apply exits 3, read `files[].action=conflict` in the JSON to locate conflicting files; restore conflict paths are listed in `issues`, and a pending transaction is also reported there; never overwrite different content. A pre-existing differing file blocks the first apply; merge by hand or choose a new target, and restore a modified managed file to its recorded digest before retrying. To undo, use the **same entry and target** with `--apply` replaced by `--restore <run_id>`; a restore conflict keeps the whole batch and lists relative paths, so fix the files and retry, while repeating a completed restore exits 0 with no changes. For a leftover lock, first confirm the original process has exited and let the operator handle it; never break a lock by guessing a timeout. Exit codes are per tool: `doctor` returns 1 for a bad model override and 2 for I/O failure; `scripts/init_workspace.py` returns 2 for argument or path errors and 4 for I/O failure. Public model overrides are read only from an explicit `--models` file inside the workspace and the merged roles are validated, e.g. `python scripts/doctor.py --root . --models models.local.json --format json`; see [the doctor manual](../docs/doctor.md) for format and troubleshooting.

Full manuals: [Quick start](../docs/quickstart.md) · [Repository rules](../docs/rules.md) · [Orca roles](../docs/orca.md) · [Approvals and recycling](../docs/approvals.md) · [Free compute](../docs/compute.md) · [GitHub workflow](../docs/github.md) · [Doctor](../docs/doctor.md) · [Offline gate](../docs/orca-gate.md) ([demo](../extras/orca_gate_v1/demo.py)). The three client entries `AGENTS.md`, `CLAUDE.md` and `.agent/rules/orca-team-workflow.md` were checked statically only; no client auto-loading is claimed. Return to the original workspace and verify the entry when recovering. MIT © 2026 Orca Team Workflow contributors. Release notes: [v1.0.0](../docs/releases/v1.0.0.md) · [v2.0.0-rc.1](../docs/releases/v2.0.0-rc.1.md); the v2.0.0-rc.1 offline gate hardening (#1–#6) is opt-in and disabled by default.

## 示例

See the commands above.

## 验收

Run doctor and the offline tests.

## 排错

Follow the troubleshooting links above.

## 恢复

Use the documented restore transaction; retain conflicts.
