"""One passed operator check, kept so that the run that made it need not make it again."""

from __future__ import annotations

import os
from pathlib import Path

from . import operator_context


class OperatorCheck:
    """A passed ``require_operator_context(root)``. Making one makes the check, and a refusal raises, so none
    exists without it. It counts for its own root, in the process that made it."""

    __slots__ = ("root", "pid")

    def __init__(self, root, **settle):
        operator_context.require_operator_context(root, **settle)
        self.root, self.pid = Path(root), os.getpid()


def operator_checked(root, checked=None) -> OperatorCheck:
    """``checked`` when it is this process's own passed check of ``root``; otherwise the check is made now."""
    if type(checked) is OperatorCheck and checked.root == Path(root) and checked.pid == os.getpid():
        return checked
    return OperatorCheck(root)
