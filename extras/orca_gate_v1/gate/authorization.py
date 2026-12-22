"""PATH_ONLY capability checks. Nonce consumption stays in atomic T1."""
from dataclasses import dataclass
from .types import GateError

@dataclass(frozen=True)
class Capabilities:
    guarantee: str = 'PATH_ONLY'
    conditional_write: bool = False
    durable_dedup: bool = False
    authoritative_lookup: bool = False
    rejects_late: bool = False
    joint_preconditions: bool = False

def require_capabilities(caps, *, multiple_resources=False, guarantee='PATH_ONLY'):
    if guarantee != 'PATH_ONLY' or caps.guarantee != 'PATH_ONLY':
        raise GateError(21, 'PATH_ONLY cannot prove OS mediation')
    if not all((caps.conditional_write, caps.durable_dedup, caps.authoritative_lookup,
                caps.rejects_late)) or (multiple_resources and not caps.joint_preconditions):
        raise GateError(21, 'MANUAL_REQUIRED')
    return 'PATH_ONLY'

def verify_authorization(engine, request):
    engine._validate(request)
    return engine._authority(engine.conn, request)

def consume_nonce(connection, issuer, nonce, action_id):
    # Caller must own the same T1 as action, reservations and slot writes.
    if not connection.in_transaction:
        raise GateError(24, 'nonce outside transaction')
    connection.execute('INSERT INTO consumed_nonce VALUES(?,?,?)', (issuer, nonce, action_id))
