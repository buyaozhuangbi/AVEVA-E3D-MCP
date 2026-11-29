"""Stop compound native observations after their first reported database fault."""
from __future__ import annotations

from typing import Any

from .bridge import BridgeError
from .piping_connectivity_snapshot import _stop_native_fault


class FaultStoppingBridge:
    """Latch native faults, including faults swallowed by legacy read helpers.

    One instance belongs to one observation/workflow call. Ordinary errors are
    propagated without latching; a native database fault prevents every later
    bridge method from reaching the wrapped client. Settings remain readable.
    """

    def __init__(self, bridge: Any):
        self.bridge = bridge
        self.fault: BridgeError | None = None

    def __getattr__(self, name: str) -> Any:
        value = getattr(self.bridge, name)
        if not callable(value):
            return value

        def guarded(*args: Any, **kwargs: Any) -> Any:
            if self.fault is not None:
                raise self.fault
            try:
                reply = value(*args, **kwargs)
                _stop_native_fault(reply)
                return reply
            except BridgeError as error:
                try:
                    _stop_native_fault(error.diagnostics)
                except BridgeError:
                    self.fault = error
                raise

        return guarded
