"""Which official Tailscale releases setup admits: the one source of truth.

An official build reports its version (LocalAPI status `Version`) as
<major>.<minor>.<patch>-t<hash>-g<hash>. A stable build made from a
release-branch commit that has no patch tag yet also carries one change count,
<major>.<minor>.<patch>-<count>-t<hash>-g<hash>. The count is never part of the
release found or of the comparison with MINIMUM. Setup admits a well-formed
official stamp at or above MINIMUM, the oldest release qualified against what
setup reads and writes (LocalAPI status, profiles/current, and serve-config with
its ETag). The stamp is a compatibility gate, not proof of the daemon: its
identity, the LocalAPI allow-list, the answer shapes and the serve-config ETag
compare-and-set are checked separately and fail closed with their own codes. A
weekly CI canary (.github/workflows/tailscale-canary.yml) installs the newest
stable release and checks it through these readers against the real daemon.
Unstable-track builds (an odd minor) at or above MINIMUM are admitted on
purpose: they carry the same official stamp and pass the same daemon checks.
The canary qualifies stable releases only.

Three readers carry these exact bytes, so the file imports only re: the sealed
root SYSTEM artifact (pack_linux_system.py seals it as its own module), the
installed workspace entry preflight, and host-install-v1.sh, which embeds it
between fixed markers (pack_linux_system.py refreshes that block and a test
holds it to this file).
"""
import re

MINIMUM = (1, 104, 7)
_PART = r"(0|[1-9][0-9]{0,3})"
_COUNT = r"(?:-[1-9][0-9]{0,3})?"
_STAMP = re.compile(_PART + r"\." + _PART + r"\." + _PART + _COUNT + r"-t[0-9a-f]{9,40}-g[0-9a-f]{9,40}")


def release(stamp):
    """(major, minor, patch) of a well-formed official build stamp, else None."""
    if type(stamp) is not str:
        return None
    match = _STAMP.fullmatch(stamp)
    return tuple(int(part) for part in match.groups()) if match else None


def qualified(stamp):
    """True only for a well-formed official build stamp at or above MINIMUM."""
    found = release(stamp)
    return found is not None and found >= MINIMUM


def refusal(stamp):
    """The validated tokens a native_version_unqualified answer carries: the
    release found (or unrecognized, for anything not an official stamp) and the
    minimum. Neither ever repeats the daemon's own text."""
    found = release(stamp)
    return {"found": "unrecognized" if found is None else ".".join(str(part) for part in found),
            "minimum": ".".join(str(part) for part in MINIMUM)}
