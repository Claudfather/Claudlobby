"""The settled read's clock (``supervision_inventory.read_settled``), moved only by its own waits and a test's
own steps, and the operator gate over a unit catalog that is still moving."""

from claudlobby.command_result import CommandFailure
from claudlobby.commands import operator_context
from claudlobby.supervision_inventory import CatalogChanged

# The real gate, as this module is first imported (by the test modules that use it, at collection), before
# any test's fixture stands in for it.
_GATE = operator_context.require_operator_context
MOVED = "installed/loaded catalog changed during inventory: appeared loaded worker-run.service"


def settle_clock(monkeypatch, now=None):
    """Patch the settled read's clock so it moves only when the read waits, or when the test moves ``now`` (a
    one-item list holding the time, as a read that takes time does); returns the waits."""
    from claudlobby import supervision_inventory
    now, waits = [0.0] if now is None else now, []
    monkeypatch.setattr(supervision_inventory, "clock", lambda: now[0])

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds
    monkeypatch.setattr(supervision_inventory, "sleep", sleep)
    return waits


def moving_catalog_gate(monkeypatch, moves=1):
    """The real operator gate, over one read of it that refuses as its inventory does while the unit catalog
    still moves (just after a services restart) for its first ``moves`` reads (every read when None), then
    admits. Undoes any fixture's stand-in for the gate. Returns the reads (each its root) and the waits."""
    reads = []

    def read(root=None, **_kwargs):
        reads.append(root)
        if moves is None or len(reads) <= moves:
            raise CommandFailure("unavailable", "operator ancestry could not be verified: " + MOVED,
                                 data={"cause": MOVED}) from CatalogChanged(MOVED)
    monkeypatch.setattr(operator_context, "require_operator_context", _GATE)
    monkeypatch.setattr(operator_context, "_read_operator_context", read)
    return reads, settle_clock(monkeypatch)
