#!/usr/bin/env python3
"""orca_gate_v1 v2.0.0-rc.1 upgrade installer (local bypass drill).

Copies the source bundle into ``<root>/tools/orca_gate_v1`` after verifying
every runtime file against ``bundle.json``, backs up the previous runtime and
switch to ``state/orca_gate_v1/rollback/v2.0.0-rc.1/`` before the first upgrade,
checks ledger occupancy before any write, reuses or creates the shared ledger,
runs ``day1 preflight`` / ``self-check`` and writes the switch last.

Both ``--root`` and ``--source`` are required; there is no private default path.
This script never touches the network, never writes a private handbook and never
enables production.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import datetime as _dt
import hashlib
import importlib
import json
import os
import secrets
import sqlite3
import stat
import subprocess
from pathlib import Path

SUPPORTED_BATCH = "v2.0.0-rc.1"
DAY1_DB_ID = "orca-gate-v1-shared"

EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_HOLD = 4
EXIT_VERIFY = 5
EXIT_LOCK = 6
EXIT_INTERRUPTED = 97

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
TEMPLATE_FILES = ("day1.py", "DAY1.md")
WHITELIST = tuple(
    [f"gate/{name}" for name in GATE_FILES]
    + [f"contracts/{name}" for name in CONTRACTS_FILES]
)
RUNTIME_FILES = frozenset(WHITELIST + TEMPLATE_FILES)
SKIPPED_DIRS = frozenset({"__pycache__", "control", "tests"})


class Stop(Exception):
    def __init__(self, code: int, status: str, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.code = int(code)
        self.status = status
        self.reason = reason
        self.detail = detail


def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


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


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write(path: Path, data: bytes, root: Path | None = None, label: str = "file") -> None:
    """Write atomically; when ``root`` is given, re-validate the whole path
    chain (including the temporary sibling) before touching the filesystem.
    """
    if root is not None:
        _check_chain(root, path, label)
    tmp = path.with_name(f".{path.name}.orca-tmp-{os.getpid()}-{secrets.token_hex(3)}")
    try:
        with open(tmp, "xb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _ensure_dir(path: Path) -> None:
    for p in [path, *path.parents]:
        if _is_link(p):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "path_component_is_link", str(p))
    if path.exists():
        if not path.is_dir():
            raise Stop(EXIT_CONFLICT, "CONFLICT", "path_not_directory", str(path))
        return
    path.mkdir(parents=True, exist_ok=True)


def _check_chain(root: Path, target: Path, label: str) -> None:
    """Reject any symlink/junction between ``root`` and ``target``.

    Every component is inspected (never only the leaf) and the resolved target
    must stay strictly inside the resolved root, so <root>/tools and
    <root>/state cannot redirect a write or delete outside the root.
    """
    root_resolved = root.resolve()
    if _is_link(root) or _is_link(root_resolved):
        raise Stop(EXIT_CONFLICT, "CONFLICT", f"{label}_root_is_link", str(root))
    try:
        rel_parts = target.relative_to(root_resolved).parts
    except ValueError:
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_escape", str(target))
    current = root_resolved
    for part in rel_parts:
        current = current / part
        if _is_link(current):
            raise Stop(EXIT_CONFLICT, "CONFLICT", f"{label}_path_component_is_link", str(current))
    try:
        resolved = target.resolve()
        inside = resolved == root_resolved or resolved.is_relative_to(root_resolved)
    except (OSError, ValueError) as exc:
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_unresolvable",
                   f"{type(exc).__name__}: {exc}") from exc
    if not inside:
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_escape", str(target))


def _safe_target(base: Path, rel: object) -> Path:
    """Join a manifest-relative path and refuse anything outside ``base``."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise Stop(EXIT_VERIFY, "FAILED", "runtime_entry_path_invalid", repr(rel)[:120])
    if "\\" in rel or rel.startswith("/"):
        raise Stop(EXIT_VERIFY, "FAILED", "runtime_entry_path_invalid", rel)
    if any(part in ("", ".", "..") for part in rel.split("/")):
        raise Stop(EXIT_VERIFY, "FAILED", "runtime_entry_path_invalid", rel)
    target = base
    for part in rel.split("/"):
        target = target / part
        if _is_link(target):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_entry_is_link", str(target))
    resolved = target.resolve()
    if resolved == base.resolve() or not resolved.is_relative_to(base.resolve()):
        raise Stop(EXIT_VERIFY, "FAILED", "runtime_entry_path_escape", rel)
    return target


def _log_step(root: Path, steps_path: Path, actor: str, step: str, status: str, **detail: object) -> None:
    _check_chain(root, steps_path, "steps")
    seq = 1
    if steps_path.is_file():
        with open(steps_path, "rb") as fh:
            seq = sum(1 for _ in fh) + 1
    entry = {"seq": seq, "ts": _now(), "actor": actor, "step": step, "status": status}
    entry.update(detail)
    line = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    with open(steps_path, "ab") as fh:
        fh.write(line.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())


def _verify_source(source: Path) -> tuple[dict, bytes]:
    """Verify the source bundle manifest and every runtime file it lists."""
    if _is_link(source) or not source.is_dir():
        raise Stop(EXIT_VERIFY, "FAILED", "source_missing_or_link", str(source))
    bundle_path = source / "bundle.json"
    if _is_link(bundle_path) or not bundle_path.is_file():
        raise Stop(EXIT_VERIFY, "FAILED", "source_bundle_missing", str(bundle_path))
    raw = bundle_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf") or b"\r" in raw:
        raise Stop(EXIT_VERIFY, "FAILED", "source_bundle_encoding_invalid", str(bundle_path))
    try:
        bundle = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise Stop(EXIT_VERIFY, "FAILED", "source_bundle_unreadable", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(bundle, dict) or bundle.get("schema") != "orca-gate/bundle/v1":
        raise Stop(EXIT_VERIFY, "FAILED", "source_bundle_invalid", "")
    if bundle.get("batch") != SUPPORTED_BATCH:
        raise Stop(EXIT_VERIFY, "FAILED", "source_bundle_batch_mismatch", str(bundle.get("batch")))
    entries = bundle.get("files")
    if not isinstance(entries, list) or bundle.get("file_count") != len(entries):
        raise Stop(EXIT_VERIFY, "FAILED", "source_bundle_files_invalid", "")
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"path", "bytes", "sha256"}:
            raise Stop(EXIT_VERIFY, "FAILED", "source_bundle_entry_invalid", repr(entry)[:120])
        rel = entry["path"]
        if rel in seen:
            raise Stop(EXIT_VERIFY, "FAILED", "source_bundle_entry_duplicate", str(rel))
        seen.add(rel)
        target = _safe_target(source, rel)
        if _is_link(target) or not target.is_file():
            raise Stop(EXIT_VERIFY, "FAILED", "source_file_missing", rel)
        data = target.read_bytes()
        if len(data) != entry["bytes"] or _sha256_bytes(data) != entry["sha256"]:
            raise Stop(EXIT_VERIFY, "FAILED", "source_file_digest_mismatch", rel)
        if data.startswith(b"\xef\xbb\xbf") or b"\r" in data:
            raise Stop(EXIT_VERIFY, "FAILED", "source_file_encoding_invalid", rel)
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Stop(EXIT_VERIFY, "FAILED", "source_file_encoding_invalid", f"{rel}: {exc}") from exc
    if seen != set(RUNTIME_FILES):
        raise Stop(
            EXIT_VERIFY,
            "FAILED",
            "source_file_set_mismatch",
            f"missing={sorted(set(RUNTIME_FILES) - seen)} extra={sorted(seen - set(RUNTIME_FILES))}",
        )
    return bundle, raw


def _build_runtime_plan(source: Path, bundle: dict, bundle_bytes: bytes) -> dict:
    entries = {rel: (source / rel).read_bytes() for rel in sorted(RUNTIME_FILES)}
    files = [{"path": rel, "bytes": len(entries[rel]), "sha256": _sha256_bytes(entries[rel])}
             for rel in sorted(entries)]
    return {
        "entries": entries,
        "files": files,
        "bundle_bytes": bundle_bytes,
        "bundle_sha256": _sha256_bytes(bundle_bytes),
        "file_count": len(files),
    }


def _precheck_ledger_occupancy(db_path: Path) -> dict:
    """Read-only occupancy check before any runtime write; unknown means HOLD."""
    if _is_link(db_path):
        raise Stop(EXIT_HOLD, "HOLD", "ledger_is_link_preserve", str(db_path))
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(db_path) + suffix)
        if side.exists() or _is_link(side):
            raise Stop(EXIT_HOLD, "HOLD", "ledger_sidecar_present_hold", str(side))
    if not db_path.exists():
        return {"status": "absent"}
    if not db_path.is_file():
        raise Stop(EXIT_HOLD, "HOLD", "ledger_not_regular_file_hold", str(db_path))
    conn = None
    try:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        # Fail-closed occupancy: a non-terminal action (PREPARED, IN_FLIGHT,
        # UNKNOWN or any unexpected state), an unresolved reservation or a
        # slot held by a non-terminal action all stop the install. Resource
        # and budget names are never used to guess whether it is busy.
        nonterminal = [dict(row) for row in conn.execute(
            "SELECT action_id,k,kind,logical_slot,state FROM action "
            "WHERE state NOT IN ('CONFIRMED','REJECTED_NO_EFFECT') ORDER BY action_id")]
        open_reservation_rows = [dict(row) for row in conn.execute(
            "SELECT r.action_id,a.state,r.budget_id,r.cap FROM reservations r "
            "JOIN action a ON a.action_id=r.action_id "
            "WHERE r.actual IS NULL ORDER BY r.budget_id, r.action_id")]
        held_slots = [dict(row) for row in conn.execute(
            "SELECT a.action_id,a.state,a.kind,s.resource_id,s.slot_no FROM slot s "
            "JOIN action a ON a.action_id=s.action_id "
            "WHERE a.state NOT IN ('CONFIRMED','REJECTED_NO_EFFECT') "
            "ORDER BY s.resource_id,s.slot_no")]
        # B2: count every unresolved reservation in the table itself, not only
        # the ones that join to an action row, so an orphaned open reservation
        # cannot slip past the occupancy check.
        open_reservations = int(conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE actual IS NULL").fetchone()[0])
        orphan_open_rows = [dict(row) for row in conn.execute(
            "SELECT r.action_id,r.budget_id,r.cap FROM reservations r "
            "WHERE r.actual IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM action a WHERE a.action_id=r.action_id) "
            "ORDER BY r.budget_id, r.action_id")]
        fk_violations = [[str(v) for v in row] for row in conn.execute("PRAGMA foreign_key_check")]
    except sqlite3.Error as exc:
        raise Stop(EXIT_HOLD, "HOLD", "ledger_read_error_preserve", f"{type(exc).__name__}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()
    if nonterminal or open_reservation_rows or held_slots or open_reservations > 0 or fk_violations:
        raise Stop(
            EXIT_HOLD,
            "HOLD",
            "nonterminal_actions_or_open_occupancy_preserve",
            json.dumps({"nonterminal_actions": nonterminal,
                        "open_reservation_rows": open_reservation_rows,
                        "open_reservations": open_reservations,
                        "orphan_open_reservations": orphan_open_rows,
                        "foreign_key_violations": fk_violations[:20],
                        "held_slots": held_slots},
                       ensure_ascii=False)[:1500],
        )
    return {"status": "clear"}


def _capture_runtime(root: Path, runtime_dir: Path, backup_dir: Path) -> dict:
    """Copy the pre-upgrade runtime package byte-exactly into backup_dir."""
    _check_chain(root, runtime_dir, "runtime_dir")
    _check_chain(root, backup_dir, "runtime_backup_dir")
    if not runtime_dir.exists() and not _is_link(runtime_dir):
        return {"existed": False, "files": {}}
    if _is_link(runtime_dir) or not runtime_dir.is_dir():
        raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_runtime_not_directory", str(runtime_dir))
    files: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(runtime_dir, followlinks=False):
        cur = Path(dirpath)
        for dname in list(dirnames):
            child = cur / dname
            if dname in SKIPPED_DIRS:
                dirnames.remove(dname)
                continue
            if _is_link(child):
                raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_runtime_contains_link", str(child))
        for fname in filenames:
            child = cur / fname
            if _is_link(child) or not child.is_file():
                raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_runtime_contains_link_or_special", str(child))
            if fname.endswith(".pyc"):
                raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_runtime_contains_cache", str(child))
            files[child.relative_to(runtime_dir).as_posix()] = child.read_bytes()
    if _is_link(backup_dir):
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_dir_is_link", str(backup_dir))
    for rel, data in sorted(files.items()):
        dst = backup_dir / rel
        _ensure_dir(dst.parent)
        _atomic_write(dst, data, root, "runtime_backup_file")
    return {"existed": True, "files": files}


def _load_runtime_backup(backup_dir: Path, manifest_path: Path) -> dict:
    if _is_link(manifest_path) or not manifest_path.is_file():
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_manifest_missing", str(manifest_path))
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_manifest_unreadable", f"{type(exc).__name__}: {exc}") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != "orca-gate/runtime-backup/v1"
        or manifest.get("batch") != SUPPORTED_BATCH
        or not isinstance(manifest.get("existed"), bool)
        or not isinstance(manifest.get("files"), list)
    ):
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_manifest_invalid", "")
    files: dict[str, bytes] = {}
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or set(entry) != {"path", "bytes", "sha256"}:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_entry_invalid", repr(entry)[:120])
        rel = entry["path"]
        target = _safe_target(backup_dir, rel)
        if rel in files:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_entry_duplicate", rel)
        if _is_link(target) or not target.is_file():
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_file_missing", rel)
        data = target.read_bytes()
        if len(data) != entry["bytes"] or _sha256_bytes(data) != entry["sha256"]:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_file_digest_mismatch", rel)
        files[rel] = data
    actual: set[str] = set()
    if backup_dir.is_dir() and not _is_link(backup_dir):
        for dirpath, dirnames, filenames in os.walk(backup_dir, followlinks=False):
            for dname in dirnames:
                if _is_link(Path(dirpath) / dname):
                    raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_contains_link", str(Path(dirpath) / dname))
            for fname in filenames:
                child = Path(dirpath) / fname
                if _is_link(child):
                    raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_contains_link", str(child))
                actual.add(child.relative_to(backup_dir).as_posix())
    if actual != set(files):
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_file_set_mismatch", f"extra={sorted(actual - set(files))}")
    if not manifest["existed"] and files:
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_marker_invalid", "")
    return {"existed": manifest["existed"], "files": files}


def _write_runtime_backup_manifest(root: Path, backup_dir: Path, manifest_path: Path, captured: dict) -> None:
    files = [{"path": rel, "bytes": len(data), "sha256": _sha256_bytes(data)}
             for rel, data in sorted(captured["files"].items())]
    manifest = {
        "schema": "orca-gate/runtime-backup/v1",
        "batch": SUPPORTED_BATCH,
        "dir": "tools/orca_gate_v1",
        "existed": captured["existed"],
        "file_count": len(files),
        "files": files,
        "captured_at": _now(),
    }
    _ensure_dir(backup_dir)
    _atomic_write(manifest_path, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                  root, "runtime_backup_manifest")


def _run_day1(runtime_dir: Path, root: Path, command: str, activation_nonce: str | None = None) -> tuple[int, dict | None, str]:
    argv = [sys.executable, "-B", str(runtime_dir / "day1.py"), "--root", str(root), command]
    if activation_nonce is not None:
        argv += ["--activation-check", activation_nonce]
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(argv, cwd=str(runtime_dir), env=env, capture_output=True, timeout=180)
    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    parsed = None
    if stdout:
        try:
            parsed = json.loads(stdout.splitlines()[-1])
        except json.JSONDecodeError:
            parsed = None
    return proc.returncode, parsed, (stdout + ("\nSTDERR: " + stderr if stderr else ""))


def _open_ledger(runtime_dir: Path, db_path: Path, initialize: bool):
    if str(runtime_dir) not in sys.path:
        sys.path.insert(0, str(runtime_dir))
    bootstrap = importlib.import_module("gate.bootstrap")
    types = importlib.import_module("gate.types")
    profile = types.ApprovedProfile(db_path=db_path, db_id=DAY1_DB_ID,
                                    initialize=initialize, interpreter=sys.executable)
    return bootstrap.open_checked(profile, not initialize), types


def _ledger_readback(runtime_dir: Path, db_path: Path) -> dict:
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(db_path) + suffix)
        if side.exists() or _is_link(side):
            raise Stop(EXIT_VERIFY, "FAILED", "ledger_sidecar_present_hold", str(side))
    conn = None
    try:
        conn, _types = _open_ledger(runtime_dir, db_path, initialize=False)
        journal = str(conn.execute("PRAGMA main.journal_mode").fetchone()[0]).lower()
        sync = conn.execute("PRAGMA main.synchronous").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        integrity = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        db_id = conn.execute("SELECT db_id FROM meta WHERE singleton=1").fetchone()[0]
    except Stop:
        raise
    except Exception as exc:  # noqa: BLE001
        raise Stop(EXIT_VERIFY, "FAILED", "ledger_verification_failed", f"{type(exc).__name__}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(db_path) + suffix)
        if side.exists() or _is_link(side):
            raise Stop(EXIT_VERIFY, "FAILED", "ledger_sidecar_present_hold", str(side))
    if journal != "delete" or sync != 3 or foreign_keys != 1 or busy_timeout != 5000 or integrity != ["ok"]:
        raise Stop(
            EXIT_VERIFY,
            "FAILED",
            "ledger_guard_readback_failed",
            f"journal={journal} sync={sync} fk={foreign_keys} busy={busy_timeout} integrity={integrity}",
        )
    if str(db_id) != DAY1_DB_ID:
        raise Stop(EXIT_VERIFY, "FAILED", "ledger_db_id_mismatch", str(db_id))
    return {
        "journal_mode": journal,
        "synchronous": sync,
        "foreign_keys": foreign_keys,
        "busy_timeout": busy_timeout,
        "integrity": "ok",
        "db_id": str(db_id),
    }


def _restore_previous_switch(root: Path, enabled_path: Path, prev: dict) -> str:
    _check_chain(root, enabled_path, "switch")
    if prev.get("existed") is True:
        data = str(prev.get("content", "")).encode("utf-8")
        if _sha256_bytes(data) != prev.get("sha256"):
            raise Stop(EXIT_VERIFY, "FAILED", "previous_switch_digest_mismatch", str(enabled_path))
        if enabled_path.exists() and not _is_link(enabled_path) and enabled_path.read_bytes() == data:
            return "kept"
        _atomic_write(enabled_path, data, root, "switch")
        if _sha256_file(enabled_path) != prev.get("sha256"):
            raise Stop(EXIT_VERIFY, "FAILED", "previous_switch_restore_readback_failed", str(enabled_path))
        return "restored"
    if enabled_path.exists() or _is_link(enabled_path):
        if _is_link(enabled_path):
            raise Stop(EXIT_VERIFY, "FAILED", "switch_is_link", str(enabled_path))
        enabled_path.unlink()
        return "removed"
    return "absent"


def _restore_runtime(root: Path, runtime_dir: Path, captured: dict, plan: dict) -> str:
    old_files: dict[str, bytes] = captured["files"]
    changed = 0
    _check_chain(root, runtime_dir, "runtime_dir")
    for rel, data in old_files.items():
        dst = runtime_dir / rel
        _ensure_dir(dst.parent)
        if dst.is_file() and not _is_link(dst) and dst.read_bytes() == data:
            continue
        _atomic_write(dst, data, root, "runtime_file")
        changed += 1
    for rel in plan["entries"]:
        if rel in old_files:
            continue
        dst = runtime_dir / rel
        _check_chain(root, dst, "runtime_file")
        if dst.exists() and not _is_link(dst):
            dst.unlink()
            changed += 1
    bundle_dst = runtime_dir / "bundle.json"
    if "bundle.json" not in old_files:
        _check_chain(root, bundle_dst, "bundle_json")
        if bundle_dst.exists() and not _is_link(bundle_dst):
            bundle_dst.unlink()
            changed += 1
    for name in ("gate", "contracts"):
        d = runtime_dir / name
        if d.is_dir() and not _is_link(d):
            _check_chain(root, d, "runtime_dir")
            try:
                if not any(d.iterdir()):
                    d.rmdir()
            except OSError:
                pass
    if not captured["existed"]:
        if runtime_dir.is_dir() and not _is_link(runtime_dir):
            _check_chain(root, runtime_dir, "runtime_dir")
            try:
                if not any(runtime_dir.iterdir()):
                    runtime_dir.rmdir()
            except OSError:
                pass
        return "removed" if changed else "absent"
    return "restored" if changed else "unchanged"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="orca_gate_v1 v2.0.0-rc.1 upgrade installer (requires --root and --source)")
    parser.add_argument("--batch", default=SUPPORTED_BATCH)
    parser.add_argument("--root", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--test-fault-after", dest="fault_after", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    result: dict = {
        "schema": "orca-gate/control-result/v1",
        "command": "install",
        "batch": args.batch,
        "status": "FAILED",
        "code": 1,
        "reason": "not_started",
        "detail": "",
        "root": None,
        "source": None,
        "runtime_dir": None,
        "state_dir": None,
        "rollback_dir": None,
        "steps_path": None,
        "bundle_sha256": None,
        "switch": None,
        "ledger": None,
        "ledger_precheck": None,
        "runtime": None,
        "backup": None,
        "production_enabled": False,
        "external_effects": 0,
    }

    lock_path: Path | None = None
    lock_nonce: str | None = None
    steps_path: Path | None = None
    lock_acquired = False
    may_log = False

    try:
        if args.batch != SUPPORTED_BATCH:
            raise Stop(EXIT_USAGE, "FAILED", "unsupported_batch", f"only {SUPPORTED_BATCH} is supported")

        root_raw = Path(args.root)
        if not root_raw.is_absolute():
            raise Stop(EXIT_USAGE, "FAILED", "root_must_be_absolute", str(root_raw))
        if _is_link(root_raw):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "root_is_link", str(root_raw))
        root = root_raw.resolve()
        if not root.is_dir():
            raise Stop(EXIT_CONFLICT, "CONFLICT", "root_missing", str(root))
        for p in root.parents:
            if _is_link(p):
                raise Stop(EXIT_CONFLICT, "CONFLICT", "root_parent_is_link", str(p))

        source_raw = Path(args.source)
        if not source_raw.is_absolute():
            raise Stop(EXIT_USAGE, "FAILED", "source_must_be_absolute", str(source_raw))
        if _is_link(source_raw):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "source_is_link", str(source_raw))
        source = source_raw.resolve()
        if not source.is_dir():
            raise Stop(EXIT_CONFLICT, "CONFLICT", "source_missing", str(source))
        for p in source.parents:
            if _is_link(p):
                raise Stop(EXIT_CONFLICT, "CONFLICT", "source_parent_is_link", str(p))

        result.update(root=str(root), source=str(source))

        runtime_dir = root / "tools" / "orca_gate_v1"
        state_dir = root / "state" / "orca_gate_v1"
        rb_dir = state_dir / "rollback" / SUPPORTED_BATCH
        enabled_path = state_dir / "enabled.json"
        lock_path = state_dir / "maintenance.lock"
        db_path = state_dir / "gate.sqlite3"
        runtime_backup_dir = rb_dir / "runtime.before"
        runtime_backup_json = rb_dir / "runtime-before.json"
        manifest_path = rb_dir / "manifest.json"
        prev_path = rb_dir / "previous-switch.json"
        steps_path = rb_dir / "steps.jsonl"
        result.update(runtime_dir=str(runtime_dir), state_dir=str(state_dir),
                      rollback_dir=str(rb_dir), steps_path=str(steps_path))

        # Reject intermediate symlink/junction components so <root>/tools and
        # <root>/state can never redirect a write or delete outside the root.
        for label, target in (
            ("runtime_dir", runtime_dir),
            ("state_dir", state_dir),
            ("rollback_dir", rb_dir),
            ("switch", enabled_path),
            ("lock", lock_path),
            ("ledger", db_path),
            ("runtime_backup_dir", runtime_backup_dir),
            ("runtime_backup_manifest", runtime_backup_json),
            ("manifest", manifest_path),
            ("previous_switch", prev_path),
            ("steps", steps_path),
        ):
            _check_chain(root, target, label)

        # --- exclusive maintenance lock --------------------------------------
        _ensure_dir(state_dir)
        lock_nonce = secrets.token_hex(16)
        _check_chain(root, lock_path, "lock")
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError as exc:
            raise Stop(EXIT_LOCK, "HOLD", "maintenance_lock_held", str(lock_path)) from exc
        with os.fdopen(fd, "wb") as fh:
            fh.write(json.dumps({
                "schema": "orca-gate/maintenance-lock/v1",
                "action": "install",
                "batch": SUPPORTED_BATCH,
                "pid": os.getpid(),
                "nonce": lock_nonce,
                "started_at": _now(),
            }).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        lock_acquired = True
        may_log = True
        _ensure_dir(rb_dir)
        _log_step(root, steps_path, "install", "lock", "done", pid=os.getpid())

        def fault(step_name: str) -> None:
            if args.fault_after == step_name:
                raise Stop(EXIT_INTERRUPTED, "INTERRUPTED", "test_fault_injected", f"after={step_name}")

        # --- source verification ---------------------------------------------
        bundle, bundle_bytes = _verify_source(source)
        plan = _build_runtime_plan(source, bundle, bundle_bytes)
        result["bundle_sha256"] = plan["bundle_sha256"]
        _log_step(root, steps_path, "install", "source-verify", "done",
                  file_count=plan["file_count"], bundle_sha256=plan["bundle_sha256"])

        # --- ledger occupancy pre-check (read only, before any runtime write) -
        occupancy = _precheck_ledger_occupancy(db_path)
        result["ledger_precheck"] = occupancy
        _log_step(root, steps_path, "install", "ledger-precheck", "done", ledger_status=occupancy["status"])

        # --- capture old switch + old runtime (before any write) -------------
        sw_exists = enabled_path.exists() or _is_link(enabled_path)
        prev_record = {
            "schema": "orca-gate/day1-previous-switch/v1",
            "batch": SUPPORTED_BATCH,
            "existed": bool(sw_exists),
            "sha256": None,
            "bytes": 0,
            "content": None,
        }
        if sw_exists:
            if _is_link(enabled_path) or not enabled_path.is_file():
                raise Stop(EXIT_CONFLICT, "CONFLICT", "switch_not_regular_file", str(enabled_path))
            sw_raw = enabled_path.read_bytes()
            try:
                sw_text = sw_raw.decode("utf-8")
                json.loads(sw_text)
            except Exception as exc:  # noqa: BLE001
                raise Stop(EXIT_CONFLICT, "CONFLICT", "existing_switch_unreadable", f"{type(exc).__name__}: {exc}") from exc
            prev_record.update(existed=True, sha256=_sha256_bytes(sw_raw), bytes=len(sw_raw), content=sw_text)

        prev_kept = False
        if prev_path.exists():
            if _is_link(prev_path) or not prev_path.is_file():
                raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_switch_backup_invalid", str(prev_path))
            try:
                old_prev = json.loads(prev_path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_switch_backup_invalid", f"{type(exc).__name__}: {exc}") from exc
            if (not isinstance(old_prev, dict)
                    or old_prev.get("schema") != "orca-gate/day1-previous-switch/v1"
                    or old_prev.get("batch") != SUPPORTED_BATCH
                    or not isinstance(old_prev.get("existed"), bool)):
                raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_switch_backup_invalid", str(prev_path))
            prev_record = old_prev
            prev_kept = True
        else:
            _atomic_write(prev_path, (json.dumps(prev_record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                          root, "previous_switch")

        back_exists = runtime_backup_json.is_file() and not _is_link(runtime_backup_json)
        if back_exists:
            captured = _load_runtime_backup(runtime_backup_dir, runtime_backup_json)
            backup_kept = True
        else:
            if runtime_backup_json.exists() or _is_link(runtime_backup_json):
                raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_manifest_invalid", str(runtime_backup_json))
            captured = _capture_runtime(root, runtime_dir, runtime_backup_dir)
            _write_runtime_backup_manifest(root, runtime_backup_dir, runtime_backup_json, captured)
            backup_kept = False
        result["backup"] = {
            "runtime_before_existed": captured["existed"],
            "runtime_before_file_count": len(captured["files"]),
            "runtime_backup_kept": backup_kept,
            "previous_switch_existed": prev_record["existed"],
            "previous_switch_kept": prev_kept,
        }
        _log_step(root, steps_path, "install", "backup-previous", "done",
                  runtime_existed=captured["existed"], runtime_files=len(captured["files"]),
                  runtime_backup_kept=backup_kept, previous_existed=prev_record["existed"], previous_kept=prev_kept)

        # --- manifest ---------------------------------------------------------
        manifest = {
            "schema": "orca-gate/rollback-manifest/v1",
            "batch": SUPPORTED_BATCH,
            "root": str(root),
            "created_at": _now(),
            "source": {
                "path": str(source),
                "batch": SUPPORTED_BATCH,
                "bundle_sha256": bundle.get("source_bundle_sha256"),
                "file_count": plan["file_count"],
            },
            "runtime": {
                "dir": "tools/orca_gate_v1",
                "file_count": plan["file_count"],
                "bundle_json_sha256": plan["bundle_sha256"],
                "bundle_json_bytes": len(plan["bundle_bytes"]),
                "files": plan["files"],
            },
            "backups": {
                "runtime_before_manifest": "runtime-before.json",
                "previous_switch": "previous-switch.json",
            },
            "control": {
                "install_py_sha256": _sha256_file(Path(__file__).resolve()),
                "rollback_py_sha256": _sha256_file(Path(__file__).resolve().parent / "rollback.py")
                if (Path(__file__).resolve().parent / "rollback.py").is_file() else None,
            },
            "updated_at": _now(),
        }
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        manifest_action = "written"
        if manifest_path.is_file() and not _is_link(manifest_path):
            try:
                old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                old_manifest = None
            if isinstance(old_manifest, dict) and {k: v for k, v in old_manifest.items() if k not in ("created_at", "updated_at")} == \
                    {k: v for k, v in manifest.items() if k not in ("created_at", "updated_at")}:
                manifest_bytes = manifest_path.read_bytes()
                manifest_action = "kept"
        if manifest_action == "written":
            _atomic_write(manifest_path, manifest_bytes, root, "manifest")
        _log_step(root, steps_path, "install", "manifest", "done" if manifest_action == "written" else "kept",
                  manifest_sha256=_sha256_bytes(manifest_bytes), action=manifest_action)
        fault("manifest")

        # --- copy / upgrade runtime whitelist + switch helper files ----------
        planned = set(plan["entries"]) | {"bundle.json"}
        extras = sorted(set(captured["files"]) - planned)
        if extras:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_runtime_unexpected_files", ",".join(extras[:10]))
        copied = updated = skipped = 0
        for rel in sorted(plan["entries"]):
            data = plan["entries"][rel]
            dst = _safe_target(runtime_dir, rel)
            _ensure_dir(dst.parent)
            _check_chain(root, dst, "runtime_file")
            if dst.exists() or _is_link(dst):
                if _is_link(dst) or not dst.is_file():
                    raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_target_not_regular_file", rel)
                if dst.read_bytes() == data:
                    skipped += 1
                    continue
                _atomic_write(dst, data, root, "runtime_file")
                updated += 1
            else:
                _atomic_write(dst, data, root, "runtime_file")
                copied += 1
            if _sha256_bytes(dst.read_bytes()) != _sha256_bytes(data):
                raise Stop(EXIT_VERIFY, "FAILED", "runtime_copy_readback_failed", rel)
        bundle_dst = runtime_dir / "bundle.json"
        _check_chain(root, bundle_dst, "bundle_json")
        if bundle_dst.exists() or _is_link(bundle_dst):
            if _is_link(bundle_dst) or not bundle_dst.is_file():
                raise Stop(EXIT_CONFLICT, "CONFLICT", "bundle_json_not_regular_file", str(bundle_dst))
            if bundle_dst.read_bytes() != plan["bundle_bytes"]:
                _atomic_write(bundle_dst, plan["bundle_bytes"], root, "bundle_json")
                bundle_action = "updated"
            else:
                bundle_action = "kept"
        else:
            _atomic_write(bundle_dst, plan["bundle_bytes"], root, "bundle_json")
            bundle_action = "written"
        if _sha256_file(bundle_dst) != plan["bundle_sha256"]:
            raise Stop(EXIT_VERIFY, "FAILED", "bundle_json_readback_failed", str(bundle_dst))

        actual: dict[str, str] = {}
        for dirpath, dirnames, filenames in os.walk(runtime_dir, followlinks=False):
            for dname in list(dirnames):
                child = Path(dirpath) / dname
                if dname in SKIPPED_DIRS:
                    dirnames.remove(dname)
                    continue
                if _is_link(child):
                    raise Stop(EXIT_VERIFY, "FAILED", "runtime_dir_link", str(child))
            for fname in filenames:
                child = Path(dirpath) / fname
                if _is_link(child):
                    raise Stop(EXIT_VERIFY, "FAILED", "runtime_file_link", child)
                actual[child.relative_to(runtime_dir).as_posix()] = _sha256_bytes(child.read_bytes())
        if set(actual) != planned:
            raise Stop(EXIT_VERIFY, "FAILED", "runtime_file_set_mismatch",
                       f"missing={sorted(planned - set(actual))} extra={sorted(set(actual) - planned)}")
        for entry in plan["files"]:
            if actual.get(entry["path"]) != entry["sha256"]:
                raise Stop(EXIT_VERIFY, "FAILED", "runtime_file_digest_mismatch", entry["path"])
        result["runtime"] = {
            "dir": str(runtime_dir),
            "file_count": plan["file_count"],
            "bundle_json_sha256": plan["bundle_sha256"],
            "copied": copied,
            "updated": updated,
            "skipped": skipped,
            "bundle_json": bundle_action,
        }
        _log_step(root, steps_path, "install", "copy-runtime", "done", copied=copied, updated=updated,
                  skipped=skipped, bundle_json=bundle_action, bundle_sha256=plan["bundle_sha256"])
        fault("copy-runtime")

        # --- ledger: reuse existing, create only when absent ------------------
        for suffix in ("-wal", "-shm", "-journal"):
            side = Path(str(db_path) + suffix)
            if side.exists() or _is_link(side):
                raise Stop(EXIT_VERIFY, "FAILED", "ledger_sidecar_present_hold", str(side))
        if db_path.exists() or _is_link(db_path):
            if _is_link(db_path) or not db_path.is_file():
                raise Stop(EXIT_VERIFY, "FAILED", "ledger_not_regular_file", str(db_path))
            ledger_action = "reused"
        else:
            conn = None
            try:
                conn, _types = _open_ledger(runtime_dir, db_path, initialize=True)
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "code", None)
                raise Stop(EXIT_VERIFY, "FAILED", "ledger_init_failed", f"gate_code={code}: {exc}") from exc
            finally:
                if conn is not None:
                    conn.close()
            ledger_action = "created"
        ledger_info = _ledger_readback(runtime_dir, db_path)
        ledger_info["path"] = str(db_path)
        ledger_info["status"] = ledger_action
        result["ledger"] = ledger_info
        _log_step(root, steps_path, "install", "init-ledger", "done", action=ledger_action, db_id=ledger_info["db_id"],
                  journal_mode=ledger_info["journal_mode"], synchronous=ledger_info["synchronous"])
        fault("init-ledger")

        # --- verify day1 preflight & self-check before enabling --------------
        entry_checks = {}
        for command in ("preflight", "self-check"):
            rc, parsed, raw_out = _run_day1(runtime_dir, root, command, activation_nonce=lock_nonce)
            if (rc != 0 or not isinstance(parsed, dict) or parsed.get("status") != "OK"
                    or parsed.get("code") != 0 or parsed.get("production_enabled") is not False
                    or parsed.get("external_effects") != 0):
                _log_step(root, steps_path, "install", f"verify-{command}", "failed", exit_code=rc, output=raw_out[-400:])
                raise Stop(EXIT_VERIFY, "FAILED", f"day1_{command}_failed", f"exit={rc} output={raw_out[-300:]}")
            entry_checks[command] = {"exit_code": rc, "status": parsed.get("status"), "phase": parsed.get("phase")}
        _log_step(root, steps_path, "install", "verify-entry", "done", **entry_checks)
        fault("verify-entry")

        # --- write switch last ----------------------------------------------
        switch_obj = {
            "schema": "orca-gate/day1-switch/v1",
            "batch": SUPPORTED_BATCH,
            "enabled": True,
            "mode": "shadow",
            "production_enabled": False,
            "bundle_sha256": plan["bundle_sha256"],
            "source_bundle_sha256": bundle.get("source_bundle_sha256"),
            "installed_at": _now(),
        }
        switch_existing_ok = False
        if enabled_path.is_file() and not _is_link(enabled_path):
            try:
                old_sw = json.loads(enabled_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                old_sw = None
            if (isinstance(old_sw, dict) and old_sw.get("enabled") is True
                    and old_sw.get("batch") == SUPPORTED_BATCH
                    and old_sw.get("bundle_sha256") == plan["bundle_sha256"]
                    and old_sw.get("mode") == "shadow"
                    and old_sw.get("production_enabled") is False):
                switch_existing_ok = True
        if not switch_existing_ok:
            _atomic_write(enabled_path, (json.dumps(switch_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                          root, "switch")
        _check_chain(root, enabled_path, "switch")
        readback = json.loads(enabled_path.read_text(encoding="utf-8"))
        if (readback.get("enabled") is not True or readback.get("batch") != SUPPORTED_BATCH
                or readback.get("bundle_sha256") != plan["bundle_sha256"]
                or readback.get("production_enabled") is not False):
            raise Stop(EXIT_VERIFY, "FAILED", "switch_readback_failed", str(enabled_path))
        result["switch"] = {
            "path": str(enabled_path),
            "enabled": True,
            "mode": "shadow",
            "production_enabled": False,
            "bundle_sha256": plan["bundle_sha256"],
            "action": "kept" if switch_existing_ok else "written",
        }
        _log_step(root, steps_path, "install", "enable-switch", "kept" if switch_existing_ok else "done",
                  enabled=True, bundle_sha256=plan["bundle_sha256"])

        # --- release maintenance lock, then verify the normal enabled path ---
        if lock_acquired and lock_path is not None:
            lock_acquired = False
            try:
                _check_chain(root, lock_path, "lock")
                lock_path.unlink()
            except FileNotFoundError:
                pass
        rc, parsed, raw_out = _run_day1(runtime_dir, root, "preflight")
        if rc != 0 or not isinstance(parsed, dict) or parsed.get("status") != "OK" or parsed.get("phase") != "normal":
            _log_step(root, steps_path, "install", "post-enable-preflight", "failed", exit_code=rc, output=raw_out[-400:])
            switch_restore = _restore_previous_switch(root, enabled_path, prev_record)
            runtime_restore = _restore_runtime(root, runtime_dir, captured, plan)
            result["switch"].update(enabled=False, rollback_of_switch=switch_restore)
            if isinstance(result.get("runtime"), dict):
                result["runtime"]["rollback_of_runtime"] = runtime_restore
            raise Stop(EXIT_VERIFY, "FAILED", "post_enable_preflight_failed", f"exit={rc} output={raw_out[-300:]}")
        _log_step(root, steps_path, "install", "post-enable-preflight", "done", exit_code=rc, phase=parsed.get("phase"))

        _log_step(root, steps_path, "install", "install-complete", "done", bundle_sha256=plan["bundle_sha256"])
        result.update(status="OK", code=0, reason="OK", detail="")
        code = 0
    except Stop as exc:
        result.update(status=exc.status, code=exc.code, reason=exc.reason, detail=exc.detail)
        code = exc.code
        if may_log and steps_path is not None and steps_path.parent.is_dir():
            try:
                _log_step(root, steps_path, "install", "install-stop", exc.status.lower(),
                          code=exc.code, reason=exc.reason, detail=exc.detail[:500])
            except (OSError, Stop):
                pass
    except Exception as exc:  # noqa: BLE001
        result.update(status="FAILED", code=EXIT_VERIFY, reason="unexpected_error", detail=f"{type(exc).__name__}: {exc}")
        code = EXIT_VERIFY
        if may_log and steps_path is not None and steps_path.parent.is_dir():
            try:
                _log_step(root, steps_path, "install", "install-stop", "failed", code=code,
                          reason="unexpected_error", detail=str(exc)[:500])
            except (OSError, Stop):
                pass
    finally:
        if lock_acquired and lock_path is not None:
            try:
                _check_chain(root, lock_path, "lock")
            except (OSError, Stop):
                pass
            else:
                try:
                    current = json.loads(lock_path.read_text(encoding="utf-8"))
                    if current.get("nonce") == lock_nonce:
                        lock_path.unlink()
                except Exception:  # noqa: BLE001
                    try:
                        lock_path.unlink()
                    except OSError:
                        pass

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return int(code)


if __name__ == "__main__":
    raise SystemExit(main())