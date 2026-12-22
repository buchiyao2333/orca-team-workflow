"""Independent invariants over cumulative scope, reservations and immutable bindings.

Fixed corpora replace hypothesis: every case covers an original boundary
(empty, duplicate, reversed, repeated key, large counts) and runs with no skips.
"""
import sqlite3
import unittest

import bootstrap

from gate.scope import summarize

ROOT = bootstrap.RUNTIME_ROOT

SCOPE_CASES = (
    (),
    (0,),
    (0, 1),
    (0, 0, 0),
    (3, 1, 2, 0),
    (30, 29, 28, 27, 26),
    (5, 5, 5, 6, 6, 7),
    tuple(range(20)),
    tuple(reversed(range(30))),
    (0, 30, 15, 15, 1),
)

RESERVATION_CASES = (
    (0, ()),
    (1, (0, 1, 0)),
    (5, (1, 1, 1, 1, 1, 1)),
    (10, (3, 4, 5, 6, 7)),
    (1000, (100,) * 12),
    (3, (4, 0, 2)),
    (0, (0, 0, 0)),
)

BINDING_CASES = ('plain', 'with space', 'quote"inside', 'unicode-名', 'x' * 20, '0', '-dash-')


def ev(i):
    return dict(event_id=str(i), repo_id='r', source_ref='object:' + str(i), a_path=None,
                b_path=str(i) + '.md', adds=i, deletes=1, flags={})


class PropertyTests(unittest.TestCase):
    def test_scope_monotone_idempotent_order_independent(self):
        for ids in SCOPE_CASES:
            with self.subTest(ids=ids):
                events = [ev(i) for i in ids]
                full = summarize(events, {'history_complete': True})
                self.assertEqual(full, summarize(list(reversed(events)) + events, {'history_complete': True}))
                previous = set()
                for i in range(len(events) + 1):
                    result = summarize(events[:i], {'history_complete': True})
                    current = set(map(tuple, result['paths']))
                    self.assertTrue(previous <= current)
                    self.assertEqual(result['adds'], sum(set(ids[:i])))
                    previous = current

    def test_sql_reservation_conservation(self):
        for cap, requests in RESERVATION_CASES:
            with self.subTest(cap=cap, requests=requests):
                c = sqlite3.connect(':memory:', autocommit=True)
                try:
                    c.executescript((ROOT / 'gate/schema.sql').read_text(encoding='utf-8'))
                    c.execute("INSERT INTO budget VALUES('b','tokens','p',?,0,0)", (cap,))
                    expected = 0
                    for request in requests:
                        row = c.execute('UPDATE budget SET reserved=reserved+? WHERE budget_id=? AND dimension=? AND period=? '
                                        'AND spent+reserved+?<=cap', (request, 'b', 'tokens', 'p', request))
                        accepted = expected + request <= cap
                        self.assertEqual(row.rowcount, int(accepted))
                        if accepted:
                            expected += request
                        actual = c.execute('SELECT reserved FROM budget').fetchone()[0]
                        self.assertEqual(actual, expected)
                        self.assertTrue(0 <= actual <= cap)
                finally:
                    c.close()

    def test_binding_immutable_under_arbitrary_sid_retargeting(self):
        for suffix in BINDING_CASES:
            with self.subTest(suffix=suffix):
                c = sqlite3.connect(':memory:', autocommit=True)
                try:
                    c.executescript((ROOT / 'gate/schema.sql').read_text(encoding='utf-8'))
                    c.execute("INSERT INTO binding VALUES('original','work','idle','receipt')")
                    with self.assertRaises(sqlite3.IntegrityError):
                        c.execute("UPDATE binding SET sid=?,state='busy' WHERE sid='original'", ('new-' + suffix,))
                    self.assertEqual(c.execute('SELECT sid FROM binding').fetchone()[0], 'original')
                finally:
                    c.close()


if __name__ == '__main__':
    unittest.main()