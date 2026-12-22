"""Receipt verification requires a separately supplied native lookup authority."""
from .adapter import DisabledAdapter
from .types import GateError
from .validation import loads

class OrcaNative(DisabledAdapter):
    def __init__(self, lookup_receipt=None):
        self.lookup_receipt = lookup_receipt

    def verify(self, raw, expected):
        receipt = loads(raw)
        fields = {'dispatch_id', 'task_id', 'sid', 'role', 'k', 'rev', 'input_v'}
        if not isinstance(receipt, dict) or set(receipt) != fields:
            raise GateError(25, 'native receipt shape')
        if self.lookup_receipt is None:
            raise GateError(21, 'native authority unavailable')
        authority = self.lookup_receipt(receipt['dispatch_id'])
        if authority != receipt or any(receipt.get(k) != v for k, v in expected.items()):
            raise GateError(24, 'native receipt binding mismatch')
        return receipt

def gateway_guard(status):
    if status != 'verified':
        raise GateError(22, 'pause_keep_connection')
