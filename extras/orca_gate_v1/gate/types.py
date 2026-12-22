"""Frozen v1 interfaces; authority comes from adapters, never serialized grants."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Any, Literal
from pathlib import Path
import hashlib
import sys
import json


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


class GateError(RuntimeError):
    def __init__(self, code: int, message: str):
        self.code = self.exit_code = code
        super().__init__(message)


@dataclass(frozen=True)
class ApprovedProfile:
    db_path: Path
    db_id: str
    # This increment proves only the approved local substitute, never production.
    mode: Literal['local_fixture'] = 'local_fixture'
    initialize: bool = False
    interpreter: str = sys.executable


@dataclass(frozen=True)
class Request:
    request_id: str
    request_sha: str


@dataclass(frozen=True)
class BudgetCap:
    bucket: str
    unit: str
    period: str
    ceiling: int


@dataclass(frozen=True)
class FrozenRequest:
    action_id: str
    k: str
    kind: str
    logical_slot: str
    claim_key: str
    approval_id: str
    expected_version: str
    scope_sha: str
    policy_sha: str
    content_sha: str
    nonce: str
    issuer: str
    principal: str
    audience: str
    payload: str
    caps: tuple[BudgetCap, ...]
    resource_id: str
    slot_no: int = 0

    @property
    def request_sha(self) -> str:
        from dataclasses import asdict
        return digest(asdict(self))


@dataclass(frozen=True)
class DispatchRequest:
    request_id: str
    frozen: FrozenRequest
    expected_work_rev: int


@dataclass(frozen=True)
class ActionRecord:
    action_id: str
    request_sha: str
    state: str
    rev: int
    terminal_ref: str | None


@dataclass(frozen=True)
class SendGrant:
    action_id: str
    request_sha: str
    claim_rev: int
    # Opaque, process-local send right; never derivable from JSON.
    grant_token: object


@dataclass(frozen=True)
class AuthoritativeUsage:
    bucket: str
    unit: str
    period: str
    actual: int
    source_ref: str


@dataclass(frozen=True)
class TargetObservation:
    action_id: str
    request_sha: str
    finality: Literal['CONFIRMED', 'REJECTED_NO_EFFECT', 'UNKNOWN']
    version_ref: str | None
    evidence_ref: str | None
    usage_refs: tuple[AuthoritativeUsage, ...] = ()


@dataclass(frozen=True)
class Settlement:
    action_id: str
    settled: bool
    actual: tuple[AuthoritativeUsage, ...]


@dataclass(frozen=True)
class CommittedResult:
    value: Any
    receipt_rev: int
    as_of_seq: int
    replayed: bool = False


LocalTransition = Callable[[Any], dict]


@dataclass(frozen=True)
class ScopeSnapshot:
    delivery_id: str
    release_ids: tuple[str, ...]
    proposed_sha: str
    revision: int
    scope_sha: str


@dataclass(frozen=True)
class Manifest:
    canonical_json: str


@dataclass(frozen=True)
class Fingerprint:
    sha: str
    manifest_json: str


@dataclass(frozen=True)
class FrozenAcceptance:
    project: str
    item: str
    delivery: str
    scope_sha: str
    content_sha: str
    policy_sha: str
    env_sha: str
    suite_sha: str
    rev: int
    required_roles: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceEnvelope:
    canonical_json: str
    raw_runner_ref: str
    native_receipt_ref: str
    blind_commitment: str


@dataclass(frozen=True)
class VerifiedEvidence:
    run_id: str
    verdict: str
    expected: FrozenAcceptance


@dataclass(frozen=True)
class CloseDecision:
    status: Literal['BLOCK', 'HOLD', 'READY']
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class ReportSnapshot:
    canonical_json: str
    as_of_seq: int


@dataclass(frozen=True)
class WorkSnapshot:
    canonical_json: str
    revision: int
