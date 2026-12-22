"""Offline install -> day1 -> rollback -> idempotent rollback drill.

Every temporary root is created under the system temp directory and removed by
the owning test. The drill never touches the network, a real gateway or a
private handbook, and it keeps the ledger, shadow logs and rollback material.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]
CONTROL = SOURCE / "control"
INSTALL = CONTROL / "install.py"
ROLLBACK = CONTROL / "rollback.py"
RUNTIME_FILES = (
    [f"gate/{name}" for name in (
        "__init__.py", "adapter.py", "authorization.py", "bootstrap.py", "cli.py",
        "evidence.py", "fixture_target.py", "orca_native.py", "reporting.py", "scope.py",
        "sessions.py", "store.py", "transitions.py", "types.py", "validation.py",
        "schema.sql", "launcher.py", "http_target.py", "hwm.py", "orca_probe.py",
        "git_collector.py", "gateway_drill.py")]
    + [f"contracts/{name}" for name in (
        "cli.schema.json", "evidence.schema.json", "manifest.schema.json",
        "policy.json", "env.lock.json", "interfaces.md")]
    + ["DAY1.md", "day1.py"]
)


def _remove_readonly(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ControlDrillTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="orca-gate-control-"))
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if sys.version_info >= (3, 12):
            shutil.rmtree(self.root, onexc=_remove_readonly)
        else:  # pragma: no cover - Python 3.12 is required by the runtime
            shutil.rmtree(self.root, onerror=_remove_readonly)

    def run_script(self, script, *args, root=None):
        argv = [sys.executable, "-B", str(script)]
        if root is not None:
            argv += ["--root", str(root)]
        argv += list(args)
        proc = subprocess.run(argv, capture_output=True, text=True,
                              cwd=str(SOURCE), timeout=180)
        output = None
        for line in reversed((proc.stdout or "").strip().splitlines()):
            try:
                output = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
        return proc.returncode, output, proc

    def install(self, root):
        return self.run_script(INSTALL, "--source", str(SOURCE), root=root)

    def rollback(self, root):
        return self.run_script(ROLLBACK, "--source", str(SOURCE), root=root)

    def day1(self, root, command, *extra):
        runtime = root / "tools" / "orca_gate_v1"
        return self.run_script(runtime / "day1.py", command, *extra, root=root)

    # ------------------------------------------------------------------ chain
    def test_full_chain_install_day1_rollback_and_idempotent_rollback(self):
        code, out, proc = self.install(self.root)
        self.assertEqual(code, 0, (out, proc.stderr))
        self.assertEqual(out["status"], "OK")
        self.assertEqual(out["production_enabled"], False)
        self.assertEqual(out["ledger"]["status"], "created")
        runtime = self.root / "tools" / "orca_gate_v1"
        self.assertEqual(sorted(p.relative_to(runtime).as_posix()
                                for p in runtime.rglob("*") if p.is_file()),
                         sorted(list(RUNTIME_FILES) + ["bundle.json"]))

        code, out, proc = self.day1(self.root, "preflight")
        self.assertEqual((code, out["status"], out["phase"]), (0, "OK", "normal"), (out, proc.stderr))
        code, out, _ = self.day1(self.root, "self-check")
        self.assertEqual((code, out["status"]), (0, "OK"))
        code, out, _ = self.day1(self.root, "shadow")
        self.assertEqual((code, out["status"], out["external_effects"]), (0, "OK", 0))
        shadow_logs = list((self.root / "state" / "orca_gate_v1" / "shadow").glob("*.jsonl"))
        self.assertEqual(len(shadow_logs), 1)

        ledger = self.root / "state" / "orca_gate_v1" / "gate.sqlite3"
        ledger_sha = _sha256(ledger)
        code, out, proc = self.rollback(self.root)
        self.assertEqual(code, 0, (out, proc.stderr))
        self.assertEqual(out["status"], "OK")
        self.assertFalse(out["noop"])
        self.assertFalse((self.root / "tools" / "orca_gate_v1").exists())
        self.assertEqual(_sha256(ledger), ledger_sha)
        self.assertEqual(len(list((self.root / "state" / "orca_gate_v1" / "shadow").glob("*.jsonl"))), 1)
        self.assertTrue((self.root / "state" / "orca_gate_v1" / "rollback" / "v2.0.0-rc.1" / "manifest.json").is_file())

        code, out, proc = self.rollback(self.root)
        self.assertEqual(code, 0, (out, proc.stderr))
        self.assertTrue(out["noop"])
        self.assertEqual(out["reason"], "OK")
        self.assertEqual(_sha256(ledger), ledger_sha)

    def test_second_install_is_idempotent_and_keeps_switch(self):
        code, first, _ = self.install(self.root)
        self.assertEqual(code, 0, first)
        runtime = self.root / "tools" / "orca_gate_v1"
        before = {p.relative_to(runtime).as_posix(): _sha256(p)
                  for p in runtime.rglob("*") if p.is_file()}
        code, second, proc = self.install(self.root)
        self.assertEqual(code, 0, (second, proc.stderr))
        self.assertEqual(second["switch"]["action"], "kept")
        self.assertEqual(second["runtime"]["copied"], 0)
        self.assertEqual(second["runtime"]["updated"], 0)
        self.assertEqual(second["runtime"]["skipped"], len(RUNTIME_FILES))
        after = {p.relative_to(runtime).as_posix(): _sha256(p)
                 for p in runtime.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_rollback_restores_the_pre_upgrade_runtime_bytes(self):
        runtime = self.root / "tools" / "orca_gate_v1"
        for rel in RUNTIME_FILES + ["bundle.json"]:
            target = runtime / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / rel, target)
        old_init = b'"""pre-upgrade runtime"\n'
        (runtime / "gate" / "__init__.py").write_bytes(old_init)
        code, out, proc = self.install(self.root)
        self.assertEqual(code, 0, (out, proc.stderr))
        self.assertTrue(out["backup"]["runtime_before_existed"])
        self.assertNotEqual((runtime / "gate" / "__init__.py").read_bytes(), old_init)
        code, out, proc = self.rollback(self.root)
        self.assertEqual(code, 0, (out, proc.stderr))
        self.assertEqual((runtime / "gate" / "__init__.py").read_bytes(), old_init)
        self.assertEqual(out["runtime"]["restore_action"], "restored")

    def test_install_checks_ledger_occupancy_before_any_runtime_write(self):
        state = self.root / "state" / "orca_gate_v1"
        state.mkdir(parents=True)
        db = state / "gate.sqlite3"
        conn = sqlite3.connect(db, isolation_level=None)
        try:
            conn.execute("CREATE TABLE unrelated(value TEXT)")
            conn.execute("INSERT INTO unrelated VALUES('x')")
        finally:
            conn.close()
        code, out, proc = self.install(self.root)
        self.assertEqual(code, 4, (out, proc.stderr))
        self.assertEqual(out["status"], "HOLD")
        self.assertEqual(out["reason"], "ledger_read_error_preserve")
        self.assertFalse((self.root / "tools" / "orca_gate_v1").exists())
        self.assertTrue(db.is_file())

    def test_rollback_refuses_manifest_path_escape(self):
        code, out, proc = self.install(self.root)
        self.assertEqual(code, 0, (out, proc.stderr))
        manifest_path = self.root / "state" / "orca_gate_v1" / "rollback" / "v2.0.0-rc.1" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["runtime"]["files"][0]["path"] = "../escape.py"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        escape_target = self.root / "tools" / "escape.py"
        code, out, proc = self.rollback(self.root)
        self.assertEqual(code, 5, (out, proc.stderr))
        self.assertEqual(out["status"], "FAILED")
        self.assertIn("path_invalid", out["reason"])
        self.assertFalse(escape_target.exists())
        self.assertTrue((self.root / "tools" / "orca_gate_v1").is_dir())


if __name__ == "__main__":
    unittest.main()