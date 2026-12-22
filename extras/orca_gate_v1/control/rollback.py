#!/usr/bin/env python3
"""orca_gate_v1 v2.0.0-rc.1 one-key rollback.

Exclusive maintenance lock -> verify root, manifest, old-runtime backup and
switch backup -> if the ledger has any non-terminal action, any open reservation
or any slot held by a non-terminal action, keep the occupancy and evidence and
stop (exit 4) without touching the switch -> if the runtime has a
third-party change that is neither old nor new, stay disabled and report a
conflict without overwriting (exit 3) -> immediately disable the switch ->
atomically restore the old runtime file by file, delete files the new release
introduced and restore the old switch bytes (or delete it if it did not exist)
-> keep `gate.sqlite3`, shadow logs and rollback material. A second run makes
no change and exits 0.

Both ``--root`` and ``--source`` are required; there is no private default path.
This script never kills a process, clears a scene, releases quota, deletes a log,
backfills an old database, opens the network or calls a real gateway.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import datetime as _dt
import hashlib
import json
import os
import secrets
import sqlite3
import stat
from pathlib import Path

SUPPORTED_BATCH = "v2.0.0-rc.1"

EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_HOLD = 4
EXIT_VERIFY = 5
EXIT_LOCK = 6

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


def _atomic_write(path: Path, data: bytes) -> None:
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


def _norm(path_str: object) -> str:
    return os.path.normcase(os.path.normpath(str(path_str)))


def _validate_manifest_rel_path(allowed_root: Path, rel: object, label: str) -> Path:
    """Validate one manifest-relative path and return its absolute target.

    Rejects empty paths, absolute paths, drive prefixes, backslashes, `.`/`..`
    or empty components, NUL bytes, symlinked/junction path components and any
    target that does not resolve strictly inside ``allowed_root``. Every
    violation is a verification failure (exit 5); nothing outside the allowed
    root may ever be deleted or written.
    """
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_invalid", repr(rel)[:120])
    if "\\" in rel or rel.startswith("/"):
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_invalid", rel)
    probe = Path(rel)
    if probe.is_absolute() or probe.drive or probe.root:
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_invalid", rel)
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_invalid", rel)
    if _is_link(allowed_root):
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_root_is_link", str(allowed_root))
    target = allowed_root
    for part in parts:
        target = target / part
        if _is_link(target):
            raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_is_link", str(target))
    try:
        root_resolved = allowed_root.resolve()
        resolved = target.resolve()
    except OSError as exc:
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_unresolvable", f"{type(exc).__name__}: {exc}") from exc
    try:
        inside = resolved != root_resolved and resolved.is_relative_to(root_resolved)
    except ValueError:
        inside = False
    if not inside:
        raise Stop(EXIT_VERIFY, "FAILED", f"{label}_path_escape", rel)
    return target


def _check_chain(root: Path, target: Path, label: str) -> None:
    """Reject any symlink/junction between ``root`` and ``target``.

    Every component is inspected (never only the leaf) and the resolved target
    must still sit strictly inside the resolved root. Called before the lock,
    before reading rollback material and before every write or delete.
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


def _log_step(root: Path, steps_path: Path, step: str, status: str, **detail: object) -> None:
    _check_chain(root, steps_path, "steps")
    seq = 1
    if steps_path.is_file():
        with open(steps_path, "rb") as fh:
            seq = sum(1 for _ in fh) + 1
    entry = {"seq": seq, "ts": _now(), "actor": "rollback", "step": step, "status": status}
    entry.update(detail)
    line = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    with open(steps_path, "ab") as fh:
        fh.write(line.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())


def _load_json_file(path: Path, label: str) -> dict:
    if _is_link(path) or not path.is_file():
        raise Stop(EXIT_CONFLICT, "CONFLICT", f"{label}_missing", str(path))
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise Stop(EXIT_CONFLICT, "CONFLICT", f"{label}_unreadable", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(obj, dict):
        raise Stop(EXIT_CONFLICT, "CONFLICT", f"{label}_invalid", "")
    return obj


def _inspect_ledger(db_path: Path) -> dict:
    """Read-only occupancy check; never clears the scene or releases anything."""
    if _is_link(db_path):
        return {"status": "hold", "reason": "ledger_is_link_preserve", "detail": {"path": str(db_path)}}
    for suffix, label in (("-wal", "wal"), ("-shm", "shm"), ("-journal", "journal")):
        side = Path(str(db_path) + suffix)
        if side.exists() or _is_link(side):
            return {"status": "hold", "reason": f"ledger_{label}_remnant_preserve", "detail": {"sidecar": str(side)}}
    if not db_path.exists():
        return {"status": "absent", "reason": "ledger_absent", "detail": {}}
    if not db_path.is_file():
        return {"status": "hold", "reason": "ledger_not_regular_file_preserve", "detail": {"path": str(db_path)}}
    conn = None
    try:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        journal = str(conn.execute("PRAGMA main.journal_mode").fetchone()[0]).lower()
        if journal != "delete":
            return {"status": "hold", "reason": "ledger_journal_mode_not_delete_preserve", "detail": {"journal_mode": journal}}
        integrity = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        if integrity != ["ok"]:
            return {"status": "hold", "reason": "ledger_integrity_failed_preserve", "detail": {"integrity": [str(v) for v in integrity[:5]]}}
        # Fail-closed occupancy: every non-terminal action (PREPARED,
        # IN_FLIGHT, UNKNOWN or any unexpected state), every unresolved
        # reservation and every slot held by a non-terminal action counts.
        # Resource and budget names are never used to guess whether it is busy.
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
            "ORDER BY s.resource_id, s.slot_no")]
        action_total = int(conn.execute("SELECT COUNT(*) FROM action").fetchone()[0])
        state_rows = conn.execute("SELECT state, COUNT(*) AS n FROM action GROUP BY state ORDER BY state").fetchall()
        states = {str(row["state"]): int(row["n"]) for row in state_rows}
        slot_total = int(conn.execute("SELECT COUNT(*) FROM slot").fetchone()[0])
        open_reservations = int(conn.execute("SELECT COUNT(*) FROM reservations WHERE actual IS NULL").fetchone()[0])
        # B2: an unresolved reservation whose action row is missing never joins
        # to ``action``, so it is counted separately and always holds.
        orphan_open_rows = [dict(row) for row in conn.execute(
            "SELECT r.action_id,r.budget_id,r.cap FROM reservations r "
            "WHERE r.actual IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM action a WHERE a.action_id=r.action_id) "
            "ORDER BY r.budget_id, r.action_id")]
        fk_violations = [[str(v) for v in row] for row in conn.execute("PRAGMA foreign_key_check")]
        meta = conn.execute("SELECT db_id FROM meta WHERE singleton=1").fetchone()
        db_id = str(meta[0]) if meta is not None else None
    except sqlite3.Error as exc:
        return {"status": "hold", "reason": "ledger_read_error_preserve", "detail": {"error": f"{type(exc).__name__}: {exc}"}}
    finally:
        if conn is not None:
            conn.close()
    info = {
        "action_total": action_total,
        "states": states,
        "slot_total": slot_total,
        "open_reservations": open_reservations,
        "db_id": db_id,
    }
    if nonterminal or open_reservation_rows or held_slots or open_reservations > 0 or fk_violations:
        return {
            "status": "hold",
            "reason": "nonterminal_actions_or_open_occupancy_preserve",
            "detail": {
                "nonterminal_actions": nonterminal,
                "open_reservation_rows": open_reservation_rows,
                "orphan_open_reservations": orphan_open_rows,
                "foreign_key_violations": fk_violations[:20],
                "held_slots": held_slots,
                **info,
            },
        }
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(db_path) + suffix)
        if side.exists() or _is_link(side):
            return {"status": "hold", "reason": "ledger_sidecar_appeared_preserve", "detail": {"sidecar": str(side)}}
    return {"status": "ok", "reason": "ok", "detail": info}


def _load_runtime_backup(backup_dir: Path, manifest_path: Path) -> dict:
    manifest = _load_json_file(manifest_path, "runtime_backup_manifest")
    if (manifest.get("schema") != "orca-gate/runtime-backup/v1"
            or manifest.get("batch") != SUPPORTED_BATCH
            or not isinstance(manifest.get("existed"), bool)
            or not isinstance(manifest.get("files"), list)
            or manifest.get("file_count") != len(manifest.get("files", []))):
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_manifest_invalid", "")
    files: dict[str, bytes] = {}
    if _is_link(backup_dir) or (backup_dir.exists() and not backup_dir.is_dir()):
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_dir_invalid", str(backup_dir))
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or set(entry) != {"path", "bytes", "sha256"}:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_entry_invalid", repr(entry)[:120])
        rel = entry["path"]
        target = _validate_manifest_rel_path(backup_dir, rel, "runtime_backup_entry")
        if rel in files:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_entry_duplicate", rel)
        if _is_link(target) or not target.is_file():
            raise Stop(EXIT_VERIFY, "FAILED", "runtime_backup_file_missing", rel)
        data = target.read_bytes()
        if len(data) != entry["bytes"] or _sha256_bytes(data) != entry["sha256"]:
            raise Stop(EXIT_VERIFY, "FAILED", "runtime_backup_file_digest_mismatch", rel)
        files[rel] = data
    actual: set[str] = set()
    if backup_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(backup_dir, followlinks=False):
            for dname in dirnames:
                if _is_link(Path(dirpath) / dname):
                    raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_contains_link", str(Path(dirpath) / dname))
            for fname in filenames:
                child = Path(dirpath) / fname
                if _is_link(child):
                    raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_contains_link", str(child))
                actual.add(child.relative_to(backup_dir).as_posix())
    if actual != set(files) or (not manifest["existed"] and files):
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_file_set_mismatch", "")
    return {"existed": manifest["existed"], "files": files}


def _scan_runtime(runtime_dir: Path) -> tuple[dict[str, str], bool]:
    """Return {rel: sha256} for every file, and whether the dir itself exists."""
    if not runtime_dir.exists() and not _is_link(runtime_dir):
        return {}, False
    if _is_link(runtime_dir) or not runtime_dir.is_dir():
        raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_dir_invalid", str(runtime_dir))
    files: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(runtime_dir, followlinks=False):
        for dname in list(dirnames):
            child = Path(dirpath) / dname
            if dname in SKIPPED_DIRS:
                dirnames.remove(dname)
                continue
            if _is_link(child):
                raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_dir_link", str(child))
        for fname in filenames:
            child = Path(dirpath) / fname
            if _is_link(child) or not child.is_file():
                raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_file_invalid", str(child))
            if fname.endswith(".pyc"):
                raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_contains_cache", str(child))
            files[child.relative_to(runtime_dir).as_posix()] = _sha256_bytes(child.read_bytes())
    return files, True


def _classify_runtime(current: dict[str, str], old: dict[str, bytes], new_files: list[dict], new_bundle_sha: str) -> tuple[str, str]:
    """Return ('already_old'|'install_state', '') or ('conflict', rel) for external drift."""
    old_sha = {rel: _sha256_bytes(data) for rel, data in old.items()}
    new_sha = {entry["path"]: entry["sha256"] for entry in new_files}
    if not old:
        if not current:
            return "already_old", ""
    elif current == old_sha:
        return "already_old", ""
    for rel, sha in current.items():
        if rel == "bundle.json":
            allowed = {new_bundle_sha}
            if rel in old_sha:
                allowed.add(old_sha[rel])
            if sha not in allowed:
                return "conflict", rel
            continue
        allowed = set()
        if rel in old_sha:
            allowed.add(old_sha[rel])
        if rel in new_sha:
            allowed.add(new_sha[rel])
        if sha not in allowed:
            return "conflict", rel
    return "install_state", ""


def _restore_runtime(root: Path, runtime_dir: Path, old: dict[str, bytes], new_files: list[dict]) -> str:
    new_rels = {entry["path"] for entry in new_files} | {"bundle.json"}
    changed = 0
    _check_chain(root, runtime_dir, "runtime_dir")
    for rel, data in old.items():
        dst = runtime_dir / rel
        _check_chain(root, dst, "runtime_file")
        if _is_link(dst.parent):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_path_component_is_link", str(dst.parent))
        if not dst.parent.is_dir():
            dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_file() and not _is_link(dst) and dst.read_bytes() == data:
            continue
        _atomic_write(dst, data)
        changed += 1
    for rel in sorted(new_rels - set(old)):
        dst = runtime_dir / rel
        _check_chain(root, dst, "runtime_file")
        if dst.exists():
            if _is_link(dst) or not dst.is_file():
                raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_file_invalid", str(dst))
            dst.unlink()
            changed += 1
    for name in ("gate", "contracts"):
        d = runtime_dir / name
        if d.is_dir() and not _is_link(d):
            for dirpath, _dirnames, _filenames in os.walk(d, topdown=False):
                p = Path(dirpath)
                _check_chain(root, p, "runtime_dir")
                try:
                    if not any(p.iterdir()):
                        p.rmdir()
                except OSError:
                    pass
    if not old:
        if runtime_dir.is_dir() and not _is_link(runtime_dir):
            _check_chain(root, runtime_dir, "runtime_dir")
            try:
                if not any(runtime_dir.iterdir()):
                    runtime_dir.rmdir()
            except OSError:
                pass
        return "removed" if changed else "absent"
    return "restored" if changed else "unchanged"


def _hash_file_or_none(path: Path) -> str | None:
    try:
        if path.is_file() and not _is_link(path):
            return _sha256_file(path)
    except OSError:
        pass
    return None


def _shadow_log_count(state_dir: Path) -> int:
    shadow = state_dir / "shadow"
    if not shadow.is_dir() or _is_link(shadow):
        return 0
    return sum(1 for p in shadow.iterdir() if p.is_file() and not _is_link(p))


def _preserved(root: Path, state_dir: Path, rb_dir: Path, db_path: Path, manifest_path: Path, runtime_backup_json: Path) -> dict:
    return {
        "ledger_present": db_path.is_file() and not _is_link(db_path),
        "ledger_sha256": _hash_file_or_none(db_path),
        "shadow_log_files": _shadow_log_count(state_dir),
        "rollback_dir_present": rb_dir.is_dir() and not _is_link(rb_dir),
        "manifest_present": manifest_path.is_file() and not _is_link(manifest_path),
        "runtime_backup_present": runtime_backup_json.is_file() and not _is_link(runtime_backup_json),
        "root": str(root),
    }


def _emit(result: dict, code: int) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return int(code)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="orca_gate_v1 v2.0.0-rc.1 one-key rollback (requires --root and --source)")
    parser.add_argument("--batch", default=SUPPORTED_BATCH)
    parser.add_argument("--root", required=True)
    parser.add_argument("--source", required=True)
    args = parser.parse_args(argv)

    result: dict = {
        "schema": "orca-gate/control-result/v1",
        "command": "rollback",
        "batch": args.batch,
        "status": "FAILED",
        "code": 1,
        "reason": "not_started",
        "detail": "",
        "root": None,
        "source": None,
        "state_dir": None,
        "rollback_dir": None,
        "steps_path": None,
        "noop": None,
        "switch": None,
        "ledger": None,
        "runtime": None,
        "preserved": None,
        "production_enabled": False,
        "external_effects": 0,
    }

    lock_path: Path | None = None
    lock_nonce: str | None = None
    lock_acquired = False
    may_log = False
    steps_path: Path | None = None
    code = EXIT_VERIFY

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

        state_dir = root / "state" / "orca_gate_v1"
        rb_dir = state_dir / "rollback" / SUPPORTED_BATCH
        enabled_path = state_dir / "enabled.json"
        lock_path = state_dir / "maintenance.lock"
        db_path = state_dir / "gate.sqlite3"
        runtime_dir = root / "tools" / "orca_gate_v1"
        runtime_backup_dir = rb_dir / "runtime.before"
        runtime_backup_json = rb_dir / "runtime-before.json"
        manifest_path = rb_dir / "manifest.json"
        prev_path = rb_dir / "previous-switch.json"
        steps_path = rb_dir / "steps.jsonl"
        result.update(root=str(root), source=str(source), state_dir=str(state_dir),
                      rollback_dir=str(rb_dir), steps_path=str(steps_path))

        # Reject intermediate symlink/junction components before the lock, the
        # material reads and every later write or delete: checking only the
        # leaf would let <root>/tools or <root>/state escape the root.
        for label, target in (
            ("state_dir", state_dir),
            ("rollback_dir", rb_dir),
            ("switch", enabled_path),
            ("lock", lock_path),
            ("ledger", db_path),
            ("runtime_dir", runtime_dir),
            ("runtime_backup_dir", runtime_backup_dir),
            ("runtime_backup_manifest", runtime_backup_json),
            ("manifest", manifest_path),
            ("previous_switch", prev_path),
            ("steps", steps_path),
        ):
            _check_chain(root, target, label)

        # --- exclusive maintenance lock --------------------------------------
        if _is_link(state_dir) or not state_dir.is_dir():
            raise Stop(EXIT_CONFLICT, "CONFLICT", "state_dir_missing", str(state_dir))
        lock_nonce = secrets.token_hex(16)
        _check_chain(root, lock_path, "lock")
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError as exc:
            raise Stop(EXIT_LOCK, "HOLD", "maintenance_lock_held", str(lock_path)) from exc
        with os.fdopen(fd, "wb") as fh:
            fh.write(json.dumps({
                "schema": "orca-gate/maintenance-lock/v1",
                "action": "rollback",
                "batch": SUPPORTED_BATCH,
                "pid": os.getpid(),
                "nonce": lock_nonce,
                "started_at": _now(),
            }).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        lock_acquired = True
        may_log = True

        if _is_link(rb_dir) or not rb_dir.is_dir():
            raise Stop(EXIT_CONFLICT, "CONFLICT", "rollback_material_missing", str(rb_dir))
        if _is_link(steps_path):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "steps_is_link", str(steps_path))

        # --- load and validate rollback material -----------------------------
        manifest = _load_json_file(manifest_path, "manifest")
        prev = _load_json_file(prev_path, "previous_switch")
        backup = _load_runtime_backup(runtime_backup_dir, runtime_backup_json)
        if manifest.get("schema") != "orca-gate/rollback-manifest/v1" or manifest.get("batch") != SUPPORTED_BATCH:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "manifest_schema_or_batch_mismatch", "")
        if _norm(manifest.get("root")) != _norm(root):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "manifest_root_mismatch", f"manifest={manifest.get('root')} actual={root}")
        source_meta = manifest.get("source") or {}
        if source_meta.get("batch") != SUPPORTED_BATCH or not isinstance(source_meta.get("file_count"), int):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "manifest_source_mismatch", "")
        runtime_meta = manifest.get("runtime") or {}
        new_files = runtime_meta.get("files")
        if not isinstance(new_files, list):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "manifest_runtime_invalid", "")
        # Every manifest-provided relative path must stay inside the runtime
        # package; a violation stops with exit 5 before anything is deleted.
        for entry in new_files:
            if not isinstance(entry, dict) or set(entry) != {"path", "bytes", "sha256"}:
                raise Stop(EXIT_CONFLICT, "CONFLICT", "manifest_runtime_entry_invalid", repr(entry)[:120])
            _validate_manifest_rel_path(runtime_dir, entry["path"], "manifest_runtime_entry")
        if runtime_meta.get("file_count") != len(new_files):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "manifest_runtime_invalid", "")
        new_bundle_sha = runtime_meta.get("bundle_json_sha256")
        if not isinstance(new_bundle_sha, str) or len(new_bundle_sha) != 64:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "manifest_runtime_bundle_invalid", "")
        if (prev.get("schema") != "orca-gate/day1-previous-switch/v1"
                or prev.get("batch") != SUPPORTED_BATCH
                or not isinstance(prev.get("existed"), bool)):
            raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_switch_invalid", "")
        if prev.get("existed") is True:
            if not isinstance(prev.get("content"), str) or _sha256_bytes(prev["content"].encode("utf-8")) != prev.get("sha256"):
                raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_switch_digest_mismatch", "")
        elif prev.get("content") is not None or prev.get("sha256") is not None:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "previous_switch_invalid_existed", "")

        old_files: dict[str, bytes] = backup["files"]
        if not backup["existed"] and old_files:
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_backup_marker_invalid", "")

        # --- current runtime classification ----------------------------------
        current, runtime_dir_exists = _scan_runtime(runtime_dir)
        state, conflict_rel = _classify_runtime(current, old_files, new_files, new_bundle_sha)
        result["runtime"] = {
            "dir": str(runtime_dir),
            "dir_exists": runtime_dir_exists,
            "file_count_before": len(current),
            "state_before": state,
            "restore_action": None,
            "file_count_after": None,
        }

        # --- switch target ----------------------------------------------------
        switch_target: bytes | None = prev["content"].encode("utf-8") if prev.get("existed") is True else None
        switch_current_ok = (
            (enabled_path.is_file() and not _is_link(enabled_path) and enabled_path.read_bytes() == switch_target)
            if switch_target is not None
            else not (enabled_path.exists() or _is_link(enabled_path))
        )
        already_rolled_back = state == "already_old" and switch_current_ok

        # --- ledger occupation checks (read only, never clear) ----------------
        # Inspected before the switch is disabled and before the
        # already_rolled_back shortcut: any non-terminal action, open
        # reservation or held slot stops at once with exit 4, keeping the
        # occupancy, the evidence and the switch bytes untouched.
        ledger = _inspect_ledger(db_path)
        result["ledger"] = ledger
        if ledger["status"] == "hold":
            _log_step(root, steps_path, "rollback-hold", "hold", reason=ledger["reason"],
                      ledger=ledger["detail"], switch_disabled="not_needed")
            raise Stop(EXIT_HOLD, "HOLD", ledger["reason"], json.dumps(ledger["detail"], ensure_ascii=False)[:1500])

        if already_rolled_back:
            result["switch"] = {
                "path": str(enabled_path),
                "disable_action": "not_needed",
                "restore_action": "none",
                "exists_after": enabled_path.exists(),
                "enabled_after": None if switch_target is None else bool(json.loads(prev["content"]).get("enabled")),
            }
            result["noop"] = True
            result["preserved"] = _preserved(root, state_dir, rb_dir, db_path, manifest_path, runtime_backup_json)
            if lock_acquired and lock_path is not None:
                lock_acquired = False
                try:
                    _check_chain(root, lock_path, "lock")
                    lock_path.unlink()
                except FileNotFoundError:
                    pass
            result.update(status="OK", code=0, reason="OK", detail="noop_already_rolled_back")
            return _emit(result, 0)

        # --- immediately disable the switch ----------------------------------
        _check_chain(root, enabled_path, "switch")
        disable_action = "absent"
        if enabled_path.exists() or _is_link(enabled_path):
            if _is_link(enabled_path) or not enabled_path.is_file():
                raise Stop(EXIT_CONFLICT, "CONFLICT", "switch_not_regular_file", str(enabled_path))
            try:
                sw_obj = json.loads(enabled_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                sw_obj = None
            already_disabled = (isinstance(sw_obj, dict) and sw_obj.get("enabled") is False
                                and sw_obj.get("production_enabled") is False)
            if already_disabled:
                disable_action = "already_disabled"
            else:
                disabled = {
                    "schema": "orca-gate/day1-switch/v1",
                    "batch": SUPPORTED_BATCH,
                    "enabled": False,
                    "mode": "shadow",
                    "production_enabled": False,
                    "disabled_by": "rollback",
                    "disabled_at": _now(),
                    "bundle_sha256": sw_obj.get("bundle_sha256") if isinstance(sw_obj, dict) else None,
                }
                _atomic_write(enabled_path, (json.dumps(disabled, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
                rb_sw = json.loads(enabled_path.read_text(encoding="utf-8"))
                if rb_sw.get("enabled") is not False:
                    raise Stop(EXIT_VERIFY, "FAILED", "switch_disable_readback_failed", str(enabled_path))
                disable_action = "disabled"
                _log_step(root, steps_path, "disable-switch", "done", enabled=False)
        result["switch"] = {
            "path": str(enabled_path),
            "disable_action": disable_action,
            "restore_action": None,
            "exists_after": None,
            "enabled_after": False,
        }

        # --- runtime third-party drift stops here (switch already disabled) ---
        if state == "conflict":
            _log_step(root, steps_path, "rollback-conflict", "conflict",
                      reason="runtime_external_change_conflict", detail=conflict_rel, switch_disabled=disable_action)
            raise Stop(EXIT_CONFLICT, "CONFLICT", "runtime_external_change_conflict", conflict_rel)

        _log_step(root, steps_path, "rollback-start", "start", runtime_state_before=state,
                  runtime_files_before=len(current), switch_restore_needed=not switch_current_ok,
                  ledger_status=ledger["status"])

        # --- restore runtime, then the switch ---------------------------------
        runtime_action = _restore_runtime(root, runtime_dir, old_files, new_files)
        after, _after_exists = _scan_runtime(runtime_dir)
        old_sha = {rel: _sha256_bytes(data) for rel, data in old_files.items()}
        if after != old_sha:
            raise Stop(EXIT_VERIFY, "FAILED", "runtime_restore_readback_mismatch",
                       f"missing={sorted(set(old_sha) - set(after))} extra={sorted(set(after) - set(old_sha))}")
        result["runtime"].update(restore_action=runtime_action, file_count_after=len(after))
        _log_step(root, steps_path, "restore-runtime", "done", action=runtime_action, files=len(after),
                  old_existed=backup["existed"])

        _check_chain(root, enabled_path, "switch")
        if switch_target is not None:
            if enabled_path.is_file() and not _is_link(enabled_path) and enabled_path.read_bytes() == switch_target:
                switch_action = "already_original"
            else:
                _atomic_write(enabled_path, switch_target)
                if _sha256_file(enabled_path) != prev.get("sha256"):
                    raise Stop(EXIT_VERIFY, "FAILED", "switch_restore_readback_failed", str(enabled_path))
                switch_action = "restored_previous"
        else:
            if enabled_path.exists():
                if _is_link(enabled_path):
                    raise Stop(EXIT_VERIFY, "FAILED", "switch_is_link", str(enabled_path))
                enabled_path.unlink()
            if enabled_path.exists() or _is_link(enabled_path):
                raise Stop(EXIT_VERIFY, "FAILED", "switch_remove_readback_failed", str(enabled_path))
            switch_action = "removed_original_absent"
        _log_step(root, steps_path, "restore-switch", "done", action=switch_action, previous_existed=prev.get("existed"))

        enabled_after = None
        if enabled_path.exists() and not _is_link(enabled_path):
            enabled_after = json.loads(enabled_path.read_text(encoding="utf-8")).get("enabled") is True
        result["switch"].update(restore_action=switch_action, exists_after=enabled_path.exists(), enabled_after=enabled_after)
        if switch_target is not None and enabled_path.read_bytes() != switch_target:
            raise Stop(EXIT_VERIFY, "FAILED", "switch_final_readback_mismatch", str(enabled_path))
        if switch_target is None and (enabled_path.exists() or _is_link(enabled_path)):
            raise Stop(EXIT_VERIFY, "FAILED", "switch_still_present_after_rollback", str(enabled_path))

        result["preserved"] = _preserved(root, state_dir, rb_dir, db_path, manifest_path, runtime_backup_json)
        _log_step(root, steps_path, "rollback-complete", "done", runtime_action=runtime_action,
                  switch_action=switch_action, ledger_status=ledger["status"])
        result["noop"] = False
        result.update(status="OK", code=0, reason="OK", detail="")
        code = 0
    except Stop as exc:
        result.update(status=exc.status, code=exc.code, reason=exc.reason, detail=exc.detail)
        code = exc.code
        if may_log and exc.status in ("CONFLICT", "HOLD", "FAILED") and steps_path is not None and steps_path.parent.is_dir():
            try:
                _log_step(root, steps_path, "rollback-stop", exc.status.lower(), code=exc.code,
                          reason=exc.reason, detail=exc.detail[:500])
            except (OSError, Stop):
                pass
    except Exception as exc:  # noqa: BLE001
        result.update(status="FAILED", code=EXIT_VERIFY, reason="unexpected_error", detail=f"{type(exc).__name__}: {exc}")
        code = EXIT_VERIFY
        if may_log and steps_path is not None and steps_path.parent.is_dir():
            try:
                _log_step(root, steps_path, "rollback-stop", "failed", code=code,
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
                    current_lock = json.loads(lock_path.read_text(encoding="utf-8"))
                    if current_lock.get("nonce") == lock_nonce:
                        lock_path.unlink()
                except Exception:  # noqa: BLE001
                    try:
                        lock_path.unlink()
                    except OSError:
                        pass
    return _emit(result, code)


if __name__ == "__main__":
    raise SystemExit(main())