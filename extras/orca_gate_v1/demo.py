"""Offline synthetic fixtures only. Importing this module performs no work."""
import json
from pathlib import Path
import sqlite3

from gate.scope import summarize
from gate.store import Store
from gate.types import Request, digest


def connection():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript((Path(__file__).parent / "gate/schema.sql").read_text(encoding="utf-8"))
    return conn


def event(old="old.md", new="new.md", rename=True, identity="change-demo"):
    return dict(repo_id="repo-demo", event_id=identity, source_ref="fixture",
                a_path=old, b_path=new, adds=0, deletes=0, flags=dict(rename=rename))


def candidate(path="new.md"):
    return dict(history_complete=True, logic=False, merge_tree=[
        dict(repo_id="repo-demo", path=path, sha="a" * 64,
             bytes=8, kind="regular", mode=420)])


def main():
    scope = summarize([event()], candidate())
    conn = connection()
    try:
        req = Request("request-demo", digest({"value": 1}))
        first = Store(conn).transact(req, lambda c: {"value": 1})
        repeated = Store(conn).transact(req, lambda c: {"value": 2})
        print(json.dumps(dict(guarantee="PATH_ONLY", production_enabled=False,
                              required_roles=scope["required_roles"],
                              replayed=repeated.replayed,
                              same_result=first.value == repeated.value), sort_keys=True))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
