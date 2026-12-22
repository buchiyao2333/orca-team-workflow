"""Frozen v1 interfaces; authority comes from adapters, never serialized grants."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Any
import hashlib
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
class Request:
    request_id: str
    request_sha: str


@dataclass(frozen=True)
class ScopeSnapshot:
    delivery_id: str
    release_ids: tuple[str, ...]
    proposed_sha: str
    revision: int
    scope_sha: str


@dataclass(frozen=True)
class CommittedResult:
    value: Any
    receipt_rev: int
    as_of_seq: int
    replayed: bool = False


LocalTransition = Callable[[Any], dict]
