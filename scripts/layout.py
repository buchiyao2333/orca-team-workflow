import os
from pathlib import Path
import re
import stat

ROOT = Path(__file__).resolve().parents[1]
ROLES = ("pm", "architect", "developer", "tester", "reviewer")
MANUALS = ("quickstart", "rules", "orca", "approvals", "compute", "github", "doctor", "orca-gate",
           "tutorial-zh", "tutorial-en", "dispatch-usage")
ENTRIES = ("AGENTS.md", "CLAUDE.md", ".agent/rules/orca-team-workflow.md")
TEMPLATES = (
    "tools/dispatch_usage/usage.py", "tools/dispatch_usage/test_usage.py",
    "tools/dispatch_usage/demo.py", "extras/offline_contract_test.py",
    "docs/releases/v2.1.0.md",
    "README.md", "README.en.md", "LICENSE", *ENTRIES,
    ".gitignore", "CONTRIBUTING.md", ".github/ISSUE_TEMPLATE/task.md",
    ".github/pull_request_template.md",
    *(f"docs/{name}.md" for name in MANUALS),
    *(f"templates/roles/{name}.md" for name in ROLES),
    "config/models.example.json", "config/channels.example.json",
    "init.ps1", "init.sh", "scripts/layout.py", "scripts/init_workspace.py",
    "scripts/doctor.py", "scripts/offline_demo.py",
    "examples/github/scenario.json", "examples/github/fixtures/offline.json",
    "tests/test_workflow.py", "tests/test_compute_edges.py",
    "extras/orca_gate_v1/gate/__init__.py",
    "extras/orca_gate_v1/gate/types.py",
    "extras/orca_gate_v1/gate/scope.py",
    "extras/orca_gate_v1/gate/store.py",
    "extras/orca_gate_v1/gate/schema.sql",
    "extras/orca_gate_v1/contracts/cli.schema.json",
    "extras/orca_gate_v1/contracts/manifest.schema.json",
    "extras/orca_gate_v1/contracts/evidence.schema.json",
    "extras/orca_gate_v1/contracts/policy.example.json",
    "extras/orca_gate_v1/demo.py",
    "extras/orca_gate_v1/test_demo.py",
    "docs/releases/v1.0.0.md",
    "docs/releases/v2.0.0-rc.1.md",
    "extras/orca_gate_v1/DAY1.md",
    "extras/orca_gate_v1/day1.py",
    "extras/orca_gate_v1/bundle.json",
    "extras/orca_gate_v1/contracts/env.lock.json",
    "extras/orca_gate_v1/contracts/interfaces.md",
    "extras/orca_gate_v1/contracts/policy.json",
    "extras/orca_gate_v1/gate/adapter.py",
    "extras/orca_gate_v1/gate/authorization.py",
    "extras/orca_gate_v1/gate/bootstrap.py",
    "extras/orca_gate_v1/gate/cli.py",
    "extras/orca_gate_v1/gate/evidence.py",
    "extras/orca_gate_v1/gate/fixture_target.py",
    "extras/orca_gate_v1/gate/gateway_drill.py",
    "extras/orca_gate_v1/gate/git_collector.py",
    "extras/orca_gate_v1/gate/http_target.py",
    "extras/orca_gate_v1/gate/hwm.py",
    "extras/orca_gate_v1/gate/launcher.py",
    "extras/orca_gate_v1/gate/orca_native.py",
    "extras/orca_gate_v1/gate/orca_probe.py",
    "extras/orca_gate_v1/gate/reporting.py",
    "extras/orca_gate_v1/gate/sessions.py",
    "extras/orca_gate_v1/gate/transitions.py",
    "extras/orca_gate_v1/gate/validation.py",
)

def validate_parts(parts):
    for part in parts:
        if (part in ("", ".", "..") or part.endswith((" ", "."))
                or re.search(r'[<>:"|?*\x00-\x1f]', part)
                or re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", part, re.I)):
            raise ValueError("invalid_path")

def relative(raw):
    if "\\" in raw:
        raise ValueError("invalid_relative_path")
    validate_parts(raw.split("/"))
    return Path(raw)

def inspect_path(path):
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
        raise ValueError("not_local_absolute")
    validate_parts(path.parts[1:])
    current = Path(path.anchor)
    for part in path.parts[1:]:
        if current.is_dir():
            aliases = [entry.name for entry in current.iterdir()
                       if entry.name.casefold() == part.casefold()]
            if len(aliases) > 1 or (aliases and aliases[0] != part):
                raise ValueError("case_collision")
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
            raise ValueError("link_or_reparse")
    return path

def absolute(raw):
    if not raw or raw.startswith(("\\\\", "//", "\\")):
        raise ValueError("invalid_path")
    if os.name == "nt" and re.match(r"^[a-zA-Z]:(?![/\\])", raw):
        raise ValueError("drive_relative")
    is_absolute_input = os.path.isabs(raw) or bool(os.name == "nt" and re.match(r"^[a-zA-Z]:", raw))
    if is_absolute_input and ".." in re.split(r"[/\\]", raw):
        raise ValueError("path_traversal")
    return inspect_path(Path(os.path.abspath(raw)))

def within(root, name):
    return inspect_path(root / relative(name))

def is_under(path, parent):
    candidate = str(path).casefold()
    prefix = str(parent).casefold().rstrip(os.sep)
    return candidate == prefix or candidate.startswith(prefix + os.sep)

def target_path(raw):
    path = absolute(raw)
    home = Path.home()
    protected = [home / name for name in (
        ".agent", ".agents", ".claude", ".codex", ".config", ".gemini", ".git",
        ".orca", ".ssh", ".gnupg", "AppData/Roaming", "AppData/Local/Programs",
    )]
    if os.name == "nt":
        for key, default in (("SystemRoot", r"C:\Windows"), ("ProgramFiles", r"C:\Program Files"),
                             ("ProgramFiles(x86)", r"C:\Program Files (x86)"), ("ProgramData", r"C:\ProgramData")):
            value = os.environ.get(key, default)
            if value:
                protected.append(Path(value))
    if (path == Path(path.anchor) or is_under(home, path)
            or is_under(path, ROOT) or is_under(ROOT, path)
            or any(is_under(path, item) or is_under(item, path) for item in protected)
            or not path.parent.is_dir() or (path.exists() and not path.is_dir())):
        raise ValueError("unsafe_target")
    return path
