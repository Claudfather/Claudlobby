"""Operator review of sibling releases before updating editable checkouts."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys

from .git_update import prepared_source
from .stdio_json import unique_object
from .publication_review import read_decision, record_enrollment
from .supervision_inventory import InventoryError

REVIEW = "CLAUDLOBBY_SIBLING_REVIEW"
SOURCE = "CLAUDLOBBY_SIBLING_SOURCE"
ORG = "CLAUDLOBBY_SIBLING_ORG"


def _read(root: Path):
    raw = read_decision(root, "siblings.json", 65536)
    return hashlib.sha256(raw).hexdigest(), json.loads(raw, object_pairs_hook=unique_object)


def bind_review(installation, env: dict, provenance: dict):
    """Only a decision for this committed configuration reaches the native job."""
    env.pop(REVIEW, None)
    env.pop(SOURCE, None)
    env.pop(ORG, None)
    root = installation.data_root
    if not record_enrollment(root):
        return
    digest, data = _read(root)
    expected = dict(purpose="approve-sibling-update-v1", **provenance)
    evidence = {"canary_inputs_sha256", "canary_evidence_sha256"}
    if (not isinstance(data, dict) or set(data) != set(expected) | evidence | {"repositories"}
            or not all(re.fullmatch("[0-9a-f]{64}", data[key]) for key in evidence)
            or not isinstance(data["repositories"], list) or not data["repositories"]):
        raise ValueError("incomplete sibling approval")
    for field, value in expected.items():
        if data[field] != value:
            from .host_update_operations import HostUpdateError
            raise HostUpdateError(f"sibling review differs at {field}")
    seen = set()
    for row in data["repositories"]:
        if (not isinstance(row, dict) or set(row) != {"path", "before", "target", "tree", "ref"}
                or not isinstance(row["path"], str) or not Path(row["path"]).is_absolute()
                or row["path"] in seen or not isinstance(row["ref"], str) or not row["ref"]
                or not all(re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", row[k])
                           for k in ("before", "target", "tree"))):
            raise ValueError("invalid sibling approval")
        seen.add(row["path"])
    # A managed bootstrap fetches by URL into a checkout without an origin.
    # A local source path alone cannot establish a forge organization.
    remote = prepared_source(installation)["remote"]
    match = re.fullmatch(
        r"(?:https://[^/@?#\s]+/|ssh://git@[^/?#\s]+/|git@[^:/\s]+:)"
        r"([a-zA-Z0-9_.-]+)/[^/?#\s]+/?", remote)
    if not match or match[1] in {".", ".."}:
        from .host_update_operations import HostUpdateError
        raise HostUpdateError("sibling discovery requires a prepared forge organization")
    env[ORG] = match[1].lower()
    env[REVIEW] = digest
    env[SOURCE] = str(installation.source)


def _check(repo, count, before, *selection):
    digest, data = _read(Path(os.environ["CLAUDLOBBY_ROOT"]))
    if digest != os.environ[REVIEW] or len(data["repositories"]) != int(count):
        return False
    for row in data["repositories"]:
        if row["path"] == repo and before in (row["before"], row["target"]):
            return not selection or selection == (row["ref"], row["target"], row["tree"])
    return False


if __name__ == "__main__":
    # Re-read the same private file after resolving the release and before
    # changing the checkout. Report no paths, URLs or operator content.
    try:
        ok = _check(*sys.argv[1:])
    except (ValueError, OSError, TypeError, InventoryError, KeyError, RecursionError):
        ok = False
    sys.exit(0 if ok else 1)
