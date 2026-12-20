import argparse
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

sys.dont_write_bytecode = True
from layout import ENTRIES, MANUALS, ROLES, TEMPLATES, absolute, within

CHANNELS = ("local_bridge", "local_cdp", "web_direct", "provider_cli",
            "ide_adapter", "free_api", "local_runtime")
SECTIONS = ("前提", "步骤", "示例", "验收", "排错", "恢复")
PUBLIC = (*TEMPLATES, ".gitignore", "CONTRIBUTING.md",
          ".github/ISSUE_TEMPLATE/task.md", ".github/pull_request_template.md")
BUDGETS = {"README.md": 220, "README.en.md": 80, **dict.fromkeys(ENTRIES, 60),
           **{f"templates/roles/{role}.md": 100 for role in ROLES}}
RULES = {
    "placeholder": re.compile(r"TODO" r"_REQUIRED|\{\{[A-Z][A-Z0-9_]+\}\}|<[A-Z][A-Z0-9_]+>"),
    "private_key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE" r" KEY-----"),
    "token_shape": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{15,}|AKIA[A-Z0-9]{16})\b"),
    "credential_url": re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
}
SECRET_KEY = re.compile(
    r"""(?i)(?<![\w-])["']?(?:password|passwd|secret|api[_-]?key|access[_-]?token|client[_-]?secret|token)["']?\s*[:=]\s*"""
)
SECRET_EMPTY = {"null", "false", "none", "~"}
SECRET_REFERENCE = re.compile(
    r"""(?i)^(?:\$|\{|\[|\(|(?:os|process|secrets|env|sys|getenv|settings|config|self|this)\b)"""
)
LINK = re.compile(r"!?\[[^\]\n]*\]\(([^)\n]+)\)")
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
SECRET_NAMES = (".env", ".env.local", ".netrc", "credentials.json",
                "secrets.json", "id_rsa", "id_ed25519")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def valid_channels(data):
    if set(data) != {"schema_version", "priority", "channels"} or data["schema_version"] != 1:
        raise ValueError("channel_schema")
    if len(data["priority"]) != len(CHANNELS) or set(data["priority"]) != set(CHANNELS):
        raise ValueError("channel_priority")
    if sorted(row["id"] for row in data["channels"]) != sorted(CHANNELS):
        raise ValueError("channel_ids")
    for row in data["channels"]:
        if (set(row) != {"id", "kind", "enabled", "free_only", "adapter"}
                or row["adapter"] != "fixture" or type(row["enabled"]) is not bool
                or row["free_only"] is not True or row["kind"] != row["id"]):
            raise ValueError("channel_entry")
    return data


def models(root, override):
    base = load(within(root, "config/models.example.json"))
    if set(base) != {"schema_version", "roles"} or base["schema_version"] != 1 or set(base["roles"]) != set(ROLES):
        raise ValueError("model_schema")
    if override:
        extra = load(within(root, override))
        if (set(extra) != {"schema_version", "roles"} or extra["schema_version"] != 1
                or not isinstance(extra["roles"], dict) or set(extra["roles"]) - set(ROLES)):
            raise ValueError("override_schema")
        for role, fields in extra["roles"].items():
            if not isinstance(fields, dict):
                raise ValueError("override_fields")
            base["roles"][role].update(fields)
    for fields in base["roles"].values():
        if (set(fields) != {"channel_id", "model", "effort"} or fields["channel_id"] not in CHANNELS
                or fields["effort"] not in ("low", "medium", "high", "xhigh")
                or not isinstance(fields["model"], str)
                or not re.fullmatch(r"[a-z][a-z0-9-]{2,63}", fields["model"])):
            raise ValueError("invalid_role_model")
    return base


def anchors(contents):
    visited = set()
    for line in contents.splitlines():
        match = HEADING.match(line)
        if match:
            base = re.sub(r"[^\w -]", "", match[1].lower()).replace(" ", "-")
            slug = base
            index = 1
            while slug in visited:
                slug = f"{base}-{index}"
                index += 1
            visited.add(slug)
    return visited


def plaintext_secret(line):
    for match in SECRET_KEY.finditer(line):
        rest = line[match.end():]
        if not rest:
            continue
        quote = rest[0] if rest[0] in "\"'" else None
        if quote:
            end = rest.find(quote, 1)
            if end < 1:
                continue
            value = rest[1:end]
            tail = rest[end + 1:].lstrip()
            if tail.startswith(("+", "%", "|", "&")) or re.match(r"\.(?:format|replace|strip|encode|decode)\s*\(", tail):
                continue
            if not value or value.casefold() in SECRET_EMPTY or value.startswith(("$", "{{")):
                continue
            return True
        token = re.match(r"""[^\s,;}\])]+""", rest)
        if not token:
            continue
        value = token.group(0).rstrip("\"'")
        if not value or value.casefold() in SECRET_EMPTY or SECRET_REFERENCE.match(value):
            continue
        if re.match(r"^[A-Za-z_][\w.]*\s*[\(\[]", value) or re.match(r"^[A-Za-z_][\w.]*\.[A-Za-z_][\w.]*$", value):
            continue
        return True
    return False


def audit(root, override):
    findings = []
    contents = {}
    io_error = False

    def add(check, path, line=0):
        findings.append({"check_id": check, "path": path, "line": line, "severity": "error"})

    for name in (*PUBLIC, *((override,) if override else ())):
        try:
            contents[name] = within(root, name).read_text(encoding="utf-8")
        except FileNotFoundError:
            add("missing_file", name)
        except (ValueError, UnicodeError):
            add("unsafe_path_or_encoding", name if name in PUBLIC else "model_override")
        except OSError:
            add("read_error", name if name in PUBLIC else "model_override")
            io_error = True
    for parent in {Path(name).parent for name in PUBLIC}:
        directory = root if parent == Path(".") else root / parent
        try:
            if directory != root:
                within(root, parent.as_posix())
            if directory.is_dir():
                for child in directory.iterdir():
                    if child.name.lower() in SECRET_NAMES or child.suffix.lower() in {".pem", ".p12", ".pfx", ".key"}:
                        add("secret_filename", child.relative_to(root).as_posix())
        except ValueError:
            add("unsafe_path_or_encoding", parent.as_posix())
        except OSError:
            add("read_error", parent.as_posix())
            io_error = True
    for name, body in contents.items():
        label = "model_override" if name == override and name not in PUBLIC else name
        lines = body.splitlines()
        if name in BUDGETS and len(lines) > BUDGETS[name]:
            add("line_budget", label, BUDGETS[name] + 1)
        fenced = False
        for number, line in enumerate(lines, 1):
            for key, pattern in RULES.items():
                if pattern.search(line):
                    add(key, label, number)
            if plaintext_secret(line):
                add("plaintext_secret", label, number)
            if name.endswith(".md"):
                if line.lstrip().startswith(("~~~", chr(96) * 3)):
                    fenced = not fenced
                if fenced:
                    continue
                for match in LINK.finditer(line):
                    try:
                        link = urlsplit(match[1])
                        if link.scheme:
                            if link.scheme not in ("https", "http") or not link.hostname or link.username:
                                add("invalid_link", label, number)
                            continue
                        target = Path(name).parent
                        raw = unquote(link.path)
                        if link.netloc or "\\" in raw or raw.startswith("/") or ":" in raw:
                            raise ValueError()
                        parts = list(target.parts)
                        for part in Path(raw).parts:
                            if part == "..":
                                if not parts:
                                    raise ValueError()
                                parts.pop()
                            else:
                                parts.append(part)
                        target_name = "/".join(parts) if raw else name
                        if target_name not in PUBLIC:
                            add("dead_link", label, number)
                            continue
                        within(root, target_name)
                        if target_name not in contents:
                            add("dead_link", label, number)
                        elif link.fragment and unquote(link.fragment) not in anchors(contents[target_name]):
                            add("bad_anchor", label, number)
                    except ValueError:
                        add("link_outside_or_unsafe", label, number)
                    except OSError:
                        add("read_error", label, number)
                        io_error = True
        if name.startswith("docs/"):
            for section in SECTIONS:
                if f"## {section}" not in lines:
                    add("missing_manual_section", label)
    for name, other in (("README.md", "README.en.md"), ("README.en.md", "README.md")):
        expected = (other, *(f"docs/{manual}.md" for manual in MANUALS))
        for link in expected:
            if f"]({link})" not in contents.get(name, ""):
                add("missing_readme_link", name)
    for name in ENTRIES:
        if "docs/rules.md)" not in contents.get(name, ""):
            add("missing_rules_link", name)
    for label, validate in (
        ("config/channels.example.json", lambda: valid_channels(load(within(root, "config/channels.example.json")))),
        ("model_override" if override else "config/models.example.json", lambda: models(root, override)),
    ):
        try:
            validate()
        except (ValueError, KeyError, TypeError, AttributeError, FileNotFoundError):
            add("invalid_configuration", label)
        except OSError:
            add("read_error", label)
            io_error = True
    return findings, 2 if io_error else int(bool(findings))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--models")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args()
    try:
        root = absolute(args.root)
        if not root.is_dir():
            raise ValueError()
        findings, code = audit(root, args.models)
    except (ValueError, OSError):
        findings = [{"check_id": "invalid_root", "path": ".", "line": 0, "severity": "error"}]
        code = 2
    if args.format == "json":
        print(json.dumps({"findings": findings, "summary": {"errors": len(findings), "exit_code": code}}))
    else:
        for item in findings:
            print(item["check_id"], item["path"], item["line"], item["severity"])
        print("errors", len(findings))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
