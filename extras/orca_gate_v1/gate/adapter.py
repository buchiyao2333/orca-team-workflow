"""Typed adapters never accept arbitrary tools, shell or SQL."""
from abc import ABC, abstractmethod
from .authorization import Capabilities, require_capabilities
from .types import GateError

class ControlledAdapter(ABC):
    local_fixture = False
    capabilities = Capabilities()
    @property
    def capabilities_ready(self):
        try:
            require_capabilities(self.capabilities)
            return True
        except GateError:
            return False
    @abstractmethod
    def apply_on_target(self, frozen, grant): ...
    @abstractmethod
    def lookup(self, action_id, request_sha): ...

class DisabledAdapter(ControlledAdapter):
    def apply_on_target(self, frozen, grant):
        raise GateError(21, 'PRODUCTION_DISABLED')
    def lookup(self, action_id, request_sha):
        raise GateError(22, 'NO_AUTHORITATIVE_LOOKUP')
