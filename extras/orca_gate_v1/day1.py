#!/usr/bin/env python3
"""orca_gate_v1 v2.0.0-rc.1 Day-1 bypass entry (preflight / self-check / shadow).

Read-only checks and desensitized shadow advice only. The entry never
dispatches, never accepts a close, never pays, never opens the network and
never calls a real gateway. Shadow advice grants nothing and changes no route,
cost, role or threshold.

The runtime root is always supplied with ``--root``; this file no longer
derives it from its own location under a private local tree. ``sim/`` is not
part of the public runtime, so every simulation probe is gone.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import datetime as _dt
import hashlib
import json
import math
import os
import re
import stat
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve()
RUNTIME_DIR = SCRIPT_PATH.parent
BUNDLE_PATH = RUNTIME_DIR / "bundle.json"
POLICY_PATH = RUNTIME_DIR / "contracts" / "policy.json"
ENV_LOCK_PATH = RUNTIME_DIR / "contracts" / "env.lock.json"

DAY1_DB_ID = "orca-gate-v1-shared"
SUPPORTED_BATCH = "v2.0.0-rc.1"
SOURCE_BUNDLE_SHA256 = (
    "a577fae1852220a5335d2a9322813588192ef75026613e403c519be75e5a0480"
)
MAX_INPUT_BYTES = 65536

GATE_FILES = (
    "__init__.py",
    "adapter.py",
    "authorization.py",
    "bootstrap.py",
    "cli.py",
    "evidence.py",
    "fixture_target.py",
    "orca_native.py",
    "reporting.py",
    "scope.py",
    "sessions.py",
    "store.py",
    "transitions.py",
    "types.py",
    "validation.py",
    "schema.sql",
    "launcher.py",
    "http_target.py",
    "hwm.py",
    "orca_probe.py",
    "git_collector.py",
    "gateway_drill.py",
)
CONTRACTS_FILES = (
    "cli.schema.json",
    "evidence.schema.json",
    "manifest.schema.json",
    "policy.json",
    "env.lock.json",
    "interfaces.md",
)
EXPECTED_RUNTIME_FILES = frozenset(
    [f"gate/{name}" for name in GATE_FILES]
    + [f"contracts/{name}" for name in CONTRACTS_FILES]
    + ["DAY1.md", "day1.py"]
)

# Retained compatibility files: kept in the repository for demo and docs but
# never copied into the runtime bundle and never part of the file-set check.
NON_BUNDLE_FILES = frozenset({"bundle.json", "demo.py", "test_demo.py",
                              "contracts/policy.example.json"})
# Developer-only trees that sit beside the runtime files in the repository.
SKIPPED_DIRS = frozenset({"control", "tests", "__pycache__"})

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

BUILTIN_SAMPLE = {
    "schema": "orca-gate/day1-shadow-input/v1",
    "project_id": "sample-project",
    "root_id": "sample-root-001",
    "task_id": "sample-task-001",
    "x": [0.72, 0.18, -0.12, 0.06],
}

SHADOW_ARMS = (
    ("arm_light", "local", "flash", "low", True, True, 1.0, 0.2, 1.0, (0.25,)),
    ("arm_mid", "local", "hydrogen", "medium", True, True, 2.0, 0.5, 2.0, (0.50,)),
    ("arm_heavy", "local", "pro", "high", True, True, 5.0, 1.0, 4.0, (1.00,)),
)


class CheckFailure(Exception):
    def __init__(self, code: int, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.code = int(code)
        self.reason = reason
        self.detail = detail


class Layout:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.state_dir = self.root / "state" / "orca_gate_v1"
        self.switch_path = self.state_dir / "enabled.json"
        self.lock_path = self.state_dir / "maintenance.lock"
        self.db_path = self.state_dir / "gate.sqlite3"
        self.shadow_dir = self.state_dir / "shadow"


def _is_link(path: Path) -> bool:
    """True for any path that can redirect a write: symlink, junction or any
    other Windows reparse point. A missing path is not a link; any other
    inspection error fails closed.
    """
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if is_junction is not None and is_junction():
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))


def _check_chain(root: Path, target: Path, label: str) -> None:
    """Reject any symlink/junction between ``root`` and ``target``.

    Shared by preflight and shadow: every component is inspected (never only
    the leaf) and the resolved target must stay strictly inside the resolved
    root, so <root>/state cannot redirect a write outside the root.
    """
    root_resolved = Path(root).resolve()
    if _is_link(Path(root)) or _is_link(root_resolved):
        raise CheckFailure(21, f"{label}_root_is_link", str(root))
    try:
        rel_parts = Path(target).relative_to(root_resolved).parts
    except ValueError:
        raise CheckFailure(21, f"{label}_path_escape", str(target))
    current = root_resolved
    for part in rel_parts:
        current = current / part
        if _is_link(current):
            raise CheckFailure(21, f"{label}_path_component_is_link", str(current))
    try:
        resolved = Path(target).resolve()
        inside = resolved == root_resolved or resolved.is_relative_to(root_resolved)
    except (OSError, ValueError) as exc:
        raise CheckFailure(21, f"{label}_path_unresolvable", f"{type(exc).__name__}: {exc}") from exc
    if not inside:
        raise CheckFailure(21, f"{label}_path_escape", str(target))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_state(path: Path) -> str:
    """Return a stable digest of a file or its absence (no writes)."""
    try:
        if _is_link(path):
            return "link"
        if not path.is_file():
            return "missing"
        return _sha256_file(path)
    except OSError:
        return "unreadable"


def _load_json(path: Path) -> object:
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("bom_not_allowed")
    return json.loads(raw.decode("utf-8"))


def _strict_utf8_lf(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise CheckFailure(20, "runtime_file_bom", str(path.relative_to(RUNTIME_DIR)))
    if b"\r" in raw:
        raise CheckFailure(20, "runtime_file_cr", str(path.relative_to(RUNTIME_DIR)))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CheckFailure(20, "runtime_file_encoding", f"{path}: {exc}") from exc


def _check_paths(layout: Layout) -> dict:
    if _is_link(Path(__file__)) or _is_link(RUNTIME_DIR) or _is_link(layout.root):
        raise CheckFailure(20, "entry_or_root_is_link", str(layout.root))
    if not layout.root.is_dir():
        raise CheckFailure(20, "root_missing", str(layout.root))
    if not RUNTIME_DIR.is_dir():
        raise CheckFailure(20, "runtime_missing", str(RUNTIME_DIR))
    _check_chain(layout.root, layout.state_dir, "state_dir")
    if _is_link(layout.state_dir):
        raise CheckFailure(21, "state_dir_is_link", str(layout.state_dir))
    if not layout.state_dir.is_dir():
        raise CheckFailure(21, "state_dir_missing_hold", str(layout.state_dir))
    for parent in (RUNTIME_DIR, layout.state_dir):
        for p in parent.parents:
            if _is_link(p):
                raise CheckFailure(20, "path_component_is_link", str(p))
    return {
        "root": str(layout.root),
        "runtime_dir": str(RUNTIME_DIR),
        "state_dir": str(layout.state_dir),
    }


def _check_policy() -> dict:
    if _is_link(POLICY_PATH) or not POLICY_PATH.is_file():
        raise CheckFailure(20, "policy_missing", str(POLICY_PATH))
    try:
        policy = _load_json(POLICY_PATH)
    except Exception as exc:  # noqa: BLE001
        raise CheckFailure(20, "policy_invalid_json", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(policy, dict):
        raise CheckFailure(20, "policy_invalid_shape", "")
    if policy.get("schema") != "orca-gate/policy/v1":
        raise CheckFailure(20, "policy_schema_mismatch", str(policy.get("schema")))
    if policy.get("guarantee") != "PATH_ONLY":
        raise CheckFailure(20, "policy_guarantee_not_path_only", str(policy.get("guarantee")))
    if policy.get("production_enabled") is not False:
        raise CheckFailure(20, "policy_production_enabled_must_be_false", "")
    if policy.get("journal_mode") != "DELETE":
        raise CheckFailure(20, "policy_journal_mode_not_delete", str(policy.get("journal_mode")))
    if policy.get("synchronous") != "EXTRA":
        raise CheckFailure(20, "policy_synchronous_not_extra", str(policy.get("synchronous")))
    if policy.get("busy_timeout_ms") != 5000:
        raise CheckFailure(20, "policy_busy_timeout_not_5000", str(policy.get("busy_timeout_ms")))
    if _is_link(ENV_LOCK_PATH) or not ENV_LOCK_PATH.is_file():
        raise CheckFailure(20, "env_lock_missing", str(ENV_LOCK_PATH))
    try:
        env_lock = _load_json(ENV_LOCK_PATH)
    except Exception as exc:  # noqa: BLE001
        raise CheckFailure(20, "env_lock_invalid_json", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(env_lock, dict) or env_lock.get("production_enabled") is not False:
        raise CheckFailure(20, "env_lock_production_enabled_must_be_false", "")
    return {
        "guarantee": policy["guarantee"],
        "production_enabled": policy["production_enabled"],
        "journal_mode": policy["journal_mode"],
        "synchronous": policy["synchronous"],
        "busy_timeout_ms": policy["busy_timeout_ms"],
    }


def _check_bundle() -> dict:
    if _is_link(BUNDLE_PATH) or not BUNDLE_PATH.is_file():
        raise CheckFailure(20, "bundle_missing", str(BUNDLE_PATH))
    bundle_sha = _sha256_file(BUNDLE_PATH)
    try:
        bundle = _load_json(BUNDLE_PATH)
    except Exception as exc:  # noqa: BLE001
        raise CheckFailure(20, "bundle_invalid_json", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(bundle, dict):
        raise CheckFailure(20, "bundle_invalid_shape", "")
    if bundle.get("schema") != "orca-gate/bundle/v1":
        raise CheckFailure(20, "bundle_schema_mismatch", str(bundle.get("schema")))
    if bundle.get("batch") != SUPPORTED_BATCH:
        raise CheckFailure(20, "bundle_batch_mismatch", str(bundle.get("batch")))
    if bundle.get("source_bundle_sha256") != SOURCE_BUNDLE_SHA256:
        raise CheckFailure(20, "bundle_source_fingerprint_mismatch", str(bundle.get("source_bundle_sha256")))
    files = bundle.get("files")
    if not isinstance(files, list) or not files:
        raise CheckFailure(20, "bundle_files_missing", "")
    if bundle.get("file_count") != len(files):
        raise CheckFailure(20, "bundle_file_count_mismatch", str(bundle.get("file_count")))
    seen: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "bytes", "sha256"}:
            raise CheckFailure(20, "bundle_entry_invalid", repr(entry)[:120])
        rel = entry["path"]
        if not isinstance(rel, str) or "\\" in rel or rel.startswith("/") or ".." in rel.split("/"):
            raise CheckFailure(20, "bundle_entry_path_invalid", str(rel))
        if rel in seen:
            raise CheckFailure(20, "bundle_entry_duplicate", rel)
        seen.add(rel)
        target = RUNTIME_DIR / rel
        if _is_link(target) or not target.is_file():
            raise CheckFailure(20, "runtime_file_missing", rel)
        raw = target.read_bytes()
        if len(raw) != entry["bytes"] or _sha256_bytes(raw) != entry["sha256"]:
            raise CheckFailure(20, "runtime_file_digest_mismatch", rel)
    if seen != set(EXPECTED_RUNTIME_FILES):
        missing = sorted(set(EXPECTED_RUNTIME_FILES) - seen)
        extra = sorted(seen - set(EXPECTED_RUNTIME_FILES))
        raise CheckFailure(20, "bundle_file_set_mismatch", f"missing={missing} extra={extra}")
    # Reject unexpected runtime files (ignoring developer-only trees and the
    # retained compatibility files) and any symlink in the tree.
    actual: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(RUNTIME_DIR, followlinks=False):
        cur = Path(dirpath)
        for dname in list(dirnames):
            child = cur / dname
            if dname in SKIPPED_DIRS:
                dirnames.remove(dname)
                continue
            if _is_link(child):
                raise CheckFailure(20, "runtime_dir_link", str(child.relative_to(RUNTIME_DIR)))
        for fname in filenames:
            child = cur / fname
            rel = child.relative_to(RUNTIME_DIR).as_posix()
            if rel in NON_BUNDLE_FILES:
                continue
            if _is_link(child):
                raise CheckFailure(20, "runtime_file_link", rel)
            actual.add(rel)
    unexpected = sorted(actual - set(EXPECTED_RUNTIME_FILES))
    if unexpected:
        raise CheckFailure(20, "unexpected_runtime_files", ",".join(unexpected[:10]))
    for rel in sorted(seen):
        _strict_utf8_lf(RUNTIME_DIR / rel)
    return {
        "bundle_sha256": bundle_sha,
        "source_bundle_sha256": SOURCE_BUNDLE_SHA256,
        "batch": SUPPORTED_BATCH,
        "file_count": len(files),
    }


def _check_maintenance(layout: Layout, activation_nonce: str | None) -> dict:
    lock_present = layout.lock_path.exists() or _is_link(layout.lock_path)
    if lock_present:
        if _is_link(layout.lock_path) or not layout.lock_path.is_file():
            raise CheckFailure(21, "maintenance_lock_invalid_hold", str(layout.lock_path))
        try:
            lock = _load_json(layout.lock_path)
        except Exception as exc:  # noqa: BLE001
            raise CheckFailure(21, "maintenance_lock_unreadable_hold", f"{type(exc).__name__}") from exc
        if not isinstance(lock, dict):
            raise CheckFailure(21, "maintenance_lock_invalid_hold", "")
        if activation_nonce is None:
            raise CheckFailure(
                21,
                "maintenance_in_progress_hold",
                f"action={lock.get('action')} batch={lock.get('batch')}",
            )
        expected_nonce = lock.get("nonce")
        if (
            lock.get("action") != "install"
            or lock.get("batch") != SUPPORTED_BATCH
            or not isinstance(expected_nonce, str)
            or expected_nonce != activation_nonce
        ):
            raise CheckFailure(21, "activation_check_rejected_hold", "lock/nonce mismatch")
        return {"maintenance": False, "phase": "activation-check", "lock_action": "install"}
    if activation_nonce is not None:
        raise CheckFailure(21, "activation_check_without_lock_hold", "no maintenance lock held by install")
    return {"maintenance": False, "phase": "normal"}


def _check_switch(layout: Layout, bundle_sha: str, phase: str) -> dict:
    exists = layout.switch_path.exists() or _is_link(layout.switch_path)
    if not exists:
        if phase == "activation-check":
            return {"switch_present": False, "switch_state": "pending", "enabled": False}
        raise CheckFailure(21, "switch_missing_hold", str(layout.switch_path))
    if _is_link(layout.switch_path) or not layout.switch_path.is_file():
        raise CheckFailure(20, "switch_not_regular_file", str(layout.switch_path))
    try:
        switch = _load_json(layout.switch_path)
    except Exception as exc:  # noqa: BLE001
        raise CheckFailure(20, "switch_invalid_json", f"{type(exc).__name__}") from exc
    if not isinstance(switch, dict):
        raise CheckFailure(20, "switch_invalid_shape", "")
    if switch.get("schema") != "orca-gate/day1-switch/v1":
        raise CheckFailure(20, "switch_schema_mismatch", str(switch.get("schema")))
    if switch.get("production_enabled") is not False:
        raise CheckFailure(20, "switch_production_flag_invalid", "")
    if switch.get("batch") != SUPPORTED_BATCH:
        raise CheckFailure(20, "switch_batch_mismatch", str(switch.get("batch")))
    if switch.get("bundle_sha256") != bundle_sha:
        raise CheckFailure(20, "switch_version_mismatch_bundle", "enabled.json bundle_sha256 != bundle.json digest")
    enabled = switch.get("enabled")
    if enabled is not True:
        if phase == "activation-check" and enabled is False:
            return {"switch_present": True, "switch_state": "disabled", "enabled": False}
        raise CheckFailure(21, "switch_disabled_hold", "")
    if switch.get("mode") != "shadow":
        raise CheckFailure(20, "switch_mode_mismatch", str(switch.get("mode")))
    return {"switch_present": True, "switch_state": "enabled", "enabled": True}


def _check_ledger(layout: Layout) -> dict:
    db_path = layout.db_path
    if _is_link(db_path) or not db_path.is_file():
        raise CheckFailure(21, "ledger_missing_hold", str(db_path))
    for suffix, reason in (("-wal", "wal_remnant_hold"), ("-shm", "shm_remnant_hold"), ("-journal", "journal_remnant_hold")):
        side = Path(str(db_path) + suffix)
        if side.exists() or _is_link(side):
            raise CheckFailure(20, reason, str(side))
    from gate.bootstrap import open_checked  # local import: gate package lives next to day1.py
    from gate.types import ApprovedProfile, GateError

    profile = ApprovedProfile(db_path=db_path, db_id=DAY1_DB_ID, initialize=False,
                              interpreter=sys.executable)
    conn = None
    try:
        conn = open_checked(profile, True)
        journal = conn.execute("PRAGMA main.journal_mode").fetchone()[0]
        sync = conn.execute("PRAGMA main.synchronous").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        integrity = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        db_id = conn.execute("SELECT db_id FROM meta WHERE singleton=1").fetchone()[0]
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        action_total = conn.execute("SELECT COUNT(*) FROM action").fetchone()[0]
        if str(journal).lower() != "delete" or sync != 3 or foreign_keys != 1 or busy_timeout != 5000:
            raise CheckFailure(
                20,
                "ledger_pragma_guard_failed",
                f"journal={journal} synchronous={sync} foreign_keys={foreign_keys} busy_timeout={busy_timeout}",
            )
        if integrity != ["ok"]:
            raise CheckFailure(20, "ledger_integrity_failed", ",".join(str(v) for v in integrity[:3]))
        if str(db_id) != DAY1_DB_ID or app_id != 1330791233 or user_version != 1:
            raise CheckFailure(20, "ledger_identity_mismatch", f"db_id={db_id} app_id={app_id} user_version={user_version}")
    except CheckFailure:
        raise
    except GateError as exc:
        raise CheckFailure(21 if exc.code == 21 else 20, f"ledger_hold:{exc}", f"gate_code={exc.code}") from exc
    except Exception as exc:  # noqa: BLE001
        raise CheckFailure(20, "ledger_open_failed", f"{type(exc).__name__}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(db_path) + suffix)
        if side.exists():
            raise CheckFailure(20, "ledger_sidecar_after_check_hold", str(side))
    return {
        "journal_mode": str(journal).lower(),
        "synchronous": sync,
        "foreign_keys": foreign_keys,
        "busy_timeout": busy_timeout,
        "integrity": "ok",
        "db_id": str(db_id),
        "action_total": int(action_total),
    }


def _check_shadow_dir(layout: Layout) -> dict:
    if layout.shadow_dir.exists() or _is_link(layout.shadow_dir):
        if _is_link(layout.shadow_dir) or not layout.shadow_dir.is_dir():
            raise CheckFailure(21, "shadow_dir_not_directory_hold", str(layout.shadow_dir))
        return {"shadow_dir": "present"}
    return {"shadow_dir": "absent"}


def _base_result(command: str, layout: Layout) -> dict:
    return {
        "schema": "orca-gate/day1-result/v1",
        "command": command,
        "batch": SUPPORTED_BATCH,
        "status": "HOLD",
        "code": 0,
        "reason": "OK",
        "production_enabled": False,
        "guarantee": "PATH_ONLY",
        "mode": "shadow",
        "shadow_only": True,
        "authority": "none",
        "external_effects": 0,
        "root": str(layout.root),
        "bundle_sha256": None,
        "source_bundle_sha256": SOURCE_BUNDLE_SHA256,
        "phase": None,
        "checks": [],
    }


def run_preflight(root, activation_nonce: str | None = None) -> tuple[dict, int]:
    layout = Layout(Path(root))
    result = _base_result("preflight", layout)
    checks: list[dict] = result["checks"]

    def ok(name: str, detail: dict) -> None:
        checks.append({"name": name, "ok": True, "detail": detail})

    try:
        ok("paths", _check_paths(layout))
        ok("policy", _check_policy())
        bundle = _check_bundle()
        ok("bundle", bundle)
        result["bundle_sha256"] = bundle["bundle_sha256"]
        maint = _check_maintenance(layout, activation_nonce)
        ok("maintenance", {"phase": maint["phase"]})
        switch = _check_switch(layout, bundle["bundle_sha256"], maint["phase"])
        ok("switch", switch)
        result["phase"] = maint["phase"]
        ok("ledger", _check_ledger(layout))
        ok("shadow_dir", _check_shadow_dir(layout))
    except CheckFailure as exc:
        checks.append({"name": "failed", "ok": False, "reason": exc.reason, "detail": exc.detail})
        result.update(status="HOLD", code=exc.code, reason=exc.reason)
        return result, exc.code
    except Exception as exc:  # noqa: BLE001
        checks.append({"name": "failed", "ok": False, "reason": "unexpected_error", "detail": f"{type(exc).__name__}: {exc}"})
        result.update(status="HOLD", code=20, reason="unexpected_error")
        return result, 20
    result.update(status="OK", code=0, reason="OK")
    return result, 0


def _tree_state(root: Path) -> dict[str, str]:
    """Digest every regular file under ``root`` (read-only; links are flagged)."""
    state: dict[str, str] = {}
    if not root.is_dir():
        return state
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for fname in sorted(filenames):
            path = Path(dirpath) / fname
            state[path.relative_to(root).as_posix()] = _file_state(path)
    return state


BOUNDARY_MODULES = {
    # module -> public attribute that must exist after an offline import
    "gate.launcher": "TrustViolation",
    "gate.http_target": "HttpTargetClient",
    "gate.hwm": "ExternalHighWaterMark",
    "gate.orca_probe": "verify_triparty_receipts",
    "gate.git_collector": "collect_repositories",
    "gate.gateway_drill": "GatewayGuardClient",
}


def _functional_probes(layout: Layout) -> tuple[list[dict], list[tuple[int, str, str]]]:
    """Offline functional probes: prove the entry stays HOLD/disabled."""
    checks: list[dict] = []
    failures: list[tuple[int, str, str]] = []

    # 1) gate adapter is disabled by default (no production effect possible).
    try:
        from gate.adapter import DisabledAdapter
        from gate.orca_native import OrcaNative, gateway_guard
        from gate.types import GateError

        probe = DisabledAdapter()
        try:
            probe.apply_on_target(None, None)
            raise AssertionError("DisabledAdapter.apply_on_target did not raise")
        except GateError as exc:
            if exc.code != 21 or str(exc) != "PRODUCTION_DISABLED":
                raise AssertionError(f"unexpected adapter error {exc.code}:{exc}") from exc
        checks.append({"name": "gate_disabled_adapter", "ok": True, "detail": "code=21 PRODUCTION_DISABLED"})

        native = OrcaNative()
        shaped = {"dispatch_id": "d", "task_id": "t", "sid": "s", "role": "developer", "k": "k", "rev": 0, "input_v": "v"}
        try:
            native.verify(json.dumps(shaped), {})
            raise AssertionError("OrcaNative.verify did not raise")
        except GateError as exc:
            if exc.code != 21:
                raise AssertionError(f"unexpected native error {exc.code}:{exc}") from exc
        checks.append({"name": "gate_native_authority_absent", "ok": True, "detail": "code=21"})

        try:
            gateway_guard("unknown")
            raise AssertionError("gateway_guard did not raise")
        except GateError as exc:
            if exc.code != 22:
                raise AssertionError(f"unexpected gateway_guard error {exc.code}:{exc}") from exc
        checks.append({"name": "gate_gateway_guard_retains", "ok": True, "detail": "code=22 pause_keep_connection"})
    except Exception as exc:  # noqa: BLE001
        failures.append((20, "gate_probe_failed", f"{type(exc).__name__}: {exc}"))

    # 2) gate.cli without trusted Runtime must answer 21 HOLD.
    try:
        from gate.cli import handle

        raw = json.dumps(
            {
                "schema": "orca-gate/v1",
                "command": "report",
                "request_id": "day1-selfcheck-1",
                "project_id": "day1-selfcheck",
                "kind": "audit",
                "subject_id": "day1-selfcheck",
                "after_seq": 0,
                "limit": 1,
            }
        )
        out = handle("report", raw, None)
        if out.get("code") != 21 or out.get("status") != "HOLD" or out.get("guarantee") != "PATH_ONLY":
            raise AssertionError(f"unexpected cli hold output: {out}")
        checks.append({"name": "gate_cli_no_runtime_hold", "ok": True, "detail": "code=21 status=HOLD"})
    except Exception as exc:  # noqa: BLE001
        failures.append((20, "gate_cli_probe_failed", f"{type(exc).__name__}: {exc}"))

    # 3) the six boundary-hardening modules import offline with zero external
    #    side effects: no file created/changed/removed in the runtime package or
    #    the state directory (byte-level tree digests).
    try:
        import importlib

        before = {"runtime": _tree_state(RUNTIME_DIR), "state": _tree_state(layout.state_dir)}
        loaded: list[str] = []
        for name, attr in BOUNDARY_MODULES.items():
            module = importlib.import_module(name)
            if not hasattr(module, attr):
                raise AssertionError(f"{name} is missing {attr}")
            loaded.append(name)
        after = {"runtime": _tree_state(RUNTIME_DIR), "state": _tree_state(layout.state_dir)}
        if before != after:
            raise AssertionError("boundary module import changed files on disk")
        checks.append(
            {
                "name": "boundary_modules_offline_import",
                "ok": True,
                "detail": ",".join(loaded) + "; zero_filesystem_effects",
            }
        )
    except Exception as exc:  # noqa: BLE001
        failures.append((20, "boundary_module_import_failed", f"{type(exc).__name__}: {exc}"))

    return checks, failures


def run_self_check(root, activation_nonce: str | None = None) -> tuple[dict, int]:
    layout = Layout(Path(root))
    result, code = run_preflight(root, activation_nonce)
    result["command"] = "self-check"
    if code != 0:
        return result, code
    state_before = _file_state(layout.db_path)
    probes, failures = _functional_probes(layout)
    result["checks"].extend(probes)
    state_after = _file_state(layout.db_path)
    if state_before != state_after:
        failures.append((26, "ledger_changed_during_self_check", "ledger digest changed"))
    else:
        result["checks"].append({"name": "ledger_untouched", "ok": True, "detail": state_after[:16]})
    sidecars = [s for s in ("-wal", "-shm", "-journal") if Path(str(layout.db_path) + s).exists()]
    if sidecars:
        failures.append((20, "sidecar_created_during_self_check_hold", ",".join(sidecars)))
    if failures:
        c, reason, detail = failures[0]
        result["checks"].append({"name": "failed", "ok": False, "reason": reason, "detail": detail})
        result.update(status="HOLD", code=c, reason=reason)
        return result, c
    result.update(status="OK", code=0, reason="OK")
    return result, 0


def _validate_shadow_input(obj: object) -> dict:
    if not isinstance(obj, dict):
        raise ValueError("input must be a JSON object")
    allowed = {"schema", "project_id", "root_id", "task_id", "x"}
    extra = sorted(set(obj) - allowed)
    if extra:
        raise ValueError(f"unexpected fields: {extra}")
    missing = sorted({"schema", "project_id", "root_id", "x"} - set(obj))
    if missing:
        raise ValueError(f"missing fields: {missing}")
    if obj["schema"] != "orca-gate/day1-shadow-input/v1":
        raise ValueError("schema must be orca-gate/day1-shadow-input/v1")
    out: dict = {"schema": obj["schema"]}
    for key in ("project_id", "root_id"):
        value = obj[key]
        if not isinstance(value, str) or not ID_RE.match(value):
            raise ValueError(f"{key} must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$")
        out[key] = value
    if "task_id" in obj:
        value = obj["task_id"]
        if not isinstance(value, str) or not ID_RE.match(value):
            raise ValueError("task_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
        out["task_id"] = value
    x = obj["x"]
    if not isinstance(x, list) or len(x) != 4:
        raise ValueError("x must be a list of 4 finite numbers")
    vec: list[float] = []
    norm_sq = 0.0
    for item in x:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError("x items must be finite numbers")
        val = float(item)
        if not math.isfinite(val):
            raise ValueError("x items must be finite numbers")
        vec.append(val)
        norm_sq += val * val
    if norm_sq > 1.0 + 1e-9:
        raise ValueError("x must satisfy ||x||_2 <= 1.0")
    out["x"] = vec
    return out


def _build_shadow_advice(vec: list[float]) -> dict:
    """Deterministic, standard-library-only shadow scoring.

    This is an offline illustration, not a trained router: the light arm is
    preferred when the norm is small, heavier arms dominate as it grows. It
    grants nothing and is never applied.
    """
    magnitude = math.sqrt(sum(value * value for value in vec))
    scores = {}
    for arm in SHADOW_ARMS:
        arm_id = arm[0]
        cost = float(arm[6])
        weight = float(arm[8])
        scores[arm_id] = round(weight / (1.0 + cost * magnitude), 6)
    order = sorted(scores, key=lambda key: (-scores[key], key))
    recommended = order[0]
    return {
        "module": "day1.shadow_router",
        "status": "OK",
        "recommended_arm": recommended,
        "fallback_order": order[1:],
        "frozen_cost_cap": 1.0,
        "escalate": False,
        "scores": scores,
        "reasons": ["offline_deterministic_illustration"],
        "advisory_only": True,
        "applied": False,
    }


def run_shadow(root, input_path: str | None) -> tuple[dict, int]:
    layout = Layout(Path(root))
    result = _base_result("shadow", layout)
    result["record_path"] = None
    result["record_sha256"] = None
    result["advice"] = None

    try:
        if input_path is None:
            raw_obj = json.loads(json.dumps(BUILTIN_SAMPLE))
            source = "synthetic-sample"
        else:
            p = Path(input_path)
            if not p.is_absolute():
                raise ValueError("input path must be absolute")
            if _is_link(p) or not p.is_file():
                raise ValueError("input file missing or link")
            raw = p.read_bytes()
            if len(raw) > MAX_INPUT_BYTES:
                raise ValueError("input exceeds 65536 bytes")
            if raw.startswith(b"\xef\xbb\xbf"):
                raise ValueError("input must be UTF-8 without BOM")
            raw_obj = json.loads(raw.decode("utf-8"))
            source = "input"
        sanitized = _validate_shadow_input(raw_obj)
    except Exception as exc:  # noqa: BLE001
        result["checks"].append({"name": "shadow_input", "ok": False, "reason": "invalid_shadow_input", "detail": f"{type(exc).__name__}: {exc}"})
        result.update(status="REJECTED", code=10, reason="invalid_shadow_input", external_effects=0)
        return result, 10

    try:
        # N1: record the real bundle digest (fail closed when it is invalid).
        bundle = _check_bundle()
        result["bundle_sha256"] = bundle["bundle_sha256"]
        # B3: reject intermediate symlink/junction components before any mkdir.
        _check_chain(layout.root, layout.state_dir, "state_dir")
        _check_chain(layout.root, layout.shadow_dir, "shadow_dir")
        advice = _build_shadow_advice(sanitized["x"])
        input_canonical = json.dumps(sanitized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        now = _dt.datetime.now().astimezone()
        record = {
            "schema": "orca-gate/day1-shadow-advice/v1",
            "batch": SUPPORTED_BATCH,
            "mode": "shadow",
            "authority": "none",
            "applied": False,
            "production_enabled": False,
            "guarantee": "PATH_ONLY",
            "recorded_at": now.isoformat(timespec="seconds"),
            "date": now.strftime("%Y-%m-%d"),
            "bundle_sha256": result["bundle_sha256"],
            "source_bundle_sha256": SOURCE_BUNDLE_SHA256,
            "source": source,
            "input_sha256": _sha256_bytes(input_canonical.encode("utf-8")),
            "input": sanitized,
            "advice": advice,
            "disagreement": {
                "human_decision": None,
                "note": "Shadow advice grants nothing; a human records any disagreement and no route, cost, role or threshold changes.",
            },
            "external_effects": 0,
        }
        line = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
        if _is_link(layout.shadow_dir):
            raise OSError("shadow dir is a link")
        layout.shadow_dir.mkdir(parents=True, exist_ok=True)
        # Re-check after mkdir and again before the append: a state junction
        # swapped in at any point must never redirect the log outside the root.
        _check_chain(layout.root, layout.shadow_dir, "shadow_dir")
        if _is_link(layout.shadow_dir) or not layout.shadow_dir.is_dir():
            raise OSError("shadow dir invalid")
        target = layout.shadow_dir / (now.strftime("%Y-%m-%d") + ".jsonl")
        _check_chain(layout.root, target, "shadow_log")
        if _is_link(target):
            raise OSError("shadow log is a link")
        data = line.encode("utf-8")
        with open(target, "ab") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        with open(target, "rb") as fh:
            tail = fh.read()
        if not tail.endswith(data) or tail.count(b"\n") < 1:
            raise OSError("shadow append readback mismatch")
        if _sha256_bytes(tail[-len(data):]) != _sha256_bytes(data):
            raise OSError("shadow append digest mismatch")
    except CheckFailure as exc:
        result["checks"].append({"name": "shadow_paths", "ok": False, "reason": exc.reason, "detail": exc.detail})
        result.update(status="HOLD", code=exc.code, reason=exc.reason)
        return result, exc.code
    except Exception as exc:  # noqa: BLE001
        result["checks"].append({"name": "shadow_write", "ok": False, "reason": "shadow_write_failed", "detail": f"{type(exc).__name__}: {exc}"})
        result.update(status="HOLD", code=26, reason="shadow_write_failed")
        return result, 26

    result.update(
        status="OK",
        code=0,
        reason="OK",
        record_path=str(target),
        record_sha256=_sha256_bytes(data),
        advice={
            "status": advice["status"],
            "recommended_arm": advice["recommended_arm"],
            "escalate": advice["escalate"],
            "applied": False,
        },
        external_effects=0,
    )
    return result, 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="day1.py", description="orca_gate_v1 v2.0.0-rc.1 Day-1 bypass entry (read-only/shadow, no authority)")
    parser.add_argument("--root", required=True, help="runtime root; state lives under <root>/state/orca_gate_v1")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("preflight", "self-check"):
        p = sub.add_parser(name)
        p.add_argument("--activation-check", dest="activation_nonce", default=None, help=argparse.SUPPRESS)
    p_shadow = sub.add_parser("shadow")
    p_shadow.add_argument("--input", dest="input_path", default=None, help="absolute path to a desensitized JSON input; the built-in synthetic sample is used when omitted")
    args = parser.parse_args(argv)

    if args.command == "preflight":
        result, code = run_preflight(args.root, getattr(args, "activation_nonce", None))
    elif args.command == "self-check":
        result, code = run_self_check(args.root, getattr(args, "activation_nonce", None))
    else:
        result, code = run_shadow(args.root, args.input_path)

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return int(code)


if __name__ == "__main__":
    raise SystemExit(main())