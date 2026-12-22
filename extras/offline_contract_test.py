"""Offline simulation only; no real Orca, gateway, model or persisted ledger."""
from dataclasses import dataclass, replace
from collections import Counter
import json
from copy import deepcopy
from types import MemberDescriptorType, GetSetDescriptorType

class Hold(Exception):
    pass

@dataclass(frozen=True)
class Context:
    project: str = "P51"
    task: str = "T51"
    dispatch: str = "D51"
    role: str = "developer"
    version: str = "v1"
    artifact: str = "a1"

@dataclass(frozen=True)
class Rule:
    context: Context
    text: str
    expires: int = 120

class World:
    def __init__(self):
        self.now = 100
        self.current = Context()
        self.rules = {role: Rule(replace(self.current, role=role), "rules:" + role)
                      for role in ("developer", "tester", "reviewer")}
        self.permissions = {"execute", "close", "complete"}
        self.count = Counter()
        self.events = []
        self.receipts = {}
        self.used = set()
        self.inject_mode = "ok"
        self.gateway = "verified"
        self.occupied = True
        self.enabled = True
        self.ledger = {}
        self.recorded = {}
        self.expected = {"D51"}
        self.evidence = {}
        self.executions = set()
        self.authority = SimulatedAuthority(self)
        self.executor = Executor(self)

    def hit(self, event):
        self.events.append(event)
        self.count[event] += 1

    def binding(self, ctx):
        if ctx != replace(self.current, role=ctx.role) or ctx.role not in ("developer", "tester", "reviewer"):
            raise Hold("binding mismatch")

    def validate(self, ctx, action):
        self.hit("validate")
        if action not in ("execute", "close", "complete"):
            raise Hold("unknown action")
        if not self.enabled:
            raise Hold("manual fallback; automatic guarantee disabled")
        self.binding(ctx)
        rule = self.rules.get(ctx.role)
        if rule is None:
            raise Hold("missing rules")
        if rule.context != ctx or not rule.text:
            raise Hold("stale rules or missing content")
        if self.now >= rule.expires:
            raise Hold("expired")
        if action not in self.permissions:
            raise Hold("missing approval")
        if self.gateway != "verified":
            raise Hold("gateway " + self.gateway + "; preserve occupancy")
        return rule

    def inject(self, rule, action):
        if action not in ("execute", "close", "complete"):
            raise Hold("unknown action")
        self.hit("inject")
        if self.inject_mode != "ok":
            raise Hold("delivery " + self.inject_mode)
        # Receiver stores actual text; no model assertion is consulted.
        capability = object()
        self.receipts[capability] = (rule.context, rule.text, rule.expires, action)
        return capability

    def authorize(self, ctx, action, capability):
        rule = self.validate(ctx, action)
        if type(capability) is not object:
            raise Hold("invalid credential type")
        receipt = self.receipts.get(capability)
        if capability in self.used or receipt != (ctx, rule.text, rule.expires, action):
            raise Hold("missing, forged, stale or reused delivery")
        return rule

    def entry(self, ctx=None, action="execute", kind="operation", claimed_read=None):
        # complete has its own payload-bearing admitted method, not an entry route.
        if action not in ("execute", "close"):
            raise Hold("unknown action")
        if kind == "qa":
            self.hit("qa")
            return "ordinary answer; no operation admission"
        ctx = ctx or self.current
        rule = self.validate(ctx, action)
        capability = self.inject(rule, action)
        if action == "execute":
            return self.executor.execute(ctx, capability)
        if action == "close":
            return self.executor.close(ctx, capability)
        raise Hold("unknown action")

    def complete(self, dispatch, fields, ctx=None, capability=None):
        ctx = ctx or self.current
        try:
            self.authorize(ctx, "complete", capability)
            return self._record(dispatch, fields, ctx)
        finally:
            if type(capability) is object and capability in self.receipts:
                self.used.add(capability)

    def _record(self, dispatch, fields, ctx):
        self.hit("completion")
        if dispatch != ctx.dispatch or ctx not in self.executions:
            raise Hold("no admitted execution")
        if type(fields) is not dict or not fields or not set(fields) <= {"model", "tokens"}:
            raise Hold("empty or invalid completion")
        if any((k == "model" and v is not None and type(v) is not str) or
               (k == "tokens" and v is not None and (type(v) is not int or v < 0))
               for k, v in fields.items()):
            raise Hold("invalid completion values")
        if dispatch not in self.expected:
            raise Hold("unexpected dispatch")
        old = self.ledger.get(dispatch)
        if old is None:
            self.ledger[dispatch] = dict(fields)
            self.recorded[dispatch] = (ctx, dict(fields))
            self.hit("record")
            return
        for key, value in fields.items():
            if old.get(key) is not None and value is not None and old[key] != value:
                raise Hold("usage conflict")
        for key, value in fields.items():
            if value is not None:
                old[key] = value
        self.recorded[dispatch] = (ctx, dict(old))

class Executor:
    """Authoritative fake boundary: every business method revalidates admission."""
    def __init__(self, world):
        self.w = world

    def execute(self, ctx, capability=None):
        try:
            self.w.authorize(ctx, "execute", capability)
            self.w.executions.add(ctx)
            self.w.hit("execute")
            return "executed"
        finally:
            if type(capability) is object and capability in self.w.receipts:
                self.w.used.add(capability)

    def close(self, ctx, capability=None, force=False):
        try:
            if force:
                raise Hold("administrator bypass unsupported in simulation")
            self.w.authorize(ctx, "close", capability)
            if set(self.w.ledger) != self.w.expected:
                raise Hold("missing completion")
            if (ctx not in self.w.executions or any(not record for record in self.w.ledger.values())
                or any(self.w.recorded.get(d) != (replace(ctx, dispatch=d), record)
                       for d, record in self.w.ledger.items())):
                raise Hold("empty completion or missing execution")
            self.w.authority.verify(ctx, self.w.evidence)
            self.w.used.add(capability)
            self.w.hit("close")
            return "closed"
        finally:
            if type(capability) is object and capability in self.w.receipts:
                self.w.used.add(capability)


class SimulatedAuthority:
    """Trusted in-process runner; references are capabilities, never self-reported strings."""
    roles = ("developer", "tester", "reviewer")

    def __init__(self, world):
        self.world = world
        self.sessions = {r: object() for r in self.roles}
        self.issued = {}

    def run(self, role, ctx):
        if role not in self.sessions:
            raise Hold("unknown trusted role")
        w = self.world
        w.validate(replace(ctx, role=role), "close")
        # Each fixed fake runner computes its own observation, rather than accepting a result.
        checks = {
            "developer": ctx in w.executions,
            "tester": bool(w.ledger.get(ctx.dispatch)) and ctx in w.executions,
            "reviewer": set(w.ledger) == w.expected and ctx in w.executions,
        }
        capability = object()
        self.issued[capability] = (replace(ctx, role=role), self.sessions[role],
                              "PASS" if checks[role] else "FAIL")
        return capability

    def verify(self, ctx, evidence):
        if type(evidence) is not dict or set(evidence) != set(self.roles):
            raise Hold("missing independent evidence")
        sessions = []
        for role in self.roles:
            capability = evidence[role]
            if type(capability) is not object or capability not in self.issued:
                raise Hold("untrusted evidence")
            bound, session, result = self.issued[capability]
            if bound != replace(ctx, role=role) or session is not self.sessions[role] or result != "PASS":
                raise Hold("evidence binding, identity or result mismatch")
            sessions.append(session)
        if len(set(sessions)) != 3:
            raise Hold("sessions not independent")

def evidence_state(value):
    """Freeze synthetic evidence without coercing invalid inputs to a dictionary.
    Retain capability identity, container types, nested content and cycles.
    Unknown synthetic objects retain identity, instance attributes and native slots.
    This is not a sandbox for hostile Python equality/descriptor implementations.
    """
    seen = {}

    def freeze(item):
        cls = type(item)
        if cls in (type(None), bool, int, float, str, bytes):
            return (cls, item)
        if cls is object:
            return (cls, id(item))
        marker = id(item)
        if marker in seen:
            return ("reference", seen[marker])
        seen[marker] = len(seen)
        if issubclass(cls, dict):
            body = tuple((freeze(k), freeze(v)) for k, v in dict.items(item))
        elif issubclass(cls, list):
            body = tuple(freeze(v) for v in list.__iter__(item))
        elif issubclass(cls, tuple):
            body = tuple(freeze(v) for v in tuple.__iter__(item))
        elif issubclass(cls, (set, frozenset)):
            # Keep iteration identity order; unchanged sets have stable iteration
            # within this process. No external serialization is claimed.
            body = tuple(freeze(v) for v in item)
        elif issubclass(cls, bytearray):
            body = bytes(item)
        else:
            body = ("opaque", marker)
        # Inspect class storage descriptors, not arbitrary instance attributes.
        # Calling native descriptors directly bypasses properties/__getattribute__.
        attrs = None
        slots = []
        for owner in type.__getattribute__(cls, "__mro__"):
            namespace = type.__getattribute__(owner, "__dict__")
            dictionary = namespace.get("__dict__")
            if attrs is None and type(dictionary) is GetSetDescriptorType:
                attrs = GetSetDescriptorType.__get__(dictionary, item, cls)
            for name, descriptor in namespace.items():
                if type(descriptor) is MemberDescriptorType:
                    try:
                        value = MemberDescriptorType.__get__(descriptor, item, cls)
                    except AttributeError:
                        state = ("unassigned",)
                    else:
                        state = ("assigned", freeze(value))
                    slots.append((owner, name, state))
        return (cls, body, freeze(attrs) if attrs is not None else None, tuple(slots))

    return freeze(value)


def snapshot(w):
    # Delivery attempts and used-token invalidation are monotonic security metadata.
    # Preserve object capability identity; deepcopy would manufacture different keys.
    return ((deepcopy(w.ledger), deepcopy(w.recorded)), set(w.executions), evidence_state(w.evidence),
            dict(w.rules), set(w.permissions), w.current, w.occupied,
            w.gateway, w.enabled, set(w.expected), (w.now, w.inject_mode),
            dict(w.receipts), dict(w.authority.issued), dict(w.authority.sessions),
            tuple(w.count[k] for k in ("execute", "close", "record")),
            set(w.used))

def reject(w, call):
    before = snapshot(w)
    try:
        call()
    except Hold as exc:
        after = snapshot(w)
        assert before[:11] == after[:11], "business state changed"
        # Newly delivered receipts are allowed only when bound to current rules/action.
        for capability, receipt in after[11].items():
            if capability not in before[11]:
                ctx, text, expires, action = receipt
                assert type(capability) is object and action in ("execute", "complete", "close")
                assert w.rules[ctx.role] == Rule(ctx, text, expires)
        assert all(after[11].get(k) == v for k, v in before[11].items()), "receipt mutated"
        assert before[12:15] == after[12:15], "trusted evidence or business counters changed"
        assert before[15] <= after[15] <= before[15] | set(after[11]), "invalid credential consumption"
        w.hit("rejected")
        return str(exc)
    raise AssertionError("unsafe acceptance")

def record_fixture(w, dispatch, fields):
    # Explicit successful setup, not a production bypass.
    if w.current not in w.executions:
        w.entry()
    capability = w.inject(w.validate(w.current, "complete"), "complete")
    w.complete(dispatch, fields, capability=capability)
    w.evidence = {r: w.authority.run(r, w.current) for r in w.authority.roles}


def run():
    results = []
    def case(name, test):
        w = World()
        detail = test(w)
        assert all(w.count[k] == 0 for k in ("socket", "subprocess", "stop", "retry", "release"))
        results.append({"scenario": name, "result": "PASS",
                        "counts": dict(sorted(w.count.items())), "detail": detail})

    def normal(w):
        w.entry()
        assert w.events[:4] == ["validate", "inject", "validate", "execute"]
        record_fixture(w, "D51", {"model": None, "tokens": None})
        record_fixture(w, "D51", {"model": None, "tokens": None})
        assert w.ledger["D51"]["tokens"] is None
        w.entry(action="close")
        assert (w.count["execute"], w.count["record"], w.count["close"]) == (1, 1, 1)
        return "automatic selection and body delivery; duplicate completion idempotent"
    case("normal_and_skip_voluntary_read", normal)

    def qa(w):
        w.rules.clear()
        assert w.entry(kind="qa") and w.count["validate"] == w.count["inject"] == 0
        assert w.count["execute"] == 0
        return "ordinary QA exempt without admission"
    case("ordinary_qa", qa)
    def selection(w, role):
        ctx = replace(w.current, role=role)
        w.entry(ctx)
        assert list(w.receipts.values())[0][1] == "rules:" + role
        assert w.count["execute"] == 1
        return "actual role-specific body delivered"
    for role in ("developer", "tester", "reviewer"):
        case("select_role_" + role, lambda w, r=role: selection(w, r))
    case("missing_content", lambda w: (
        w.rules.__setitem__("developer", replace(w.rules["developer"], text="")),
        reject(w, lambda: w.entry()))[1])

    def mutate_reject(name, mutate, call=None):
        def test(w):
            mutate(w)
            return reject(w, lambda: call(w) if call else w.entry())
        case(name, test)

    mutate_reject("missing_rule", lambda w: w.rules.pop("developer"))
    mutate_reject("missing_approval", lambda w: w.permissions.clear())
    for mode in ("failure", "timeout", "path_only", "missing_ack"):
        mutate_reject("injection_" + mode, lambda w, m=mode: setattr(w, "inject_mode", m))
    mutate_reject("expired_rule", lambda w: setattr(w, "now", 120))
    mutate_reject("changed_rule_version", lambda w: w.rules.__setitem__(
        "developer", replace(w.rules["developer"], context=replace(w.current, version="v2"))))
    for field in ("project", "task", "dispatch", "role", "version", "artifact"):
        case("wrong_" + field, lambda w, f=field: reject(w, lambda: w.entry(replace(w.current, **{f: "wrong"}))))
    case("forged_read_and_missing_rule", lambda w: (
        w.rules.clear(), reject(w, lambda: w.entry(claimed_read=True)))[1])
    case("status_path_only", lambda w: reject(w, lambda: w.executor.execute(w.current, "rules.md; status received")))
    case("direct_execute", lambda w: reject(w, lambda: w.executor.execute(w.current)))
    case("direct_close", lambda w: reject(w, lambda: w.executor.close(w.current)))
    case("forged_delivery", lambda w: reject(w, lambda: w.executor.execute(w.current, object())))
    case("forced_close", lambda w: reject(w, lambda: w.executor.close(w.current, force=True)))

    def stale(w, mutation):
        capability = w.inject(w.validate(w.current, "execute"), "execute")
        mutation(w)
        return reject(w, lambda: w.executor.execute(w.current, capability))
    case("expire_after_delivery", lambda w: stale(w, lambda w: setattr(w, "now", 120)))
    case("change_version_after_delivery", lambda w: stale(w, lambda w: setattr(w, "current", replace(w.current, version="v2"))))
    case("revoke_after_delivery", lambda w: stale(w, lambda w: w.permissions.clear()))
    case("change_body_after_delivery", lambda w: stale(w, lambda w: w.rules.__setitem__("developer", replace(w.rules["developer"], text="changed"))))

    def replay(w):
        capability = w.inject(w.validate(w.current, "execute"), "execute")
        w.executor.execute(w.current, capability)
        return reject(w, lambda: w.executor.execute(w.current, capability))
    case("replay_delivery", replay)
    case("missing_completion", lambda w: reject(w, lambda: w.entry(action="close")))

    def closing(w, mutation):
        record_fixture(w, "D51", {"model": None, "tokens": None})
        mutation(w)
        return reject(w, lambda: w.entry(action="close"))
    case("missing_expected_dispatch", lambda w: closing(w, lambda w: w.expected.add("D52")))
    case("missing_evidence", lambda w: closing(w, lambda w: w.evidence.pop("tester")))
    case("stale_evidence", lambda w: closing(w, lambda w: w.evidence.__setitem__("tester", ("v0", "a1", "test"))))
    case("shared_session", lambda w: closing(w, lambda w: w.evidence.update({r: ("v1", "a1", "same") for r in w.evidence})))

    def usage(w):
        record_fixture(w, "D51", {"model": None, "tokens": None})
        record_fixture(w, "D51", {"model": "fake-model"})
        assert w.ledger["D51"] == {"model": "fake-model", "tokens": None}
        msg = reject(w, lambda: record_fixture(w, "D51", {"model": "conflict", "tokens": 10}))
        assert w.ledger["D51"]["tokens"] is None
        return msg
    case("late_usage_and_conflict", usage)
    case("unexpected_completion", lambda w: reject(w, lambda: w.complete("foreign", {})))
    for state in ("missing", "expired", "wrong_task", "unknown"):
        def gateway(w, s=state):
            w.gateway = s
            reason = reject(w, lambda: w.entry())
            assert w.occupied
            return reason
        case("gateway_" + state, gateway)
    mutate_reject("fallback_disabled", lambda w: setattr(w, "enabled", False))
    case("fallback_after_delivery", lambda w: stale(w, lambda w: setattr(w, "enabled", False)))

    def control(w):
        # Deliberately unprotected fake boundary. The SAME rejection oracle must detect it.
        def unsafe():
            w.hit("execute")
        try:
            reject(w, unsafe)
        except AssertionError as exc:
            assert str(exc) == "unsafe acceptance" and w.count["execute"] == 1
            w.hit("control_detected")
            return "negative control detected unsafe business effect"
        raise AssertionError("oracle failed to detect unprotected control")
    case("unprotected_control", control)

    def cross_action(w, source, target):
        record_fixture(w, "D51", {"tokens": None})
        capability = w.inject(w.validate(w.current, source), source)
        method = getattr(w.executor, target)
        reason = reject(w, lambda: method(w.current, capability))
        assert w.count["execute"] == 1 and w.count["close"] == 0
        return reason
    case("regression_execute_token_cannot_close", lambda w: cross_action(w, "execute", "close"))
    case("regression_close_token_cannot_execute", lambda w: cross_action(w, "close", "execute"))

    def failed_close(w):
        capability = w.inject(w.validate(w.current, "close"), "close")
        reject(w, lambda: w.executor.close(w.current, capability))
        assert capability in w.used
        record_fixture(w, "D51", {"tokens": None})
        reject(w, lambda: w.executor.close(w.current, capability))
        assert w.count["close"] == 0
        w.entry(action="close")
        assert w.count["close"] == 1 and w.count["inject"] == 4
        return "failed close invalidates old token; fresh admission closes once"
    case("regression_failed_close_requires_readmission", failed_close)

    def unknown(w):
        w.permissions.add("delete")
        reject(w, lambda: w.entry(action="delete"))
        reject(w, lambda: w.validate(w.current, "delete"))
        reject(w, lambda: w.inject(w.rules["developer"], "delete"))
        assert not w.receipts and w.count["inject"] == 0
        return "unknown action rejected at entry, validation and delivery; no receipt"
    case("regression_unknown_action_no_receipt", unknown)

    def positive_actions(w):
        capability = w.inject(w.validate(w.current, "execute"), "execute")
        assert w.executor.execute(w.current, capability) == "executed"
        record_fixture(w, "D51", {"model": None, "tokens": None})
        capability = w.inject(w.validate(w.current, "close"), "close")
        assert w.executor.close(w.current, capability) == "closed"
        assert w.count["execute"] == w.count["close"] == 1
        return "independently admitted execute and close both succeed"
    case("positive_action_bound_admissions", positive_actions)

    def failed_close_evidence(w):
        record_fixture(w, "D51", {"tokens": None})
        saved = w.evidence.pop("tester")
        capability = w.inject(w.validate(w.current, "close"), "close")
        reject(w, lambda: w.executor.close(w.current, capability))
        w.evidence["tester"] = saved
        reject(w, lambda: w.executor.close(w.current, capability))
        w.entry(action="close")
        assert w.count["close"] == 1
        return "evidence failure also requires fresh admission"
    case("positive_readmission_after_evidence_repair", failed_close_evidence)

    def raw_record(w):
        reject(w, lambda: w.complete("D51", {}))
        capability = w.inject(w.validate(w.current, "complete"), "complete")
        reject(w, lambda: w.complete("D51", {"tokens": 1}, capability=capability))
        assert capability in w.used and not w.ledger
        w.entry()
        capability = w.inject(w.validate(w.current, "complete"), "complete")
        reject(w, lambda: w.complete("D51", {}, capability=capability))
        assert not w.ledger
        return "direct, zero-execution and empty admitted records refused"
    case("R1_completion_admission_and_content", raw_record)

    def completion_conditions(w, mutation):
        w.entry()
        capability = w.inject(w.validate(w.current, "complete"), "complete")
        mutation(w)
        reject(w, lambda: w.complete("D51", {"tokens": 1}, capability=capability))
        assert capability in w.used and not w.ledger
        return "record entry revalidates admission"
    for name, mutation in (
        ("permission", lambda w: w.permissions.remove("complete")),
        ("expiry", lambda w: setattr(w, "now", 120)),
        ("disabled", lambda w: setattr(w, "enabled", False)),
        ("gateway", lambda w: setattr(w, "gateway", "unknown")),
        ("context", lambda w: setattr(w, "current", replace(w.current, task="other")))):
        case("R1_complete_" + name, lambda w, m=mutation: completion_conditions(w,m))

    def forged(w):
        record_fixture(w, "D51", {"tokens": 1})
        w.evidence = {r: ("v1", "a1", r + "-fabricated") for r in w.authority.roles}
        return reject(w, lambda: w.entry(action="close"))
    case("R2_self_report_refused", forged)

    def evidence_bad(w, field):
        record_fixture(w, "D51", {"tokens": 1})
        if field == "result":
            # A genuine trusted FAIL generated before successful execution cannot close.
            saved = w.ledger.pop("D51")
            capability = w.authority.run("tester", w.current)
            w.ledger["D51"] = saved
        else:
            ctx = replace(w.current, **{field: "other"})
            # Genuine evidence belongs to another independently admitted fake world/context.
            old_current, old_rules = w.current, w.rules
            w.current = ctx
            w.rules = {r: Rule(replace(ctx, role=r), "rules:"+r) for r in w.authority.roles}
            capability = w.authority.run("tester", ctx)
            w.current, w.rules = old_current, old_rules
        w.evidence["tester"] = capability
        return reject(w, lambda: w.entry(action="close"))
    for field in ("project", "task", "dispatch", "version", "artifact", "result"):
        case("R2_evidence_" + field, lambda w,f=field: evidence_bad(w,f))

    def swapped(w):
        record_fixture(w, "D51", {"tokens": 1})
        w.evidence["tester"] = w.evidence["developer"]
        return reject(w, lambda: w.entry(action="close"))
    case("R2_role_identity_swap", swapped)

    def oracle_control(w, field):
        record_fixture(w, "D51", {"tokens": 1})
        def unsafe():
            if field == "ledger": w.ledger["D51"]["tokens"] = 999
            elif field == "evidence": w.evidence.clear()
            elif field == "receipts": w.receipts.clear()
            elif field == "used": w.used.clear()
            raise Hold("synthetic rejection")
        try:
            reject(w, unsafe)
        except AssertionError:
            w.hit("control_detected")
            return "same oracle detected " + field + " mutation before Hold"
        raise AssertionError("mutation escaped rejection oracle")
    for field in ("ledger", "evidence", "receipts", "used"):
        case("R3_mutation_control_" + field, lambda w,f=field: oracle_control(w,f))

    def bad_token(w, value):
        for method in (w.executor.execute, w.executor.close):
            reject(w, lambda m=method: m(w.current, value))
        reject(w, lambda: w.complete("D51", {"tokens": 1}, capability=value))
        return "all business entries produce Hold for invalid credential"
    for i,value in enumerate(([], {}, set(), 0, True, "forged", None)):
        case("R5_invalid_type_" + str(i), lambda w,v=value: bad_token(w,v))

    def wrong_exception(w):
        try:
            reject(w, lambda: (_ for _ in ()).throw(TypeError("synthetic")))
        except TypeError:
            assert not w.count["rejected"]
            return "unexpected exception is not counted as successful rejection"
        raise AssertionError("unexpected exception swallowed")
    case("R5_oracle_rejects_exception_type", wrong_exception)

    def complete_cross(w):
        w.entry()
        for action in ("execute", "close"):
            capability = w.inject(w.validate(w.current, action), action)
            reject(w, lambda: w.complete("D51", {"tokens": 1}, capability=capability))
            assert capability in w.used
        capability = w.inject(w.validate(w.current, "complete"), "complete")
        w.complete("D51", {"tokens": 1}, capability=capability)
        reject(w, lambda: w.complete("D51", {"tokens": 1}, capability=capability))
        for target in (w.executor.execute, w.executor.close):
            fresh = w.inject(w.validate(w.current, "complete"), "complete")
            reject(w, lambda t=target,k=fresh: t(w.current,k))
            assert fresh in w.used
        return "completion action isolation and replay protection"
    case("R4_completion_cross_action_replay", complete_cross)

    def shared_trusted(w):
        record_fixture(w, "D51", {"tokens": 1})
        # Fixture faults the trusted identity allocator, unlike caller self-report.
        w.authority.sessions["tester"] = w.authority.sessions["developer"]
        w.evidence = {r: w.authority.run(r, w.current) for r in w.authority.roles}
        return reject(w, lambda: w.entry(action="close"))
    case("R2_trusted_duplicate_session", shared_trusted)

    def foreign_authority(w):
        record_fixture(w, "D51", {"tokens": 1})
        other = World()
        record_fixture(other, "D51", {"tokens": 1})
        w.evidence["tester"] = other.evidence["tester"]
        return reject(w, lambda: w.entry(action="close"))
    case("R2_foreign_authority_handle", foreign_authority)

    def invalid_record(w):
        w.entry()
        for fields in ({}, [], {"tokens": -1}, {"tokens": True}, {"model": 7}, {"other": 1}):
            capability = w.inject(w.validate(w.current, "complete"), "complete")
            reject(w, lambda f=fields,t=capability: w.complete("D51", f, capability=t))
        assert not w.ledger
        return "completion schema rejects malformed values atomically"
    case("R1_invalid_record_schema", invalid_record)

    def forged_ledger(w):
        w.entry()
        w.ledger["D51"] = {"tokens": 1}
        w.evidence = {r: w.authority.run(r, w.current) for r in w.authority.roles}
        return reject(w, lambda: w.entry(action="close"))
    case("R1_forged_ledger_without_admitted_record", forged_ledger)

    def foreign_record(w):
        w.entry()
        capability = w.inject(w.validate(w.current, "complete"), "complete")
        return reject(w, lambda: w.complete("foreign", {"tokens": 1}, capability=capability))
    case("R1_admitted_foreign_dispatch", foreign_record)

    def entry_unsupported(w):
        for action in ("complete", "delete", "", None, [], {}):
            for kind in ("operation", "qa"):
                before = snapshot(w)
                receipts, used = dict(w.receipts), set(w.used)
                events, counts = list(w.events), dict(w.count)
                try:
                    w.entry(action=action, kind=kind)
                except Hold as exc:
                    assert str(exc) == "unknown action"
                else:
                    raise AssertionError("unsupported entry accepted")
                assert snapshot(w) == before
                assert w.receipts == receipts and w.used == used
                assert w.events == events and dict(w.count) == counts
        return "unsupported entry rejected before validation/injection; zero state delta"
    case("v4_entry_unsupported_no_receipt", entry_unsupported)

    def invalid_evidence_snapshot(w):
        record_fixture(w, "D51", {"tokens": 1})
        class DictSubclass(dict):
            pass
        for value in (None, "forged", [], (), set(), bytearray(b"x"), 0,
                      DictSubclass({"tester": "forged"}), [["nested"]]):
            w.evidence = value
            before = snapshot(w)
            capability = w.inject(w.validate(w.current, "close"), "close")
            reason = reject(w, lambda: w.executor.close(w.current, capability))
            assert reason == "missing independent evidence"
            assert capability in w.used and not w.count["close"]
            assert snapshot(w)[:11] == before[:11]
        return "invalid evidence types safely snapshotted and uniformly refused by verify"
    case("v4_snapshot_invalid_evidence_rejected", invalid_evidence_snapshot)

    def evidence_mutation_control(w):
        def detect(value, mutate):
            w.evidence = value
            def unsafe():
                mutate()
                raise Hold("synthetic mutation")
            try:
                reject(w, unsafe)
            except AssertionError as exc:
                assert str(exc) == "business state changed"
                w.hit("control_detected")
            else:
                raise AssertionError("invalid evidence mutation hidden")
        detect(None, lambda: setattr(w, "evidence", []))
        detect([], lambda: setattr(w, "evidence", ()))
        nested = [["before"]]
        detect(nested, lambda: nested[0].append("after"))
        data = bytearray(b"a")
        detect(data, lambda: data.extend(b"b"))
        cycle = []
        cycle.append(cycle)
        detect(cycle, lambda: cycle.append("changed"))
        class DictSubclass(dict):
            pass
        d = DictSubclass()
        detect(d, lambda: setattr(w, "evidence", {}))
        assert w.count["control_detected"] == 6
        return "type changes, nested in-place mutation and cyclic mutation all detected"
    case("v4_snapshot_invalid_evidence_mutation_control", evidence_mutation_control)

    def normal_routes(w):
        assert w.entry(action="execute") == "executed"
        capability = w.inject(w.validate(w.current, "complete"), "complete")
        w.complete("D51", {"tokens": 3}, capability=capability)
        w.evidence = {r: w.authority.run(r, w.current) for r in w.authority.roles}
        assert snapshot(w) == snapshot(w)
        assert w.entry(action="close") == "closed"
        assert (w.count["execute"], w.count["record"], w.count["close"]) == (1, 1, 1)
        assert set(w.receipts) == w.used
        assert w.entry(kind="qa") == "ordinary answer; no operation admission"
        return "execute/complete/close remain admitted; all successful receipts consumed; QA preserved"
    case("v4_normal_routes", normal_routes)

    def slots_mutation(w):
        class Slots:
            __slots__ = ("value",)
        obj = Slots()
        obj.value = 1
        w.evidence = obj
        before = snapshot(w)
        def unsafe():
            obj.value = 2
            raise Hold("synthetic slot mutation")
        try:
            reject(w, unsafe)
        except AssertionError as exc:
            assert str(exc) == "business state changed"
            assert snapshot(w) != before
            assert w.count["rejected"] == 0
            w.hit("control_detected")
        else:
            raise AssertionError("slot mutation missed")
        return "pure slots value mutation detected by same rejection oracle"
    case("v5_slots_value_mutation_control", slots_mutation)

    def slots_shapes(w):
        class Base:
            __slots__ = ("base", "__private", "shadow")
            @property
            def unrelated(self):
                raise AssertionError("unrelated property read")
            @property
            def __dict__(self):
                raise AssertionError("fake dictionary property read")
        class Child(Base):
            __slots__ = ("child", "shadow")
            def __getattribute__(self, name):
                raise AssertionError("custom attribute access invoked")
        obj = Child()
        Base.base.__set__(obj, 1)
        Base._Base__private.__set__(obj, "secret-slot")
        Base.shadow.__set__(obj, "base-shadow")
        Child.shadow.__set__(obj, "child-shadow")
        w.evidence = obj
        before = snapshot(w)
        assert before == snapshot(w)
        # child is unassigned, then assigned None (different from absence).
        Child.child.__set__(obj, None)
        assert before != snapshot(w)
        assigned = snapshot(w)
        Child.child.__delete__(obj)
        assert snapshot(w) == before and snapshot(w) != assigned
        Base.base.__set__(obj, 2)
        assert snapshot(w) != before
        Base.base.__set__(obj, 1)
        Base._Base__private.__set__(obj, "changed")
        assert snapshot(w) != before
        Base._Base__private.__set__(obj, "secret-slot")
        Base.shadow.__set__(obj, "changed-base-shadow")
        assert snapshot(w) != before
        Base.shadow.__set__(obj, "base-shadow")
        Child.shadow.__set__(obj, "changed-child-shadow")
        assert snapshot(w) != before
        return "unassigned, inheritance, private and shadowed slots captured without unrelated access"
    case("v5_slots_layout_and_no_unrelated_attributes", slots_shapes)

    def slots_mutable_cycle(w):
        class Slots:
            __slots__ = ("data", "link")
        obj = Slots()
        other = Slots()
        obj.data = {"nested": [1]}
        obj.link = other
        other.data = []
        other.link = obj
        w.evidence = obj
        before = snapshot(w)
        assert before == snapshot(w)
        def unsafe():
            obj.data["nested"].append(2)
            raise Hold("nested slot mutation")
        try:
            reject(w, unsafe)
        except AssertionError as exc:
            assert str(exc) == "business state changed"
            w.hit("control_detected")
        else:
            raise AssertionError("nested slot mutation missed")
        obj.data["nested"].pop()
        assert snapshot(w) == before
        other.data.append(obj)
        assert snapshot(w) != before
        other.data.pop()
        obj.link = obj
        assert snapshot(w) != before
        return "mutable nested slots and mutual/self cycles snapshotted with mutation detection"
    case("v5_slots_mutable_and_cycles", slots_mutable_cycle)

    def slots_rejection_and_normal(w):
        class Slots:
            __slots__ = ("value",)
        obj = Slots()
        record_fixture(w, "D51", {"tokens": 1})
        saved = w.evidence
        for assigned in (False, True):
            if assigned:
                obj.value = [obj]
            w.evidence = obj
            capability = w.inject(w.validate(w.current, "close"), "close")
            assert reject(w, lambda: w.executor.close(w.current, capability)) == "missing independent evidence"
            assert capability in w.used and w.count["close"] == 0
        w.evidence = saved
        assert w.entry(action="close") == "closed"
        assert w.count["close"] == 1
        class Mixed:
            __slots__ = ("slot", "__dict__")
        mixed = Mixed()
        mixed.slot = 1
        mixed.extra = 2
        state = evidence_state(mixed)
        mixed.extra = 3
        assert evidence_state(mixed) != state
        mixed.extra = 2
        mixed.slot = 4
        assert evidence_state(mixed) != state
        return "invalid slots evidence refused; repaired normal close and mixed dict/slots state preserved"
    case("v5_slots_rejection_and_normal", slots_rejection_and_normal)
    for row in results:
        print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    print(json.dumps({"summary": "PASS", "scenarios": len(results),
                      "scope": "pure memory simulation only; real entrypoints and model understanding unverified"},
                     ensure_ascii=False))
    return results

if __name__ == "__main__":
    run()
