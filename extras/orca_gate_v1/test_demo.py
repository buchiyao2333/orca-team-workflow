"""Regression checks use fresh in-memory databases and synthetic events."""
import json
import unittest

from demo import candidate, connection, event
from gate.scope import Scope, summarize
from gate.store import Store
from gate.types import GateError, Request, canonical, digest


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.conn = connection()
        self.addCleanup(self.conn.close)

    def test_rename_requires_three_roles_and_both_paths(self):
        result = summarize([event()], candidate())
        self.assertEqual(result["required_roles"], ["developer", "tester", "reviewer"])
        self.assertEqual(result["paths"], [["repo-demo", "new.md"], ["repo-demo", "old.md"]])

    def test_merge_tree_conflict_prevents_two_roles(self):
        change = event(None, "new.md", False)
        valid = candidate()
        self.assertEqual(summarize([change], valid)["required_roles"], ["developer", "reviewer"])
        valid["merge_tree"].append(dict(valid["merge_tree"][0]))
        result = summarize([change], valid)
        self.assertFalse(result["tree_verified"])
        self.assertIn("tester", result["required_roles"])

    def test_transaction_rolls_back_mutation_and_request(self):
        def fail(c):
            c.execute("INSERT INTO project VALUES(?,?)", ("project-demo", "a" * 64))
            raise ValueError("synthetic failure")
        with self.assertRaisesRegex(ValueError, "synthetic failure"):
            Store(self.conn).transact(Request("request-fail", "b" * 64), fail)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM project").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)

    def test_failed_begin_preserves_outer_transaction(self):
        self.conn.execute("BEGIN")
        self.conn.execute("INSERT INTO project VALUES(?,?)", ("project-outer", "a" * 64))
        with self.assertRaises(GateError):
            Store(self.conn).transact(Request("request-outer", "b" * 64), lambda c: {})
        self.assertTrue(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM project WHERE project_id=?", ("project-outer",)).fetchone()[0], 1)
        self.conn.commit()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM project").fetchone()[0], 1)

    def test_request_replay_and_content_conflict(self):
        calls = []
        def step(c):
            calls.append(1)
            return {"rev": 1}
        store = Store(self.conn)
        req = Request("request-demo", "c" * 64)
        self.assertFalse(store.transact(req, step).replayed)
        self.assertTrue(store.transact(req, step).replayed)
        self.assertEqual(calls, [1])
        with self.assertRaises(GateError):
            store.transact(Request(req.request_id, "d" * 64), step)
        self.assertEqual(calls, [1])

    def test_cumulative_scope_roles_never_downgrade(self):
        c = self.conn
        c.execute("INSERT INTO project VALUES(?,?)", ("project-demo", "a" * 64))
        base = digest({})
        c.execute("INSERT INTO fingerprints VALUES(?,?,?)", (base, "content", "{}"))
        c.execute("INSERT INTO scope VALUES(?,?,?,?,?,?,?,?,?,?)",
                  ("delivery-demo", "project-demo", "delivery", base, base, "target-demo", 0, 0, 0, base))
        scope = Scope(c)
        scope.add_events("delivery-demo", [event()])
        manifest = candidate()
        sha = digest(manifest)
        c.execute("INSERT INTO fingerprints VALUES(?,?,?)", (sha, "content", canonical(manifest)))
        first = scope.snapshot("delivery-demo", (), sha)
        scope.add_events("delivery-demo", [event("new.md", "old.md", True, "change-return")])
        second = scope.snapshot("delivery-demo", (), sha)
        self.assertGreater(second.revision, first.revision)
        body = json.loads(c.execute("SELECT manifest_json FROM fingerprints WHERE sha=?", (second.scope_sha,)).fetchone()[0])
        self.assertIn("tester", body["required_roles"])
        self.assertEqual(len(body["event_shas"]), 2)

    def test_event_identity_conflict(self):
        change = event()
        altered = dict(change, adds=1)
        with self.assertRaises(GateError):
            summarize([change, altered], candidate())


if __name__ == "__main__":
    unittest.main()
