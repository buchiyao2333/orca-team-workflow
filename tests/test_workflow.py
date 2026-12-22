import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import doctor
import init_workspace
from layout import ENTRIES, TEMPLATES


def run(*args, cwd=ROOT):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120,
                          env=dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1"))


def snapshot(root):
    return {item.relative_to(root).as_posix(): (
        "directory" if item.is_dir() else sha256(item.read_bytes()).hexdigest()
    ) for item in root.rglob("*")} if root.exists() else {}


def copy_public(root):
    for name in TEMPLATES:
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, path)


class Workspaces(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="workflow-r1-")
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.target = self.base / "含空格 目标"

    def command(self, *mode, target=None):
        result = run(sys.executable, str(ROOT / "scripts/init_workspace.py"), "--target",
                     str(target or self.target), "--format", "json", *mode, cwd=self.base)
        return result.returncode, json.loads(result.stdout)

    def test_preview_and_roundtrip(self):
        before_parent = snapshot(self.base)
        self.assertEqual(self.command()[0], 0)
        self.assertEqual(self.command("--preview")[0], 0)
        self.assertFalse(self.target.exists())
        self.assertEqual(snapshot(self.base), before_parent)
        self.target.mkdir()
        sentinel = self.target / "keep.txt"
        sentinel.write_text("fixture", encoding="utf-8")
        before = snapshot(self.target)
        self.assertEqual(self.command("--preview")[0], 0)
        self.assertEqual(snapshot(self.target), before)
        code, result = self.command("--apply")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["mode"], "apply")
        self.assertRegex(result["run_id"], r"^[0-9a-f]{32}$")
        applied = snapshot(self.target)
        journals = list((self.target / ".orca-workflow").glob("run-*.json"))
        self.assertEqual(len(journals), 1)
        code, again = self.command("--apply")
        self.assertEqual((code, again["run_id"]), (0, None))
        self.assertTrue(all(row["action"] == "unchanged" for row in again["files"]))
        self.assertEqual(snapshot(self.target), applied)
        self.assertEqual(len(list((self.target / ".orca-workflow").glob("run-*.json"))), 1)
        self.assertEqual(self.command("--restore", result["run_id"])[0], 0)
        restored = snapshot(self.target)
        self.assertEqual(self.command("--restore", result["run_id"])[0], 0)
        self.assertEqual(snapshot(self.target), restored)
        self.assertEqual({k: v for k, v in snapshot(self.target).items()
                          if not k.startswith(".orca-workflow")}, before)

    def test_conflict_and_no_partial_writes(self):
        self.target.mkdir()
        (self.target / "LICENSE").write_bytes(b"owner file")
        previous = snapshot(self.target)
        self.assertEqual(self.command("--apply")[0], 3)
        self.assertEqual(snapshot(self.target), previous)
        self.assertFalse((self.target / ".orca-workflow").exists())
        (self.target / "LICENSE").unlink()
        code, result = self.command("--apply")
        self.assertEqual(code, 0)
        (self.target / "README.md").write_bytes(b"changed")
        applied = snapshot(self.target)
        self.assertEqual(self.command("--apply")[0], 3)
        self.assertEqual(snapshot(self.target), applied)
        self.assertEqual(self.command("--restore", result["run_id"])[0], 3)
        self.assertEqual(snapshot(self.target), applied)
        self.assertEqual((self.target / "README.md").read_bytes(), b"changed")
        self.assertEqual((self.target / "LICENSE").read_bytes(), (ROOT / "LICENSE").read_bytes())
        (self.target / "README.md").write_bytes((ROOT / "README.md").read_bytes())
        self.assertEqual(self.command("--restore", result["run_id"])[0], 0)
        self.assertFalse((self.target / "README.md").exists())

    def test_relative_parent_target_and_scope(self):
        parent = self.base / "工作 目录"
        parent.mkdir()
        result = run(sys.executable, str(ROOT / "scripts/init_workspace.py"),
                     "--target", "../相对 目标", "--apply", "--format", "json", cwd=parent)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        body = json.loads(result.stdout)
        self.assertEqual(Path(body["target"]), self.base / "相对 目标")
        self.assertTrue((self.base / "相对 目标" / "README.md").is_file())
        self.assertEqual(run("powershell", "-NoProfile", "-Command", "exit 1").returncode, 1)
        self.assertNotEqual(run(sys.executable, str(ROOT / "scripts/init_workspace.py"),
                                "--target", str(ROOT / "inside"), cwd=self.base).returncode, 0)

    def test_invalid_paths_and_link(self):
        for target in (ROOT, ROOT.parent, self.base / "missing" / "child", str(self.base / "inner") + "/../escape"):
            self.assertEqual(self.command(target=target)[0], 2)
        if os.name == "nt":
            for target in (self.base / "NUL", "relative:stream"):
                self.assertEqual(self.command(target=target)[0], 2)
        self.target.mkdir()
        link = self.target / "docs"
        if os.name == "nt":
            created = run("cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(self.base))
            self.addCleanup(lambda: link.rmdir() if link.exists() else None)
            self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        else:
            link.symlink_to(self.base, target_is_directory=True)
        self.assertEqual(self.command("--apply")[0], 2)
        self.assertFalse((self.target / ".orca-workflow").exists())

    def test_interruption_and_recovery(self):
        real = init_workspace.replace

        def interrupted(path, data):
            real(path, data)
            if path.name == "README.en.md":
                raise SystemExit(9)

        args = argparse.Namespace(target=str(self.target), restore=None, apply=True)
        report = {"files": [], "issues": []}
        with patch.object(init_workspace, "replace", side_effect=interrupted):
            with self.assertRaises(SystemExit):
                init_workspace.execute(args, report)
        self.assertTrue((self.target / "README.md").is_file())
        self.assertEqual(self.command()[0], 3)
        self.assertEqual(self.command("--apply")[0], 3)
        self.assertEqual(self.command("--restore", report["run_id"])[0], 0)
        self.assertFalse((self.target / "README.md").exists())
        self.assertFalse((self.target / "README.en.md").exists())
        self.assertEqual(self.command("--restore", report["run_id"])[0], 0)

    def test_io_failure_rolls_back(self):
        real = init_workspace.replace

        def failing(path, data):
            if path.name == "README.en.md":
                raise OSError("synthetic_io_failure")
            real(path, data)

        args = argparse.Namespace(target=str(self.target), restore=None, apply=True)
        report = {"files": [], "issues": []}
        with patch.object(init_workspace, "replace", side_effect=failing):
            with self.assertRaises(OSError):
                init_workspace.execute(args, report)
        self.assertIn("rolled_back", report["issues"])
        self.assertIn("recovery: --restore " + report["run_id"], report["issues"])
        self.assertNotIn("recovery: --restore None", report["issues"])
        self.assertTrue(any("recovery: --restore " in item for item in report["issues"]))
        self.assertEqual(self.command("--restore", report["run_id"])[0], 0)
        self.assertFalse((self.target / "README.md").exists())

    def test_backup_restore_of_updated_bytes(self):
        source = self.base / "发布 源"
        copy_public(source)
        target = self.base / "更新 目标"
        script = str(source / "scripts/init_workspace.py")

        def call(*args):
            result = run(sys.executable, script, "--target", str(target), "--format", "json", *args,
                         cwd=self.base)
            return result.returncode, json.loads(result.stdout)

        code, first = call("--apply")
        self.assertEqual(code, 0, first)
        self.assertEqual((target / "README.md").read_bytes(), (ROOT / "README.md").read_bytes())
        updated = (ROOT / "README.md").read_bytes() + b"\nupdate-fixture\n"
        (source / "README.md").write_bytes(updated)
        code, preview = call("--preview")
        self.assertEqual(code, 0)
        self.assertIn({"path": "README.md", "action": "update"}, preview["files"])
        code, second = call("--apply")
        self.assertEqual(code, 0, second)
        self.assertEqual((target / "README.md").read_bytes(), updated)
        newer = snapshot(target)
        self.assertEqual(call("--restore", first["run_id"])[0], 3)
        self.assertEqual(snapshot(target), newer)
        self.assertEqual(call("--restore", second["run_id"])[0], 0)
        self.assertEqual((target / "README.md").read_bytes(), (ROOT / "README.md").read_bytes())
        restored = snapshot(target)
        self.assertEqual(call("--restore", second["run_id"])[0], 0)
        self.assertEqual(snapshot(target), restored)
        self.assertEqual(call("--restore", first["run_id"])[0], 0)
        self.assertFalse((target / "README.md").exists())

    def test_shells_unicode_and_spaces(self):
        shells = []
        if os.name == "nt":
            pwsh = shutil.which("pwsh")
            self.assertIsNotNone(pwsh, "PowerShell 7 (pwsh) is required for the shell test")
            shells.append(("pwsh", [pwsh, "-NoProfile", "-File", str(ROOT / "init.ps1")]))
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        shells.append(("bash", [bash, str(ROOT / "init.sh").replace("\\", "/")]))
        for label, command in shells:
            with self.subTest(shell=label):
                target = self.base / f"含 空格 {label} 目标"
                raw = str(target).replace("\\", "/")
                preview = run(*command, "--target", raw, "--preview", "--format", "json", cwd=self.base)
                self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
                self.assertEqual(Path(json.loads(preview.stdout)["target"]), target)
                self.assertFalse(target.exists())
                applied = run(*command, "--target", raw, "--apply", "--format", "json", cwd=self.base)
                self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
                body = json.loads(applied.stdout)
                self.assertEqual(body["mode"], "apply")
                self.assertRegex(body["run_id"], r"^[0-9a-f]{32}$")
                self.assertTrue((target / "README.md").is_file())
                again = run(*command, "--target", raw, "--apply", "--format", "json", cwd=self.base)
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                self.assertIsNone(json.loads(again.stdout)["run_id"])
                restored = run(*command, "--target", raw, "--restore", body["run_id"],
                               "--format", "json", cwd=self.base)
                self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
                self.assertFalse((target / "README.md").exists())


class Doctor(unittest.TestCase):
    def test_clean_cli_and_audit(self):
        self.assertEqual(doctor.audit(ROOT, None), ([], 0))
        result = run(sys.executable, "scripts/doctor.py", "--root", ".", "--format", "json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        body = json.loads(result.stdout)
        self.assertEqual(body["findings"], [])
        self.assertEqual(body["summary"], {"errors": 0, "exit_code": 0})

    def test_fault_matrix_and_redaction(self):
        with tempfile.TemporaryDirectory(prefix="workflow-doctor-") as directory:
            root = Path(directory)
            copy_public(root)
            fixture = root / "README.md"
            clean = fixture.read_text(encoding="utf-8")
            secret = "gh" + "p_" + "SyntheticValueForRedactionOnly"
            plain = "synthetic-plain-value-123"
            private_key = "-----BEGIN " + "PRIVATE KEY-----"
            credential_url = "https://" + "user" + ":" + "pass" + "@" + "example.invalid"
            tests = [
                ("line_budget", "\n" * (doctor.BUDGETS["README.md"] + 1)),
                ("dead_link", "\n[X](absent.md)\n"),
                ("bad_anchor", "\n[X](README.en.md#absent)\n"),
                ("placeholder", "\nTODO" + "_REQUIRED\n"),
                ("token_shape", "\n" + secret + "\n"),
                ("link_outside_or_unsafe", "\n[X](../outside.md)\n"),
                ("private_key", "\n" + private_key + "\n"),
                ("credential_url", "\n" + credential_url + "\n"),
                ("plaintext_secret", "\n" + "pass" + "word: " + plain + "\n"),
            ]
            for check, addition in tests:
                with self.subTest(check=check):
                    fixture.write_text(clean + addition, encoding="utf-8")
                    result = run(sys.executable, "scripts/doctor.py", "--root", str(root), "--format", "json")
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    ids = [row["check_id"] for row in json.loads(result.stdout)["findings"]]
                    self.assertIn(check, ids)
                    for value in (secret, plain, private_key, credential_url):
                        self.assertNotIn(value, result.stdout)
            fixture.write_text(clean, encoding="utf-8")

            code_fixture = root / "tests/test_workflow.py"
            original_code = code_fixture.read_text(encoding="utf-8")
            safe_code = "\n".join([
                "sec" + 'ret = "gh" + "p_" + "SyntheticValueForRedactionOnly"',
                "to" + 'ken = os.environ.get("SYNTHETIC_TOKEN")',
                "api_" + "key = settings.api_key",
                "pass" + 'word = ""',
                "access_" + "token: null",
                "to" + "ken = get_token()",
                "pass" + "word = os.environ['SYNTHETIC_PASSWORD']",
            ]) + "\n"
            code_fixture.write_text(original_code + "\n" + safe_code, encoding="utf-8")
            result = run(sys.executable, "scripts/doctor.py", "--root", str(root), "--format", "json")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["findings"], [])
            code_fixture.write_text(original_code, encoding="utf-8")

            default_model = (root / "config/models.example.json").read_bytes()
            override = root / "models.local.json"
            bad_overrides = [
                {"schema_version": 1, "roles": {"developer": {"effort": "invalid"}}},
                {"schema_version": 1, "roles": {"developer": {"channel_id": "paid_demo"}}},
                {"schema_version": 1, "roles": {"developer": {"unknown": 1}}},
                {"schema_version": 1, "roles": {"unknown_role": {"effort": "low"}}},
                {"schema_version": 1, "extra": 1, "roles": {}},
            ]
            for payload in bad_overrides:
                with self.subTest(override=payload):
                    override.write_text(json.dumps(payload), encoding="utf-8")
                    result = run(sys.executable, "scripts/doctor.py", "--root", str(root),
                                 "--models", override.name, "--format", "json")
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("invalid_configuration", result.stdout)
            override.write_text(json.dumps({
                "schema_version": 1,
                "roles": {"developer": {"channel_id": "local_runtime", "model": "example-local", "effort": "low"}},
            }), encoding="utf-8")
            result = run(sys.executable, "scripts/doctor.py", "--root", str(root),
                         "--models", override.name, "--format", "json")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["findings"], [])
            self.assertEqual((root / "config/models.example.json").read_bytes(), default_model)
            self.assertEqual(doctor.audit(root, "../outside.json")[1], 1)

    def test_secret_filename_and_bad_root(self):
        with tempfile.TemporaryDirectory(prefix="workflow-doctor-") as directory:
            root = Path(directory) / "workspace"
            copy_public(root)
            (root / ".env").write_text("synthetic-content", encoding="utf-8")
            result = run(sys.executable, "scripts/doctor.py", "--root", str(root), "--format", "json")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            ids = [row["check_id"] for row in json.loads(result.stdout)["findings"]]
            self.assertIn("secret_filename", ids)
            self.assertNotIn("synthetic-content", result.stdout)
            missing = run(sys.executable, "scripts/doctor.py", "--root", str(root.parent / "missing"),
                          "--format", "json")
            self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)


class Demonstrations(unittest.TestCase):
    def demo(self, module, scenario, expected, *args):
        result = run(sys.executable, "scripts/offline_demo.py", module, "--scenario", scenario, *args)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        body = json.loads(result.stdout)
        self.assertTrue(body["simulation"])
        return body

    def test_seven_routes_and_failures(self):
        priority = ["local_bridge", "local_cdp", "web_direct", "provider_cli",
                    "ide_adapter", "free_api", "local_runtime"]
        for first in doctor.CHANNELS:
            with self.subTest(first=first, scenario="success"):
                body = self.demo("compute", "success", 0, "--first", first)
                rows = body["events"]
                self.assertEqual([row["action"] for row in rows],
                                 ["select", "submit", "observe", "cleanup_check"])
                self.assertEqual(rows[-2]["status"], "succeeded")
                self.assertEqual(rows[-1]["status"], "cleanup_eligible")
                self.assertEqual(rows[-1]["connection_action"], "simulated_release")
                self.assertEqual(len({row["request_id"] for row in rows}), 1)
            for scenario, code in (("shared", 0), ("cleanup-denied", 3),
                                   ("permission", 3), ("missing", 3), ("stale", 3),
                                   ("unknown", 3), ("disconnected", 3)):
                with self.subTest(first=first, scenario=scenario):
                    body = self.demo("compute", scenario, code, "--first", first)
                    rows = body["events"]
                    submissions = [row["channel_id"] for row in rows if row["action"] == "submit"]
                    self.assertEqual(submissions, [first])
                    self.assertTrue(all(row["connection_action"] == "retained" for row in rows))
                    self.assertFalse(any(row["status"] in ("cleanup_eligible", "retry", "switch")
                                         for row in rows))
                    if scenario == "shared":
                        self.assertEqual(rows[-1]["status"], "cleanup_refused")
                        self.assertEqual(rows[-1]["action"], "cleanup_check")
                        self.assertEqual(rows[-1]["connection_action"], "retained")
                        self.assertIsNone(body["reason"])
                    elif scenario == "cleanup-denied":
                        self.assertEqual(rows[-1]["status"], "cleanup_refused")
                        self.assertEqual(rows[-1]["action"], "cleanup_check")
                        self.assertEqual(body["reason"], "cleanup_denied")
                    elif scenario in ("missing", "stale", "unknown", "disconnected"):
                        self.assertEqual(body["reason"], "paused_unknown")
                        self.assertEqual([row["action"] for row in rows], ["select", "submit", "observe"])
                        self.assertEqual(rows[-1]["request_state"], "paused_unknown")
                    else:
                        self.assertEqual(body["reason"], "permission_denied")
                        self.assertEqual(rows[-1]["request_state"], "paused")
            with self.subTest(first=first, scenario="quota"):
                body = self.demo("compute", "quota", 0, "--first", first)
                rows = body["events"]
                submissions = [row["channel_id"] for row in rows if row["action"] == "submit"]
                following = priority[1] if first == priority[0] else priority[0]
                self.assertEqual(submissions, [first, following])
                self.assertEqual(len(submissions), len(set(submissions)))
                quota_rows = [row for row in rows if row["status"] == "quota_exhausted"]
                self.assertEqual(len(quota_rows), 1)
                self.assertEqual(quota_rows[0]["channel_id"], first)
                self.assertEqual(quota_rows[0]["request_state"], "terminated")
                self.assertEqual(quota_rows[0]["connection_action"], "retained")
                self.assertEqual(rows[-1]["status"], "cleanup_eligible")
                self.assertEqual(rows[-1]["channel_id"], following)
                self.assertEqual(rows[-1]["connection_action"], "simulated_release")
                succeeded = [row for row in rows if row["status"] == "succeeded"]
                self.assertEqual(len(succeeded), 1)
                self.assertEqual(succeeded[0]["channel_id"], following)
            with self.subTest(first=first, scenario="exhausted"):
                body = self.demo("compute", "exhausted", 3, "--first", first)
                rows = body["events"]
                submissions = [row["channel_id"] for row in rows if row["action"] == "submit"]
                self.assertEqual(submissions, [first, *(name for name in priority if name != first)])
                self.assertEqual(len(submissions), len(set(submissions)))
                self.assertEqual(body["reason"], "exhausted")
                quota_rows = [row for row in rows if row["status"] == "quota_exhausted"]
                self.assertEqual([row["channel_id"] for row in quota_rows], submissions)
                self.assertTrue(all(row["connection_action"] == "retained" for row in rows))
                self.assertFalse(any(row["action"] == "cleanup_check" for row in rows))
            with self.subTest(first=first, scenario="switch-failed"):
                body = self.demo("compute", "switch-failed", 3, "--first", first)
                rows = body["events"]
                submissions = [row["channel_id"] for row in rows if row["action"] == "submit"]
                self.assertEqual(submissions, [first])
                self.assertEqual(body["reason"], "switch-failed")
                self.assertEqual(rows[-1]["action"], "switch_check")
                self.assertEqual(rows[-1]["request_state"], "paused")
                self.assertEqual(rows[-1]["previous_channel"], first)
                self.assertTrue(all(row["connection_action"] == "retained" for row in rows))
                self.assertFalse(any(row["action"] == "cleanup_check" for row in rows))
            with self.subTest(first=first, scenario="workspace-conflict"):
                body = self.demo("compute", "workspace-conflict", 3, "--first", first)
                rows = body["events"]
                self.assertEqual(body["reason"], "workspace-conflict")
                self.assertFalse(any(row["action"] == "submit" for row in rows))
                self.assertEqual(rows[-1]["action"], "switch_check")
                self.assertTrue(all(row["connection_action"] == "retained" for row in rows))
        for name, count in (("exhausted", 7), ("no-eligible", 0), ("workspace-conflict", 0),
                            ("switch-failed", 1), ("cleanup-denied", 1)):
            rows = self.demo("compute", name, 3)["events"]
            self.assertEqual(sum(row["action"] == "submit" for row in rows), count)
            self.assertTrue(all(row["connection_action"] == "retained" for row in rows))
        self.demo("compute", "invalid", 2)

    def test_github_gates(self):
        cases = {"no-merge": ("merged", "merge_approval_missing"),
                 "no-release": ("released", "release_approval_missing"),
                 "old-sha": ("same_version_verified", "stale_evidence"),
                 "open-review": ("same_version_verified", "unresolved_review"),
                 "shared-session": ("same_version_verified", "independent_session_missing"),
                 "revert-conflict": ("revert_merged_corrective_release", "revert_conflict")}
        full = self.demo("github", "full-cycle", 0)
        events = full["events"]
        self.assertIsNone(full["reason"])
        self.assertEqual({row["step"] for row in events}, set(range(1, 9)))
        self.assertEqual({row["repository"] for row in events}, {"example-team/offline-counter-demo"})
        self.assertEqual({row["issue"] for row in events}, {24})
        self.assertEqual(events[4]["status"], "ci_failed_merge_blocked")
        self.assertEqual(events[5]["status"], "ci_fix_frozen")
        self.assertIn("same_version_verified", [row["status"] for row in events])
        self.assertEqual(events[-1]["status"], "revert_merged_corrective_release")
        verified = next(row for row in events if row["status"] == "same_version_verified")
        self.assertEqual(verified["version"], "demo-r3")
        self.assertEqual(len(set(verified["sessions"].values())), 3)
        for scenario, (forbidden, reason) in cases.items():
            with self.subTest(scenario=scenario):
                body = self.demo("github", scenario, 3)
                self.assertEqual(body["reason"], reason)
                self.assertNotIn(forbidden, {row["status"] for row in body["events"]})
        self.demo("github", "invalid", 2)

    def test_approval_gates(self):
        for scenario, code in (("not-due", 0), ("due-no-confirm", 3), ("confirmed", 0),
                               ("changed", 3), ("protected", 3)):
            with self.subTest(scenario=scenario):
                body = self.demo("approvals", "recycle-" + scenario, code)
                events = body["events"]
                actions = [row["action"] for row in events]
                recycles = actions.count("simulated_recycle")
                if scenario == "not-due":
                    self.assertNotIn("reminder_due", actions)
                    self.assertEqual(recycles, 0)
                    self.assertIsNone(body["reason"])
                elif scenario == "due-no-confirm":
                    self.assertIn("reminder_due", actions)
                    self.assertEqual(events[-1]["action"], "retain")
                    self.assertEqual(body["reason"], "confirmation_missing")
                    self.assertEqual(recycles, 0)
                elif scenario == "confirmed":
                    self.assertIn("reminder_due", actions)
                    self.assertEqual(recycles, 1)
                    self.assertIsNone(body["reason"])
                elif scenario == "changed":
                    self.assertEqual(events[-1]["action"], "retain")
                    self.assertEqual(body["reason"], "candidate_changed")
                    self.assertEqual(recycles, 0)
                else:
                    self.assertEqual(events[-1]["action"], "retain")
                    self.assertEqual(body["reason"], "protected_artifact")
                    self.assertEqual(recycles, 0)


class Contract(unittest.TestCase):
    MERMAID_LINE = re.compile(
        r"^\s*[A-Za-z][A-Za-z0-9_]*(\[[^\[\]\n]+\]|\([^()\n]+\)|\{[^{}\n]+\})?\s*"
        r"(?:-->(?:\|[^|\n]+\|)?\s*[A-Za-z][A-Za-z0-9_]*"
        r"(\[[^\[\]\n]+\]|\([^()\n]+\)|\{[^{}\n]+\})?\s*)+\s*;?\s*$"
    )

    def test_readmes_mermaid_and_license(self):
        for name in ("README.md", "README.en.md"):
            with self.subTest(readme=name):
                text = (ROOT / name).read_text(encoding="utf-8")
                blocks = re.findall(r"^~~~mermaid\n(.*?)\n~~~$", text, re.M | re.S)
                self.assertEqual(len(blocks), 2)
                for block in blocks:
                    lines = [line for line in block.splitlines() if line.strip()]
                    self.assertEqual(lines[0].strip(), "flowchart TD")
                    for line in lines[1:]:
                        self.assertRegex(line, self.MERMAID_LINE)
                self.assertIn("2026 Orca Team Workflow contributors", text)
        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)
        self.assertIn("Copyright (c) 2026 Orca Team Workflow contributors", license_text)

    def test_three_client_entries_and_five_roles(self):
        for entry in ENTRIES:
            text = (ROOT / entry).read_text(encoding="utf-8")
            self.assertIn("docs/rules.md", text)
            self.assertLessEqual(len(text.splitlines()), 60)
        fields = ("职责：", "权限", "证据：", "派工输入：", "停报边界：", "汇报：")
        for role in ("pm", "architect", "developer", "tester", "reviewer"):
            text = (ROOT / f"templates/roles/{role}.md").read_text(encoding="utf-8")
            for field in fields:
                self.assertIn(field, text)
            self.assertLessEqual(len(text.splitlines()), 100)


    def test_parallel_split_guidance(self):
        pm = (ROOT / "templates/roles/pm.md").read_text(encoding="utf-8")
        for word in ("拆分", "输入", "交付物", "写入范围", "验收标准", "同时", "串行", "冲突", "不固定并发数"):
            self.assertIn(word, pm)
        orca = (ROOT / "docs/orca.md").read_text(encoding="utf-8")
        for word in ("写入范围", "交付物", "验收标准", "同时启动多个轻量或免费模型会话", "串行", "同文件", "冲突", "裁决"):
            self.assertIn(word, orca)
        zh = (ROOT / "README.md").read_text(encoding="utf-8")
        for word in ("轻量模型并行拆分", "写入范围", "交付物", "验收标准", "同时启动多个轻量或免费模型会话",
                     "不固定并发数", "串行", "同文件冲突", "不静默覆盖"):
            self.assertIn(word, zh)
        en = (ROOT / "README.en.md").read_text(encoding="utf-8")
        for phrase in ("Lightweight parallel split", "write scope", "deliverable", "acceptance criteria",
                       "dispatched concurrently", "never a fixed concurrency count", "serial",
                       "same-file conflict", "never silently overwriting"):
            self.assertIn(phrase, en)


if __name__ == "__main__":
    unittest.main()
