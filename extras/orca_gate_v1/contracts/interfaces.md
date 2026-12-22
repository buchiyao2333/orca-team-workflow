# Frozen interfaces v1 (current implementation)

Source: the reference blueprint. This file describes frozen interfaces only and
grants no enablement, installation, publication or external-release permission.
Production boundaries stay `guarantee="PATH_ONLY"` and `production_enabled=false`
in `contracts/policy.json`.

## 14 core signatures

~~~python
open_checked(profile: ApprovedProfile, read_only: bool) -> Connection
transact(req: Request, step: LocalTransition) -> CommittedResult
prepare(req: DispatchRequest) -> ActionRecord
claim(req: DispatchRequest, expected_action_rev: int) -> SendGrant
apply_on_target(frozen: FrozenRequest, grant: SendGrant) -> TargetObservation
lookup(action_id: str, request_sha: str) -> TargetObservation
record(obs: TargetObservation, expected_action_rev: int) -> ActionRecord
settle(action_id: str, usage: tuple[AuthoritativeUsage, ...]) -> Settlement
snapshot(delivery_id: str, release_ids: tuple[str, ...], proposed_sha: str) -> ScopeSnapshot
freeze(manifest: Manifest, env_sha: str, scope_sha: str) -> Fingerprint
verify_receipt(run: EvidenceEnvelope, expected: FrozenAcceptance) -> VerifiedEvidence
check_close(expected: FrozenAcceptance, commit: bool) -> CloseDecision
build_report(snapshot: ReportSnapshot) -> bytes
build_handoff(snapshot: WorkSnapshot, target_role: str) -> bytes
~~~

## Implementation and frozen status

`gate/` implements all 14 core interfaces and the local fixture loop:

- `bootstrap.open_checked` and `store.Store.transact` / `store.transact`: connection readback guards, bounded `BEGIN IMMEDIATE` retries, rollback and quarantine.
- `transitions.Engine` (module-level `prepare` / `claim` / `record` / `settle`): T1 consumes the nonce and reserves every budget bucket and slot in one transaction; T2 re-checks and commits before creating a one-use in-memory `SendGrant`; T3 verifies the independent target journal outside the transaction, then CAS-terminates, keeping reservations when usage is unknown.
- `scope.Scope` / `scope.summarize` / `scope.snapshot`: cumulative event dedup, association closure, old-obligation union, rename three-party rule, revision vector and frozen-scope recheck.
- `sessions.Sessions.bind`: same-root defect quickfix quota shared across session identities.
- `evidence.Evidence` / `evidence.freeze` / `verify_runner` / `verify_behavior` / `verify_receipt` / `check_close`: version-bound evidence, executed-node and mutation-oracle checks, native receipt verification, blind review and close approval.
- `reporting.build_report` / `build_handoff`: desensitized report and handoff.
- `adapter.DisabledAdapter` and `orca_native.OrcaNative`: production adapters disabled by default; `OrcaNative` only verifies a receipt through an externally supplied lookup authority.
- `fixture_target.FixtureTarget`: local isolated substitute with an independent journal; it is not a native Orca receipt.

`Engine` and `Store` are connection-bound facades; after binding the `ContextVar`,
the module-level functions are callable.
`settle` must cover every reserved dimension; a replay never charges twice; an
over-cap usage writes `OVER_CAP_DEBT`, keeps reservations and pauses the work.

Production shared-budget propagation, trusted high water marks and full recovery
reconciliation remain future work; production stays disabled.

## Immutable models and serialization

All models are frozen dataclasses; nested collections are tuples. Canonical JSON
uses `sort_keys=True`, `ensure_ascii=False`, `allow_nan=False` and compact separators.

- `ApprovedProfile=(db_path, db_id, mode=local_fixture, initialize, interpreter)` comes from trusted configuration, never from business JSON.
- `Request=(request_id, request_sha)`; `DispatchRequest=(request_id, frozen, expected_work_rev)`.
- `FrozenRequest=(action_id, k, kind, logical_slot, claim_key, approval_id, expected_version, scope_sha, policy_sha, content_sha, nonce, issuer, principal, audience, payload, caps, resource_id, slot_no)`.
- `BudgetCap=(bucket, unit, period, ceiling)`. `request_sha` covers every canonical `FrozenRequest` field and excludes the transport request number.
- `ActionRecord=(action_id, request_sha, state, rev, terminal_ref)`.
- `SendGrant=(action_id, request_sha, claim_rev, token)`: the token is a process-local object registered once and consumed once; JSON cannot restore authority.
- `TargetObservation=(action_id, request_sha, finality, version_ref, evidence_ref, usage_refs)`, finality is `CONFIRMED` / `REJECTED_NO_EFFECT` / `UNKNOWN`.
- `AuthoritativeUsage=(bucket, unit, period, actual, source_ref)`; `Settlement=(action_id, settled, actual)`.
- `CommittedResult=(value, receipt_rev, as_of_seq, replayed)`; a receipt only locates an action, the engine re-reads current state.
- `ScopeSnapshot=(delivery_id, release_ids, proposed_sha, revision, scope_sha)`.
- `Manifest=(canonical_json)`; `Fingerprint=(sha, manifest_json)`.
- `FrozenAcceptance=(project, item, delivery, scope_sha, content_sha, policy_sha, env_sha, suite_sha, rev, required_roles)`.
- `EvidenceEnvelope=(canonical_json, raw_runner_ref, native_receipt_ref, blind_commitment)`.
- `VerifiedEvidence=(run_id, verdict, expected)`; `CloseDecision=(status, reasons)`, status is `BLOCK` / `HOLD` / `READY`.
- `ReportSnapshot=(canonical_json, as_of_seq)`; `WorkSnapshot=(canonical_json, revision)`.

`Manifest` and `EvidenceEnvelope` string payloads are checked by schema; a Python
class name is not proof of authority.

## Schema mapping

- `cli.schema.json` = command input and output.
- `manifest.schema.json` = `freeze` / `operation` / `suite` / `evidence` payloads.
- `evidence.schema.json` = `frontmatter` / `handoff` report snapshots.

Do not split or rewrite `$defs`. Evidence verification uses the matching
`manifest.schema.json` definition, never the report snapshot schema.
`env.lock.json` is a public reference baseline, not an owner-signed production
trust anchor.

## Out of scope for the public runtime

`sim/` (routing, risk, schedule, synthetic benchmark) depends on third-party
scientific packages; it stays in the local full package and is not shipped in
`v2.0.0-rc.1`. The public runtime is 100% Python standard library.

## Entry and storage boundaries

`gate/cli.py` is a strict JSON CLI (`init-env`, `dispatch`, `verify`,
`accept` / `close-check`, `reconcile`, `report`) whose configuration is injected
by a trusted launcher; without a trusted `Runtime` a valid command returns 21
HOLD. Copying files never enables production.
Only `local_fixture` mode runs, only `protected_write` with `audience=fixture`;
production launch/execute/compensate stay refused.
Every business connection reads back DELETE/EXTRA/5000/FK=ON; an existing WAL or
WAL/SHM remnant is refused and never converted or deleted.
The `BEGIN IMMEDIATE` retry region contains local SQL only; target I/O sits
outside the transaction.
Only an exact `SQLITE_BUSY` + `database is locked` with a confirmed rollback is
retried, at most 3 times with full jitter and a 16 s soft budget. An
unconfirmed rollback quarantines the connection.
The substitute journal proves local conditional write, key dedup, durable
effect and usage lookup; it cannot replace a native Orca receipt.
Unimplemented: production `-I -B -S` launcher, external trusted high water
mark, full dependency/DLL closure trust anchor, native Orca adapter and blind
receipts, physical power-loss or write-order tests.
`contracts/policy.json` stays `PATH_ONLY` with `production_enabled=false`.

## Stable exit codes

0 OK; 1-6 test-runner codes; 10 INVALID_INPUT; 20 ENV_MISMATCH; 21 HOLD;
22 UNKNOWN; 23 DB_BUSY_HOLD; 24 BLOCK; 25 EVIDENCE_INVALID; 26 STORE_QUARANTINED.
`gate/types.py::GateError.code/exit_code` is mapped by the CLI to those process
exit codes.
`contracts/` is single-writer frozen; any interface, DDL, environment or policy
change needs a new version and a fresh independent test and review.