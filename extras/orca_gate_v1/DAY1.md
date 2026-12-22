# orca_gate_v1 Day-1 bypass manual (v2.0.0-rc.1)

Scope: a manually run, **shadow-only** local bypass. It is disabled by default,
never joins a scheduler and authorizes no action. This public release ships the
complete sanitized gate package (`gate/`, `contracts/`, `day1.py`, `DAY1.md`)
plus the offline unit tests and the install/rollback drill under `control/`.
The `sim/` simulation family stays in the local full package: it needs
`numpy`/`scipy`/`networkx`, while this release is 100% Python standard library.

## Boundaries (never crossed)

- `contracts/policy.json` must keep `guarantee="PATH_ONLY"` and `production_enabled=false`.
- The entry only performs read-only checks and shadow records: it **never** dispatches, **never** accepts a close, **never** pays, **never** opens the network and **never** calls a real gateway.
- Shadow advice grants nothing and changes no route, cost, role or threshold; human approval and the original acceptance stay unchanged, and a failed hard gate pauses.
- The ledger `<root>/state/orca_gate_v1/gate.sqlite3` is shared per machine with a fixed `db_id=orca-gate-v1-shared`; it allows only `DELETE` + `synchronous=EXTRA` + `foreign_keys=ON` + `busy_timeout=5000`. Any WAL/SHM/journal remnant is a HOLD: never convert, never delete the scene.
- #7 physical power loss / write reordering and #8 `PATH_ONLY` same-permission wrapping are permanent personal single-machine boundaries: no virtual machine, no Windows account/ACL change, no OS-level isolation.

## The six boundary-hardening modules (offline, disabled by default)

| Module | Purpose |
| --- | --- |
| `gate/launcher.py` | `-I -B -S` isolated launch and DLL trust-anchor verification (explicit runtime only) |
| `gate/http_target.py` | Loopback-only independent durable HTTP target (standard library, starts no service by default) |
| `gate/hwm.py` | Monotone recovery high water mark outside the business database |
| `gate/orca_probe.py` | Read-only Orca control-plane probe and tri-party receipt verification (read-only queries only) |
| `gate/git_collector.py` | Read-only Git cross-repo release-window collection |
| `gate/gateway_drill.py` | Pause-and-keep-connection drill on `127.0.0.1:0` only; refuses the example reserved ports `18080` / `19222` / `14040` |

These modules ship in the runtime bundle; `self-check` only proves they import
offline with zero filesystem side effects. It opens no external connection, no
real gateway and no production action.

## Layout

| Path (relative to the runtime root) | Meaning |
| --- | --- |
| `tools/orca_gate_v1/` | Runtime package (`gate/`, `contracts/`, `DAY1.md`, `day1.py`, `bundle.json`); read-only version directory. Rollback restores the pre-install state (a fresh install's rollback removes the new runtime) and keeps the ledger, shadow logs and rollback material |
| `state/orca_gate_v1/enabled.json` | Bypass switch; missing, `enabled=false`, version mismatch or maintenance all disable it |
| `state/orca_gate_v1/maintenance.lock` | Exclusive install/rollback lock; present means HOLD |
| `state/orca_gate_v1/gate.sqlite3` | The single trial ledger (sealed and kept; never deleted, never backfilled) |
| `state/orca_gate_v1/shadow/YYYY-MM-DD.jsonl` | Desensitized shadow advice log |
| `state/orca_gate_v1/rollback/v2.0.0-rc.1/` | Rollback material: `runtime.before/`, `runtime-before.json`, `previous-switch.json`, `manifest.json`, `steps.jsonl` |

## Manual use

```powershell
python -B extras/orca_gate_v1/day1.py --root <runtime-root> preflight
python -B extras/orca_gate_v1/day1.py --root <runtime-root> self-check
python -B extras/orca_gate_v1/day1.py --root <runtime-root> shadow
python -B extras/orca_gate_v1/day1.py --root <runtime-root> shadow --input <absolute-desensitized-sample.json>
```

- `preflight`: read-only check of the switch, version (`enabled.json` matches the `bundle.json` digest), maintenance state, policy, the per-file hashes of the runtime bundle and the ledger connection guards; it prints `status`, `code`, `production_enabled=false`, `external_effects=0`.
- `self-check`: adds offline functional probes on top of `preflight` (disabled adapter, CLI without `Runtime` returns HOLD, the six boundary modules import offline with zero file side effects) and confirms the ledger bytes are untouched with no WAL/SHM/journal remnant.
- `shadow`: uses the built-in read-only synthetic sample by default; `--input` accepts only a desensitized JSON with a strict field allowlist (<=65536 bytes, UTF-8 without BOM):

```json
{"schema":"orca-gate/day1-shadow-input/v1","project_id":"proj-demo","root_id":"root-001","task_id":"task-001","x":[0.72,0.18,-0.12,0.06]}
```

  `x` is 4 finite numbers with `||x||_2 <= 1.0`; `project_id`/`root_id`/`task_id` allow only `A-Za-z0-9._-`. Each call appends one desensitized line to `state/orca_gate_v1/shadow/YYYY-MM-DD.jsonl` containing only the allowlisted IDs, the vector, `advice` (`applied=false`, `advisory_only=true`) and version digests. It writes no business database and reads no business connection.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | OK (`preflight`/`self-check` pass, or `shadow` recorded) |
| 10 | INVALID_INPUT (shadow input invalid, nothing written) |
| 20 | ENV_MISMATCH (policy/version/ledger guard/bundle digest mismatch) |
| 21 | HOLD (no trusted configuration: switch missing or disabled, maintenance, ledger missing, and so on) |
| 26 | HOLD (shadow log write failed) |

Every failure returns non-zero with `status="HOLD"` (a shadow input error is
`REJECTED`); success is never hand-filled.

## Install and rollback

Install and rollback both require `--root` and `--source`. They never read or
write any private handbook, never touch the network and never call the real
gateway. They work on an independent temporary copy the same way as on a real
root; delete the temporary directory when the drill is done.

- Upgrade install (idempotent; verifies the source bundle digest, backs up the previous runtime and switch to `state/orca_gate_v1/rollback/v2.0.0-rc.1/` before the first upgrade, checks ledger occupancy before any write, and writes the switch last):

```powershell
python -B extras/orca_gate_v1/control/install.py --root <runtime-root> --source <source-bundle-dir>
```

- One-key rollback (restores the runtime and switch from the pre-upgrade backup; never touches the ledger, shadow logs or rollback material):

```powershell
python -B extras/orca_gate_v1/control/rollback.py --root <runtime-root> --source <source-bundle-dir>
```

Rollback semantics: take the exclusive maintenance lock -> verify the root,
manifest, old-runtime backup and switch backup -> if the ledger has any
non-terminal action (`PREPARED` / `IN_FLIGHT` / `UNKNOWN`), any open reservation
or any slot still held by a non-terminal action, keep the occupancy and
evidence, kill no process, clear nothing, release no quota and stop with exit 4
-> if the runtime has a third-party change that is neither old nor new, stay
disabled and report a conflict without overwriting (exit 3) -> immediately
disable the switch ->
atomically restore the old runtime file by file, delete files the new release
added, and restore the old switch bytes (or delete it if it did not exist) ->
keep `gate.sqlite3`, shadow logs and rollback material; do not delete logs or
backfill the old database. Running it again makes no change and exits 0. Exit
codes: 0 success/no change; 3 conflict; 4 unknown occupancy, stop; 5
verification/integrity failure; 6 maintenance lock held.

## Read-only ledger check (optional)

```powershell
python -B -c "import sqlite3;c=sqlite3.connect(r'<runtime-root>/state/orca_gate_v1/gate.sqlite3');print(c.execute('PRAGMA journal_mode').fetchone(),c.execute('PRAGMA integrity_check').fetchone(),c.execute('SELECT db_id FROM meta').fetchone())"
```

Never hand-write the ledger, convert it to WAL, or delete a
`-wal`/`-shm`/`-journal` remnant; on any anomaly keep the scene and stop.

## Eight untested production boundaries (all still disabled)

1. Independent `-I -B -S` launch and full-chain DLL trust anchor; 2. real Orca
dispatch without resume/fork and native blind-review receipts; 3. real target
conditional write / dedup / late rejection; 4. native Git cross-repo
release-window collection; 5. external high water mark for database recovery;
6. real gateway disconnect-retention measurement; 7. physical power loss and
disk write reordering; 8. `PATH_ONLY` same-permission wrapping.

#7 and #8 are settled as permanent personal single-machine boundaries (no
virtual machine, no Windows account/ACL change). Until any of these is
unlocked, `production_enabled` must stay `false`; this manual and any local
shadow result grant no enablement, publication or network permission.