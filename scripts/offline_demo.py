import argparse
import json
import sys

sys.dont_write_bytecode = True
from doctor import CHANNELS, load, models, valid_channels
from layout import ROOT, within

CLEANUP_REQUIRED = ("exclusive", "registered", "ownership_matches",
                    "no_open_requests", "authorized")


def _cleanup_result(raw, case=None):
    raw = raw if isinstance(raw, dict) else {}
    flags = {name: raw.get(name) is True for name in CLEANUP_REQUIRED}
    retention = raw.get("retention_rule", "none")
    if case == "shared":
        retention = "shared"
    elif case == "cleanup-denied":
        flags["authorized"] = False
    retained = retention not in (None, "", "none")
    return all(flags.values()) and not retained, retained


def compute(case, first, fixtures, events, *, approved=None, capable=None):
    config = valid_channels(load(within(ROOT, "config/channels.example.json")))
    rows = {row["id"]: row for row in config["channels"]}
    ordering = [first, *(name for name in config["priority"] if name != first)] if first else config["priority"]
    approved = set() if case == "no-eligible" else set(CHANNELS) if approved is None else set(approved)
    capable = set(CHANNELS) if capable is None else set(capable)
    request = "fixture-request-24"
    active = None
    attempted = False
    for channel in ordering:
        row = rows[channel]
        if not (row["enabled"] and row["free_only"] and channel in approved and channel in capable):
            continue
        attempted = True

        def record(status, state, connection="retained", reason=None, action="observe"):
            events.append({"channel_id": channel, "status": status, "request_state": state,
                           "connection_action": connection, "reason": reason, "request_id": request,
                           "action": action, "previous_channel": active})

        if case == "workspace-conflict" or (active and case == "switch-failed"):
            record("blocked", "paused", reason=case, action="switch_check")
            return case
        record("ready", "ready", action="select")
        record("submitted", "running", action="submit")
        try:
            outcome = case
            if case in ("exhausted", "switch-failed"):
                outcome = "quota"
            elif case == "quota" and active:
                outcome = "success"
            elif case in ("shared", "cleanup-denied", "success"):
                outcome = "success"
            reply = dict(fixtures[outcome])
            status = reply.get("status")
            if status == "timeout" or reply.get("receipt") != "same":
                record(status if isinstance(status, str) else "unknown",
                       "paused_unknown", reason="unconfirmed_receipt")
                return "paused_unknown"
            if status == "connection_lost":
                record("connection_lost", "paused_unknown", reason="connection_lost")
                return "paused_unknown"
            if status == "permission_denied":
                record("permission_denied", "paused", reason="permission_denied")
                return "permission_denied"
            if status == "quota_exhausted":
                if reply.get("accepted") is False and reply.get("terminal") is True:
                    record("quota_exhausted", "terminated", reason="proved_not_accepted")
                    active = channel
                    continue
                record("unexpected_receipt", "paused_unknown",
                       reason="unconfirmed_terminal_state")
                return "paused_unknown"
            if status == "succeeded" and reply.get("accepted") is True and reply.get("terminal") is True:
                record("succeeded", "succeeded", reason="same_request_terminal_receipt")
                eligible, retained = _cleanup_result(reply.get("cleanup"), case)
                record("cleanup_eligible" if eligible else "cleanup_refused", "succeeded",
                       "simulated_release" if eligible else "retained",
                       "authorized_owned_terminal" if eligible else
                       ("retention_policy" if retained else "ownership_or_approval_missing"),
                       "cleanup_check")
                if eligible or retained:
                    return None
                return "cleanup_denied"
            record("unexpected_receipt", "paused_unknown", reason="unconfirmed_terminal_state")
            return "paused_unknown"
        except Exception:
            record("error", "paused_unknown", reason="adapter_or_fixture_error")
            return "paused_unknown"
    return "exhausted" if attempted else "no-eligible"


def recover_compute(prior, receipt, events, *, cleanup=None):
    prior = prior if isinstance(prior, dict) else {}
    request = prior.get("request_id")
    channel = prior.get("channel_id")
    previous = prior.get("previous_channel")

    def record(status, state, connection="retained", reason=None, action="receipt_check"):
        events.append({"channel_id": channel, "status": status, "request_state": state,
                       "connection_action": connection, "reason": reason, "request_id": request,
                       "action": action, "previous_channel": previous})

    if not isinstance(request, str) or not request or not isinstance(channel, str) or not channel:
        record("invalid_state", "paused_unknown", reason="recovery_state_missing")
        return "paused_unknown"
    if receipt is None:
        record("missing", "paused_unknown", reason="receipt_unconfirmed")
        return "paused_unknown"
    try:
        reply = dict(receipt)
        status = reply.get("status")
        if status == "timeout" or reply.get("receipt") != "same":
            record(status if isinstance(status, str) else "unknown",
                   "paused_unknown", reason="receipt_unconfirmed")
            return "paused_unknown"
        if status == "connection_lost":
            record("connection_lost", "paused_unknown", reason="connection_lost")
            return "paused_unknown"
        if status == "permission_denied":
            record("permission_denied", "paused", reason="permission_denied")
            return "permission_denied"
        if status == "quota_exhausted":
            if reply.get("accepted") is False and reply.get("terminal") is True:
                record("quota_exhausted", "terminated",
                       reason="existing_receipt_explicit_termination")
                return None
            record("unexpected_receipt", "paused_unknown",
                   reason="unconfirmed_terminal_state")
            return "paused_unknown"
        if status == "succeeded" and reply.get("accepted") is True and reply.get("terminal") is True:
            record("succeeded", "succeeded", reason="existing_receipt_terminal")
            raw_cleanup = cleanup if cleanup is not None else reply.get("cleanup")
            eligible, retained = _cleanup_result(raw_cleanup)
            record("cleanup_eligible" if eligible else "cleanup_refused", "succeeded",
                   "simulated_release" if eligible else "retained",
                   "authorized_owned_terminal" if eligible else
                   ("retention_policy" if retained else "ownership_or_approval_missing"),
                   "cleanup_check")
            if eligible or retained:
                return None
            return "cleanup_denied"
        record("unexpected_receipt", "paused_unknown", reason="unconfirmed_terminal_state")
        return "paused_unknown"
    except Exception:
        record("error", "paused_unknown", reason="receipt_read_error")
        return "paused_unknown"


EVIDENCE_ROLES = ("developer", "tester", "reviewer", "ci")
APPROVAL_KEYS = ("approver", "scope", "version", "timestamp")


def _approval_record(name, approvals, overrides):
    record = approvals.get(name) if isinstance(approvals, dict) else None
    if not isinstance(record, dict):
        return record
    result = dict(record)
    changes = overrides.get("approval_changes")
    if isinstance(changes, dict) and isinstance(changes.get(name), dict):
        result.update(changes[name])
    versions = overrides.get("approval_version")
    if isinstance(versions, dict) and name in versions:
        result["version"] = versions[name]
    return result


def _valid_approval(record, scope, version, approved_sha=None):
    if not isinstance(record, dict):
        return False
    if any(not isinstance(record.get(key), str) or not record.get(key, "").strip()
           for key in APPROVAL_KEYS):
        return False
    if record["scope"] != scope or record["version"] != version:
        return False
    if approved_sha is not None and record.get("approved_sha") != approved_sha:
        return False
    return True


def _evidence_records(scenario, overrides):
    base = scenario.get("evidence")
    records = {}
    for role in EVIDENCE_ROLES:
        raw = base.get(role) if isinstance(base, dict) else None
        records[role] = dict(raw) if isinstance(raw, dict) else {}
    override = overrides.get("evidence")
    if isinstance(override, str):
        for record in records.values():
            record["version"] = override
    elif isinstance(override, dict):
        for role, change in override.items():
            if role not in records:
                continue
            if isinstance(change, dict):
                records[role].update(change)
            elif isinstance(change, str):
                records[role]["version"] = change
    return records


def _valid_evidence(record, version):
    if not isinstance(record, dict):
        return False
    if record.get("version") != version:
        return False
    if any(not isinstance(record.get(key), str) or not record.get(key, "").strip()
           for key in ("session_id", "command", "conclusion")):
        return False
    if type(record.get("exit_code")) is not int or record["exit_code"] != 0:
        return False
    return record["conclusion"] == "passed"


def github(case, fixtures, events):
    scenario = load(within(ROOT, "examples/github/scenario.json"))
    overrides = fixtures[case]
    v1, v2, v3 = scenario["versions"]
    sessions = scenario["sessions"]
    approvals = scenario.get("approvals", {})

    def step(number, status, version, **evidence):
        events.append({"step": number, "status": status, "version": version,
                       "repository": scenario["repository"], "issue": scenario["issue"], **evidence})

    implementation = _approval_record("implementation", approvals, overrides)
    if not _valid_approval(implementation, "implementation", scenario["baseline"]) or not sessions.get("developer"):
        return "implementation_approval_missing"
    step(1, "implementation_approved", scenario["baseline"], assignee=sessions["developer"],
         approval=implementation)
    step(2, "worktree_ready", scenario["baseline"], branch=scenario["branch"])
    step(3, "commit_frozen", v1, path="docs/counter.md")
    step(4, "pull_request_open", v1, pr=scenario["pr"])
    step(5, "ci_failed_merge_blocked", v1, check="counter label assertion")
    if not overrides.get("ci_fixed", True):
        return "ci_still_failing"
    step(5, "ci_fix_frozen", v2, change="match the reset label expected by the fixture")
    step(6, "review_requested_change", v2, finding="button label requires context")
    step(6, "review_fix_frozen", v3, change="clarify the reset button label")
    evidence = _evidence_records(scenario, overrides)
    if any(not _valid_evidence(evidence[role], v3) for role in EVIDENCE_ROLES):
        return "stale_evidence"
    if overrides.get("review_open"):
        return "unresolved_review"
    session_ids = [evidence[role].get("session_id") for role in EVIDENCE_ROLES]
    if (not overrides.get("independent", True)
            or len(set(sessions.values())) != 3
            or len(set(session_ids)) != 4
            or any(evidence[role]["session_id"] != sessions.get(role)
                   for role in ("developer", "tester", "reviewer"))):
        return "independent_session_missing"
    step(6, "same_version_verified", v3, ci="passed", test="passed",
         review="passed", sessions=sessions, evidence=evidence)
    merge_approval = _approval_record("merge", approvals, overrides)
    if not overrides.get("merge", True) or not merge_approval:
        return "merge_approval_missing"
    if not _valid_approval(merge_approval, "merge", v3,
                           approved_sha=scenario["merge_commit"]):
        return "merge_approval_stale"
    step(7, "merged", v3, pr=scenario["pr"], commit=scenario["merge_commit"],
         approval=merge_approval)
    release_approval = _approval_record("release", approvals, overrides)
    if not overrides.get("release", True) or not release_approval:
        return "release_approval_missing"
    if not _valid_approval(release_approval, "release", v3):
        return "release_approval_stale"
    step(7, "released", v3, tag=scenario["tag"], commit=scenario["merge_commit"],
         approval=release_approval)
    if overrides.get("revert_conflict"):
        step(8, "revert_stopped", v3, recovery="git revert --abort")
        return "revert_conflict"
    step(8, "revert_pr_verified", "demo-r4", pr=scenario["rollback_pr"],
         reverts=scenario["merge_commit"], ci="passed", test="passed", review="passed", sessions=sessions)
    rollback_merge = _approval_record("rollback_merge", approvals, overrides)
    corrective_release = _approval_record("corrective_release", approvals, overrides)
    if not rollback_merge:
        return "rollback_merge_approval_missing"
    if not _valid_approval(rollback_merge, "rollback_merge", "demo-r4"):
        return "rollback_merge_approval_stale"
    if not corrective_release:
        return "corrective_release_approval_missing"
    if not _valid_approval(corrective_release, "corrective_release", "demo-r4"):
        return "corrective_release_approval_stale"
    prior_approvers = {
        record.get("approver") for record in (implementation, merge_approval, release_approval)
        if isinstance(record, dict)
    }
    rollback_approver = rollback_merge.get("approver")
    corrective_approver = corrective_release.get("approver")
    if (rollback_approver == corrective_approver
            or rollback_approver in prior_approvers or corrective_approver in prior_approvers):
        return "approval_reused"
    step(8, "revert_merged", "demo-r4", pr=scenario["rollback_pr"],
         commit=scenario["merge_commit"], approval=rollback_merge)
    step(8, "corrective_released", "demo-r4", tag="v0.1.2",
         approval=corrective_release)
    step(8, "revert_merged_corrective_release", "demo-r4", tag="v0.1.2")
    return None


def approvals(case, fixtures, events):
    record = fixtures[case]
    events.append({"action": "register", "candidate": "scratch/fixture.txt", "day": 0})
    if record["days"] < 3:
        events.append({"action": "waiting", "day": record["days"]})
        return None
    events.append({"action": "reminder_due", "day": record["days"]})
    for condition, reason in ((record.get("protected"), "protected_artifact"),
                              (record.get("changed"), "candidate_changed"),
                              (not record.get("confirmed"), "confirmation_missing")):
        if condition:
            events.append({"action": "retain", "reason": reason})
            return reason
    events.append({"action": "simulated_recycle", "candidate": "scratch/fixture.txt"})
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("module", choices=("compute", "github", "approvals"))
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--first", choices=CHANNELS)
    parser.add_argument("--models")
    args = parser.parse_args()
    events = []
    try:
        fixtures = load(within(ROOT, "examples/github/fixtures/offline.json"))
        if args.models:
            models(ROOT, args.models)
        if args.module == "compute":
            cases = set(fixtures["compute"]) | {
                "shared", "cleanup-denied", "exhausted", "no-eligible",
                "workspace-conflict", "switch-failed",
            }
            if args.scenario not in cases:
                raise ValueError()
            reason = compute(args.scenario, args.first, fixtures["compute"], events)
        else:
            if args.first or args.scenario not in fixtures[args.module]:
                raise ValueError()
            runner = github if args.module == "github" else approvals
            reason = runner(args.scenario, fixtures[args.module], events)
    except Exception:
        submitted = [row for row in events if row.get("action") == "submit"]
        if submitted:
            last = submitted[-1]
            events.append({"channel_id": last.get("channel_id"), "status": "error",
                           "request_state": "paused_unknown",
                           "connection_action": "retained",
                           "reason": "exception_retained", "request_id": last.get("request_id"),
                           "action": "observe", "previous_channel": last.get("previous_channel")})
            print(json.dumps({"simulation": True, "decision": "blocked",
                              "reason": "paused_unknown", "events": events}))
            return 3
        print(json.dumps({"simulation": True, "decision": "invalid",
                          "reason": "invalid_fixture_or_input"}))
        return 2
    print(json.dumps({"simulation": True, "decision": "blocked" if reason else "completed",
                      "reason": reason, "events": events}))
    return 3 if reason else 0


if __name__ == "__main__":
    raise SystemExit(main())
