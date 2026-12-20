import copy
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = str(ROOT / "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)
import doctor
import offline_demo


SEVEN = ("local_bridge", "local_cdp", "web_direct", "provider_cli",
         "ide_adapter", "free_api", "local_runtime")
EXPECTED_ORDERS = {
    "local_bridge": ("local_bridge", "local_cdp", "web_direct", "provider_cli",
                     "ide_adapter", "free_api", "local_runtime"),
    "local_cdp": ("local_cdp", "local_bridge", "web_direct", "provider_cli",
                  "ide_adapter", "free_api", "local_runtime"),
    "web_direct": ("web_direct", "local_bridge", "local_cdp", "provider_cli",
                   "ide_adapter", "free_api", "local_runtime"),
    "provider_cli": ("provider_cli", "local_bridge", "local_cdp", "web_direct",
                     "ide_adapter", "free_api", "local_runtime"),
    "ide_adapter": ("ide_adapter", "local_bridge", "local_cdp", "web_direct",
                    "provider_cli", "free_api", "local_runtime"),
    "free_api": ("free_api", "local_bridge", "local_cdp", "web_direct",
                 "provider_cli", "ide_adapter", "local_runtime"),
    "local_runtime": ("local_runtime", "local_bridge", "local_cdp", "web_direct",
                      "provider_cli", "ide_adapter", "free_api"),
}
REQUEST = "fixture-request-24"


def load_compute_fixtures():
    data = json.loads((ROOT / "examples/github/fixtures/offline.json").read_text(encoding="utf-8"))
    return copy.deepcopy(data["compute"])


def run_compute(case, first, fixtures=None, **kwargs):
    events = []
    fixtures = load_compute_fixtures() if fixtures is None else fixtures
    reason = offline_demo.compute(case, first, fixtures, events, **kwargs)
    return reason, events


def run_cli(*args):
    env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [sys.executable, "scripts/offline_demo.py", *args], cwd=ROOT,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, env=env)
    return result.returncode, json.loads(result.stdout)


def actions(events):
    return [row["action"] for row in events]


def submitted_channels(events):
    return [row["channel_id"] for row in events if row["action"] == "submit"]


def cleanup_rows(events):
    return [row for row in events if row["action"] == "cleanup_check"]


class StrictReceiptTests(unittest.TestCase):
    def test_fixture_evidence_is_distinct(self):
        fixtures = load_compute_fixtures()
        self.assertEqual(fixtures["disconnected"], {"status": "connection_lost", "receipt": "same"})
        self.assertEqual(fixtures["contradiction"], {
            "status": "succeeded", "receipt": "same", "accepted": False, "terminal": True})
        self.assertEqual(fixtures["quota-unconfirmed"], {
            "status": "quota_exhausted", "receipt": "same", "terminal": True})

    def test_quota_normal_path_and_strict_rejection(self):
        for first in SEVEN:
            with self.subTest(first=first, variant="normal"):
                reason, events = run_compute("quota", first)
                self.assertIsNone(reason)
                expected_next = EXPECTED_ORDERS[first][1]
                self.assertEqual(submitted_channels(events), [first, expected_next])
                self.assertEqual(len([r for r in events if r["action"] == "submit"]), 2)
                quota_rows = [r for r in events if r["status"] == "quota_exhausted"]
                self.assertEqual(len(quota_rows), 1)
                self.assertEqual(quota_rows[0]["request_state"], "terminated")
                self.assertEqual(quota_rows[0]["connection_action"], "retained")
                self.assertEqual(cleanup_rows(events)[-1]["status"], "cleanup_eligible")
                self.assertEqual(cleanup_rows(events)[-1]["connection_action"], "simulated_release")
            variants = (
                ("missing_accepted", lambda r: r.pop("accepted")),
                ("null_accepted", lambda r: r.__setitem__("accepted", None)),
                ("string_accepted", lambda r: r.__setitem__("accepted", "false")),
                ("integer_accepted", lambda r: r.__setitem__("accepted", 0)),
                ("missing_terminal", lambda r: r.pop("terminal")),
                ("false_terminal", lambda r: r.__setitem__("terminal", False)),
                ("string_terminal", lambda r: r.__setitem__("terminal", "true")),
                ("missing_receipt", lambda r: r.__setitem__("receipt", "missing")),
                ("stale_receipt", lambda r: r.__setitem__("receipt", "stale")),
                ("other_receipt", lambda r: r.__setitem__("receipt", "another-request")),
            )
            for name, mutate in variants:
                with self.subTest(first=first, variant=name):
                    fixtures = load_compute_fixtures()
                    mutate(fixtures["quota"])
                    reason, events = run_compute("quota", first, fixtures)
                    self.assertEqual(reason, "paused_unknown")
                    self.assertEqual(submitted_channels(events), [first])
                    self.assertEqual(actions(events), ["select", "submit", "observe"])
                    self.assertEqual(events[-1]["request_state"], "paused_unknown")
                    self.assertEqual(events[-1]["connection_action"], "retained")
                    self.assertFalse(any(r["status"] == "quota_exhausted" and r["request_state"] == "terminated"
                                         for r in events))
                    self.assertFalse(any(r["action"] == "cleanup_check" for r in events))
                    self.assertFalse(any(r["connection_action"] == "simulated_release" for r in events))

    def test_success_requires_strict_accepted_terminal_and_receipt(self):
        variants = (
            ("missing_accepted", lambda r: r.pop("accepted")),
            ("false_accepted", lambda r: r.__setitem__("accepted", False)),
            ("string_accepted", lambda r: r.__setitem__("accepted", "true")),
            ("integer_accepted", lambda r: r.__setitem__("accepted", 1)),
            ("missing_terminal", lambda r: r.pop("terminal")),
            ("false_terminal", lambda r: r.__setitem__("terminal", False)),
            ("string_terminal", lambda r: r.__setitem__("terminal", "true")),
            ("missing_receipt", lambda r: r.__setitem__("receipt", "missing")),
            ("stale_receipt", lambda r: r.__setitem__("receipt", "stale")),
            ("other_receipt", lambda r: r.__setitem__("receipt", "another-request")),
        )
        for first in SEVEN:
            for name, mutate in variants:
                with self.subTest(first=first, variant=name):
                    fixtures = load_compute_fixtures()
                    mutate(fixtures["success"])
                    reason, events = run_compute("success", first, fixtures)
                    self.assertEqual(reason, "paused_unknown")
                    self.assertEqual(submitted_channels(events), [first])
                    self.assertEqual(actions(events), ["select", "submit", "observe"])
                    self.assertEqual(events[-1]["request_state"], "paused_unknown")
                    self.assertEqual(events[-1]["connection_action"], "retained")
                    self.assertFalse(any(r["status"] == "cleanup_eligible" for r in events))
                    self.assertFalse(any(r["connection_action"] == "simulated_release" for r in events))

    def test_disconnected_is_independent_of_missing_receipt(self):
        for first in SEVEN:
            with self.subTest(first=first):
                reason, events = run_compute("disconnected", first)
                self.assertEqual(reason, "paused_unknown")
                self.assertEqual(submitted_channels(events), [first])
                self.assertEqual(actions(events), ["select", "submit", "observe"])
                self.assertEqual(events[-1]["status"], "connection_lost")
                self.assertEqual(events[-1]["reason"], "connection_lost")
                self.assertEqual(events[-1]["request_state"], "paused_unknown")
                self.assertEqual(events[-1]["connection_action"], "retained")
                self.assertEqual(events[-1]["request_id"], REQUEST)
                self.assertFalse(any(r["action"] == "cleanup_check" for r in events))

    def test_contradiction_fixtures_pause_without_switch_or_cleanup(self):
        for name in ("contradiction", "quota-unconfirmed"):
            for first in SEVEN:
                with self.subTest(fixture=name, first=first):
                    reason, events = run_compute(name, first)
                    self.assertEqual(reason, "paused_unknown")
                    self.assertEqual(submitted_channels(events), [first])
                    self.assertEqual(actions(events), ["select", "submit", "observe"])
                    self.assertEqual(events[-1]["status"], "unexpected_receipt")
                    self.assertEqual(events[-1]["request_state"], "paused_unknown")
                    self.assertEqual(events[-1]["connection_action"], "retained")
                    self.assertFalse(any(r["action"] == "cleanup_check" for r in events))

    def test_failure_branch_table(self):
        expected = {
            "missing": ("paused_unknown", "succeeded", "paused_unknown", "unconfirmed_receipt", "observe"),
            "stale": ("paused_unknown", "succeeded", "paused_unknown", "unconfirmed_receipt", "observe"),
            "unknown": ("paused_unknown", "timeout", "paused_unknown", "unconfirmed_receipt", "observe"),
            "permission": ("permission_denied", "permission_denied", "paused", "permission_denied", "observe"),
            "disconnected": ("paused_unknown", "connection_lost", "paused_unknown", "connection_lost", "observe"),
            "contradiction": ("paused_unknown", "unexpected_receipt", "paused_unknown",
                              "unconfirmed_terminal_state", "observe"),
            "quota-unconfirmed": ("paused_unknown", "unexpected_receipt", "paused_unknown",
                                  "unconfirmed_terminal_state", "observe"),
            "cleanup-denied": ("cleanup_denied", "cleanup_refused", "succeeded",
                               "ownership_or_approval_missing", "cleanup_check"),
            "shared": (None, "cleanup_refused", "succeeded", "retention_policy", "cleanup_check"),
        }
        for name, (reason, status, state, detail, last_action) in expected.items():
            with self.subTest(scenario=name):
                actual_reason, events = run_compute(name, "local_bridge")
                self.assertEqual(actual_reason, reason)
                self.assertEqual(events[-1]["status"], status)
                self.assertEqual(events[-1]["request_state"], state)
                self.assertEqual(events[-1]["reason"], detail)
                self.assertEqual(events[-1]["action"], last_action)
                self.assertTrue(all(r["connection_action"] == "retained" for r in events))
                self.assertEqual(len(submitted_channels(events)), 1)


class ExceptionAndRecoveryTests(unittest.TestCase):
    def test_midflight_fixture_exceptions_retain_request_and_events(self):
        class ExplodingFixtures(dict):
            def __getitem__(self, key):
                if key == "success":
                    raise RuntimeError("injected_fixture_error")
                return super().__getitem__(key)

        bad_values = (object(), ExplodingFixtures(load_compute_fixtures()))
        for value in bad_values:
            with self.subTest(kind=type(value).__name__):
                if isinstance(value, dict):
                    fixtures = value
                else:
                    fixtures = load_compute_fixtures()
                    fixtures["success"] = value
                reason, events = run_compute("success", "local_cdp", fixtures)
                self.assertEqual(reason, "paused_unknown")
                self.assertEqual(actions(events), ["select", "submit", "observe"])
                self.assertEqual(events[-1]["status"], "error")
                self.assertEqual(events[-1]["reason"], "adapter_or_fixture_error")
                self.assertEqual(events[-1]["request_state"], "paused_unknown")
                self.assertEqual(events[-1]["connection_action"], "retained")
                self.assertEqual(events[-1]["request_id"], REQUEST)
                self.assertEqual(events[-1]["channel_id"], "local_cdp")
                self.assertIsNone(events[-1]["previous_channel"])
                self.assertFalse(any(r["action"] == "cleanup_check" for r in events))

    def test_exception_after_submission_keeps_prior_events(self):
        class BrokenCleanup(dict):
            def get(self, key, default=None):
                raise RuntimeError("injected_cleanup_error")

        fixtures = load_compute_fixtures()
        fixtures["success"]["cleanup"] = BrokenCleanup()
        reason, events = run_compute("success", "local_bridge", fixtures)
        self.assertEqual(reason, "paused_unknown")
        self.assertEqual(actions(events), ["select", "submit", "observe", "observe"])
        self.assertEqual(events[2]["status"], "succeeded")
        self.assertEqual(events[-1]["status"], "error")
        self.assertEqual(events[-1]["request_state"], "paused_unknown")
        self.assertEqual(events[-1]["connection_action"], "retained")
        self.assertEqual(events[-1]["request_id"], REQUEST)
        self.assertFalse(any(r["action"] == "cleanup_check" for r in events))

    def test_main_keeps_events_when_runner_raises_after_submit(self):
        def exploding(case, first, fixtures, events):
            events.extend([
                {"channel_id": "local_bridge", "status": "ready", "request_state": "ready",
                 "connection_action": "retained", "reason": None, "request_id": REQUEST,
                 "action": "select", "previous_channel": None},
                {"channel_id": "local_bridge", "status": "submitted", "request_state": "running",
                 "connection_action": "retained", "reason": None, "request_id": REQUEST,
                 "action": "submit", "previous_channel": None},
            ])
            raise RuntimeError("injected_runner_error")

        output = io.StringIO()
        with patch.object(offline_demo, "compute", exploding), \
                patch.object(sys, "argv", ["offline_demo.py", "compute", "--scenario", "success"]):
            with redirect_stdout(output):
                code = offline_demo.main()
        self.assertEqual(code, 3)
        body = json.loads(output.getvalue())
        self.assertTrue(body["simulation"])
        self.assertEqual(body["decision"], "blocked")
        self.assertEqual(body["reason"], "paused_unknown")
        self.assertEqual(actions(body["events"]), ["select", "submit", "observe"])
        self.assertEqual(body["events"][-1]["status"], "error")
        self.assertEqual(body["events"][-1]["request_state"], "paused_unknown")
        self.assertEqual(body["events"][-1]["connection_action"], "retained")
        self.assertEqual(body["events"][-1]["request_id"], REQUEST)

    def test_recovery_unclear_receipts_stay_paused_read_only(self):
        prior = {"request_id": REQUEST, "channel_id": "local_cdp", "previous_channel": "local_bridge"}
        unclear = (
            None,
            {},
            {"status": "succeeded", "receipt": "missing", "accepted": True, "terminal": True},
            {"status": "succeeded", "receipt": "stale", "accepted": True, "terminal": True},
            {"status": "succeeded", "receipt": "other", "accepted": True, "terminal": True},
            {"status": "timeout", "receipt": "same"},
            {"status": "connection_lost", "receipt": "same"},
            {"status": "connection_lost", "receipt": "missing"},
            {"status": "succeeded", "receipt": "same", "accepted": False, "terminal": True},
            {"status": "succeeded", "receipt": "same", "accepted": True, "terminal": False},
            {"status": "quota_exhausted", "receipt": "same", "terminal": True},
            {"status": "quota_exhausted", "receipt": "same", "accepted": False, "terminal": False},
            {"status": "unrecognized", "receipt": "same"},
        )
        for receipt in unclear:
            with self.subTest(receipt=receipt):
                events = []
                reason = offline_demo.recover_compute(prior, receipt, events)
                self.assertEqual(reason, "paused_unknown")
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["action"], "receipt_check")
                self.assertEqual(events[0]["request_state"], "paused_unknown")
                self.assertEqual(events[0]["connection_action"], "retained")
                self.assertEqual(events[0]["request_id"], REQUEST)
                self.assertEqual(events[0]["channel_id"], "local_cdp")
                self.assertEqual(events[0]["previous_channel"], "local_bridge")
                self.assertFalse(any(r["action"] in ("select", "submit", "switch_check", "cleanup_check")
                                     for r in events))

    def test_recovery_proven_success_honors_explicit_cleanup_only(self):
        receipt = load_compute_fixtures()["success"]
        prior = {"request_id": REQUEST, "channel_id": "local_bridge", "previous_channel": None}
        events = []
        reason = offline_demo.recover_compute(prior, receipt, events)
        self.assertIsNone(reason)
        self.assertEqual(actions(events), ["receipt_check", "cleanup_check"])
        self.assertEqual(events[0]["status"], "succeeded")
        self.assertEqual(events[0]["request_state"], "succeeded")
        self.assertEqual(events[0]["connection_action"], "retained")
        self.assertEqual(events[-1]["status"], "cleanup_eligible")
        self.assertEqual(events[-1]["connection_action"], "simulated_release")
        self.assertEqual(len(submitted_channels(events)), 0)
        self.assertTrue(all(r["request_id"] == REQUEST for r in events))

    def test_recovery_proven_success_default_denies_missing_cleanup(self):
        base = copy.deepcopy(load_compute_fixtures()["success"])
        base.pop("cleanup")
        partial = copy.deepcopy(load_compute_fixtures()["success"])
        partial["cleanup"].pop("registered")
        for label, receipt in (("no_cleanup_block", base), ("partial_cleanup", partial)):
            with self.subTest(case=label):
                prior = {"request_id": REQUEST, "channel_id": "local_bridge", "previous_channel": None}
                events = []
                reason = offline_demo.recover_compute(prior, receipt, events)
                self.assertEqual(reason, "cleanup_denied")
                self.assertEqual(actions(events), ["receipt_check", "cleanup_check"])
                self.assertEqual(events[-1]["status"], "cleanup_refused")
                self.assertEqual(events[-1]["connection_action"], "retained")
                self.assertEqual(events[-1]["reason"], "ownership_or_approval_missing")
                self.assertFalse(any(r["action"] == "submit" for r in events))

    def test_recovery_proven_termination_does_not_resubmit(self):
        receipt = load_compute_fixtures()["quota"]
        prior = {"request_id": REQUEST, "channel_id": "local_bridge", "previous_channel": None}
        events = []
        reason = offline_demo.recover_compute(prior, receipt, events)
        self.assertIsNone(reason)
        self.assertEqual(actions(events), ["receipt_check"])
        self.assertEqual(events[0]["status"], "quota_exhausted")
        self.assertEqual(events[0]["request_state"], "terminated")
        self.assertEqual(events[0]["connection_action"], "retained")
        self.assertEqual(events[0]["reason"], "existing_receipt_explicit_termination")
        self.assertEqual(events[0]["request_id"], REQUEST)
        self.assertEqual(len(submitted_channels(events)), 0)
        self.assertFalse(any(r["action"] in ("switch_check", "cleanup_check") for r in events))

    def test_recovery_retention_policy_keeps_connection(self):
        receipt = deepcopy_fixture("success")
        receipt["cleanup"]["retention_rule"] = "higher_priority"
        prior = {"request_id": REQUEST, "channel_id": "free_api", "previous_channel": None}
        events = []
        reason = offline_demo.recover_compute(prior, receipt, events)
        self.assertIsNone(reason)
        self.assertEqual(events[-1]["status"], "cleanup_refused")
        self.assertEqual(events[-1]["connection_action"], "retained")
        self.assertEqual(events[-1]["reason"], "retention_policy")
        self.assertFalse(any(r["connection_action"] == "simulated_release" for r in events))

    def test_recovery_bad_state_and_read_error_fail_closed(self):
        for prior in ({}, None, {"request_id": REQUEST}, {"channel_id": "local_bridge"}):
            with self.subTest(prior=prior):
                events = []
                reason = offline_demo.recover_compute(prior, {"status": "succeeded"}, events)
                self.assertEqual(reason, "paused_unknown")
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["status"], "invalid_state")
                self.assertEqual(events[0]["request_state"], "paused_unknown")
                self.assertEqual(events[0]["connection_action"], "retained")

        class BrokenReceipt:
            def keys(self):
                raise RuntimeError("injected_receipt_error")

        prior = {"request_id": REQUEST, "channel_id": "local_bridge", "previous_channel": None}
        events = []
        reason = offline_demo.recover_compute(prior, BrokenReceipt(), events)
        self.assertEqual(reason, "paused_unknown")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "error")
        self.assertEqual(events[0]["reason"], "receipt_read_error")
        self.assertEqual(events[0]["request_state"], "paused_unknown")
        self.assertEqual(events[0]["connection_action"], "retained")
        self.assertEqual(events[0]["request_id"], REQUEST)


def deepcopy_fixture(name):
    return copy.deepcopy(load_compute_fixtures()[name])


class CleanupAuthorizationTests(unittest.TestCase):
    def test_success_fixture_states_all_conditions_explicitly(self):
        cleanup = load_compute_fixtures()["success"]["cleanup"]
        self.assertEqual(cleanup["retention_rule"], "none")
        for name in offline_demo.CLEANUP_REQUIRED:
            self.assertIs(cleanup[name], True)

    def test_every_cleanup_condition_defaults_to_deny(self):
        for name in offline_demo.CLEANUP_REQUIRED:
            for mutation in ("false", "missing", "truthy_non_bool"):
                with self.subTest(condition=name, mutation=mutation):
                    fixtures = load_compute_fixtures()
                    if mutation == "false":
                        fixtures["success"]["cleanup"][name] = False
                    elif mutation == "missing":
                        fixtures["success"]["cleanup"].pop(name)
                    else:
                        fixtures["success"]["cleanup"][name] = "yes"
                    reason, events = run_compute("success", "local_bridge", fixtures)
                    self.assertEqual(reason, "cleanup_denied")
                    self.assertEqual(cleanup_rows(events)[-1]["status"], "cleanup_refused")
                    self.assertEqual(cleanup_rows(events)[-1]["connection_action"], "retained")
                    self.assertEqual(cleanup_rows(events)[-1]["reason"], "ownership_or_approval_missing")
                    self.assertFalse(any(r["connection_action"] == "simulated_release" for r in events))
                    self.assertEqual(len(submitted_channels(events)), 1)

    def test_missing_or_malformed_cleanup_defaults_to_deny(self):
        variants = (
            ("absent", lambda c: c.pop("cleanup")),
            ("null", lambda c: c.__setitem__("cleanup", None)),
            ("list", lambda c: c.__setitem__("cleanup", ["authorized"])),
            ("authorized_only", lambda c: c.__setitem__("cleanup", {"authorized": True})),
            ("empty", lambda c: c.__setitem__("cleanup", {})),
        )
        for name, mutate in variants:
            with self.subTest(variant=name):
                fixtures = load_compute_fixtures()
                mutate(fixtures["success"])
                reason, events = run_compute("success", "local_bridge", fixtures)
                self.assertEqual(reason, "cleanup_denied")
                self.assertEqual(cleanup_rows(events)[-1]["status"], "cleanup_refused")
                self.assertEqual(cleanup_rows(events)[-1]["connection_action"], "retained")
                self.assertFalse(any(r["connection_action"] == "simulated_release" for r in events))

    def test_retention_rules_refuse_cleanup_without_escalation(self):
        for rule in ("shared", "higher_priority"):
            with self.subTest(rule=rule):
                fixtures = load_compute_fixtures()
                fixtures["success"]["cleanup"]["retention_rule"] = rule
                reason, events = run_compute("success", "local_bridge", fixtures)
                self.assertIsNone(reason)
                self.assertEqual(cleanup_rows(events)[-1]["status"], "cleanup_refused")
                self.assertEqual(cleanup_rows(events)[-1]["connection_action"], "retained")
                self.assertEqual(cleanup_rows(events)[-1]["reason"], "retention_policy")
                self.assertFalse(any(r["connection_action"] == "simulated_release" for r in events))

    def test_existing_shared_and_cleanup_denied_overrides(self):
        reason, events = run_compute("shared", "web_direct")
        self.assertIsNone(reason)
        self.assertEqual(cleanup_rows(events)[-1]["status"], "cleanup_refused")
        self.assertEqual(cleanup_rows(events)[-1]["connection_action"], "retained")
        reason, events = run_compute("cleanup-denied", "web_direct")
        self.assertEqual(reason, "cleanup_denied")
        self.assertEqual(cleanup_rows(events)[-1]["status"], "cleanup_refused")
        self.assertEqual(cleanup_rows(events)[-1]["connection_action"], "retained")


class EligibilityAndPoolTests(unittest.TestCase):
    def test_paid_and_invalid_channel_configs_rejected(self):
        base = json.loads((ROOT / "config/channels.example.json").read_text(encoding="utf-8"))
        self.assertEqual(doctor.valid_channels(copy.deepcopy(base))["priority"], list(SEVEN))
        mutations = (
            ("free_only_false", lambda c: c["channels"][0].__setitem__("free_only", False)),
            ("free_only_missing", lambda c: c["channels"][0].pop("free_only")),
            ("paid_adapter", lambda c: c["channels"][0].__setitem__("adapter", "paid")),
            ("paid_id", lambda c: c["channels"][0].update({"id": "paid_api", "kind": "paid_api"})),
            ("extra_paid_channel", lambda c: c["channels"].append({
                "id": "paid_api", "kind": "paid_api", "enabled": True,
                "free_only": False, "adapter": "fixture"})),
            ("missing_channel", lambda c: c["channels"].pop()),
            ("duplicate_priority", lambda c: c.__setitem__("priority", ["local_bridge"] * 7)),
            ("bad_enabled_type", lambda c: c["channels"][0].__setitem__("enabled", 1)),
        )
        for name, mutate in mutations:
            with self.subTest(mutation=name):
                candidate = copy.deepcopy(base)
                mutate(candidate)
                with self.assertRaises(ValueError):
                    doctor.valid_channels(candidate)

    def test_unknown_or_paid_like_status_never_falls_back(self):
        fixtures = load_compute_fixtures()
        fixtures["paid-attempt"] = {"status": "paid_service_response", "receipt": "same",
                                    "accepted": True, "terminal": True}
        reason, events = run_compute("paid-attempt", "local_bridge", fixtures)
        self.assertEqual(reason, "paused_unknown")
        self.assertEqual(submitted_channels(events), ["local_bridge"])
        self.assertEqual(actions(events), ["select", "submit", "observe"])
        self.assertEqual(events[-1]["status"], "unexpected_receipt")
        self.assertEqual(events[-1]["connection_action"], "retained")
        self.assertFalse(any(r["action"] == "cleanup_check" for r in events))

    def test_capability_filtering_and_empty_capability(self):
        reason, events = run_compute("success", "local_bridge", capable=("local_cdp",))
        self.assertIsNone(reason)
        self.assertEqual(submitted_channels(events), ["local_cdp"])
        self.assertEqual(cleanup_rows(events)[-1]["channel_id"], "local_cdp")
        self.assertEqual(cleanup_rows(events)[-1]["connection_action"], "simulated_release")

        reason, events = run_compute("quota", "local_bridge", capable=("local_bridge", "local_runtime"))
        self.assertIsNone(reason)
        self.assertEqual(submitted_channels(events), ["local_bridge", "local_runtime"])

        reason, events = run_compute("success", "local_bridge", capable=())
        self.assertEqual(reason, "no-eligible")
        self.assertEqual(events, [])
        self.assertEqual(len(submitted_channels(events)), 0)

    def test_approval_filtering_and_quota_only_switches_to_approved(self):
        reason, events = run_compute("quota", "local_bridge", approved=("local_bridge", "web_direct"))
        self.assertIsNone(reason)
        self.assertEqual(submitted_channels(events), ["local_bridge", "web_direct"])
        self.assertEqual(cleanup_rows(events)[-1]["channel_id"], "web_direct")
        self.assertEqual(cleanup_rows(events)[-1]["connection_action"], "simulated_release")

        reason, events = run_compute("quota", "local_bridge", approved=("local_bridge",))
        self.assertEqual(reason, "exhausted")
        self.assertEqual(submitted_channels(events), ["local_bridge"])
        self.assertEqual(len(submitted_channels(events)), 1)
        self.assertFalse(any(r["action"] == "cleanup_check" for r in events))
        self.assertFalse(any(r["connection_action"] == "simulated_release" for r in events))
        self.assertTrue(all(r["connection_action"] == "retained" for r in events))

        reason, events = run_compute("success", "local_bridge", approved=())
        self.assertEqual(reason, "no-eligible")
        self.assertEqual(events, [])
        self.assertEqual(len([r for r in events if r["action"] == "submit"]), 0)

    def test_exhausted_order_and_actual_submit_counts(self):
        for first in SEVEN:
            with self.subTest(first=first):
                reason, events = run_compute("exhausted", first)
                self.assertEqual(reason, "exhausted")
                submits = [r for r in events if r["action"] == "submit"]
                self.assertEqual(len(submits), 7)
                self.assertEqual(tuple(r["channel_id"] for r in submits), EXPECTED_ORDERS[first])
                self.assertEqual(len(set(submitted_channels(events))), 7)
                quota_rows = [r for r in events if r["status"] == "quota_exhausted"]
                self.assertEqual(len(quota_rows), 7)
                self.assertEqual(tuple(r["channel_id"] for r in quota_rows), EXPECTED_ORDERS[first])
                self.assertTrue(all(r["connection_action"] == "retained" for r in events))
                self.assertFalse(any(r["action"] == "cleanup_check" for r in events))
                self.assertFalse(any(r["connection_action"] == "simulated_release" for r in events))

    def test_no_eligible_has_distinct_reason_and_zero_submissions(self):
        reason, events = run_compute("no-eligible", "local_runtime")
        self.assertEqual(reason, "no-eligible")
        self.assertEqual(events, [])
        self.assertEqual(len([r for r in events if r["action"] == "submit"]), 0)

    def test_cli_contract_for_all_scenarios(self):
        table = {
            "success": (0, None, ["local_bridge"], 1),
            "quota": (0, None, ["local_bridge", "local_cdp"], 2),
            "shared": (0, None, ["local_bridge"], 1),
            "cleanup-denied": (3, "cleanup_denied", ["local_bridge"], 1),
            "missing": (3, "paused_unknown", ["local_bridge"], 1),
            "stale": (3, "paused_unknown", ["local_bridge"], 1),
            "unknown": (3, "paused_unknown", ["local_bridge"], 1),
            "disconnected": (3, "paused_unknown", ["local_bridge"], 1),
            "permission": (3, "permission_denied", ["local_bridge"], 1),
            "contradiction": (3, "paused_unknown", ["local_bridge"], 1),
            "quota-unconfirmed": (3, "paused_unknown", ["local_bridge"], 1),
            "workspace-conflict": (3, "workspace-conflict", [], 0),
            "switch-failed": (3, "switch-failed", ["local_bridge"], 1),
            "exhausted": (3, "exhausted", list(SEVEN), 7),
            "no-eligible": (3, "no-eligible", [], 0),
        }
        for name, (code, reason, submitted, submit_count) in table.items():
            with self.subTest(scenario=name):
                actual_code, body = run_cli("compute", "--first", "local_bridge", "--scenario", name)
                self.assertEqual(actual_code, code)
                self.assertTrue(body["simulation"])
                self.assertEqual(body["decision"], "completed" if code == 0 else "blocked")
                self.assertEqual(body["reason"], reason)
                self.assertEqual(submitted_channels(body["events"]), submitted)
                self.assertEqual(len([r for r in body["events"] if r["action"] == "submit"]), submit_count)
                if code != 0:
                    self.assertTrue(all(r["connection_action"] == "retained" for r in body["events"]))


if __name__ == "__main__":
    unittest.main()
