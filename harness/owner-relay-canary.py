#!/usr/bin/env python3
"""Put up the relay of ``host owner connect`` on this machine's real systemd, with the real ``sudo``, and take it away.

The product's own steps run (``claudlobby/owner_address.py``), and a stand-in answers as the owner service would:

    put up      systemd reads both unit files as they were written, and through the relay's socket root reaches the
                service, as Tailscale does; this account doesn't
    cut off     unit files that are empty, half written or not opened to all yet are written again
    half made   the first file without the second, as a run leaves it that stopped between the two, and an empty
                first file: everything can still be taken away
    taken away  no file, link, socket or running unit is left

Tailscale isn't here, so nothing leads to the relay from outside, and nobody is asked for a password: this machine gives
root's rights without one. Only a rehearsal on a computer of one's own shows those two.

For a machine that is thrown away afterwards, and no other: it writes to /etc/systemd/system. It refuses anywhere but on
a machine of GitHub's own.
"""
from __future__ import annotations

import os
from pathlib import Path
import pwd
import socket
import subprocess
import sys
import tempfile
from threading import Thread

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from claudlobby import owner_address as address  # noqa: E402

LINE = b"the stand-in for the owner service\n"


def step(what):
    print(f"ok: {what}", flush=True)


def serve(service):
    """Answer every request with ``LINE`` until the socket is closed."""
    while True:
        try:
            caller, _ = service.accept()
        except OSError:
            return
        with caller:
            caller.recv(4096)
            caller.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(LINE), LINE))


def through(relay, *who):
    asked = (*who, "/usr/bin/curl", "--silent", "--max-time", "5", "--unix-socket", relay.socket, "http://localhost/owner")
    return subprocess.run(asked, capture_output=True, timeout=20).stdout


def left(relay):
    """Everything of the relay that is on this machine."""
    found = subprocess.run((address.SUDO, "/usr/bin/find", "/etc/systemd/system", "/run", "-maxdepth", "2", "-name",
                            "claudlobby-owner*"), capture_output=True, text=True, timeout=20).stdout.split()
    running = subprocess.run((address.SYSTEMCTL, "list-units", "--all", "--plain", "--no-legend", *relay.units),
                             capture_output=True, text=True, timeout=20).stdout.splitlines()
    return found + running


def check_up(relay, root, what):
    address.put_up(relay, root)
    assert relay.missing() == [] and relay.loaded() is not None and relay.running(), what
    assert through(relay, address.SUDO) == LINE, f"{what}: root doesn't reach the service through the relay"
    step(what)


def check_away(relay, root, what):
    address.take_down(relay, None, root)
    assert left(relay) == [], f"{what}: {left(relay)}"
    step(what)


def spoil(relay, root, name, text, mode):
    root(address.REMOVE, "-f", str(address.UNITS / name))
    root(address.INSTALL, "-m", mode, "-T", "/dev/stdin", str(address.UNITS / name), data=text)


def check(relay, root):
    listens, relays = relay.units
    whole = relay.texts()
    check_up(relay, root, "the relay is up and leads root to the service")
    assert through(relay) == b"", "another account than root reached the service through the relay"
    step("this account can't use the relay's socket")
    assert address.Relay.standing(relay.uid, relay.account) == relay
    address.put_up(relay, root)
    assert relay.running()
    step("putting it up again changes nothing")

    for text, mode, what in (("", "0644", "empty"), (whole[listens][:20], "0644", "half written"), ("[So", "0600", "not opened yet")):
        spoil(relay, root, listens, text, mode)
        assert relay.missing() == [listens], what
        check_up(relay, root, f"a file that is {what} is written again")
    check_away(relay, root, "everything is taken away")

    spoil(relay, root, listens, whole[listens], "0644")
    check_away(relay, root, "the first file alone, which systemd hasn't read, is taken away")
    spoil(relay, root, listens, whole[listens], "0644")
    root(address.SYSTEMCTL, "daemon-reload")
    check_away(relay, root, "the first file alone, which systemd has read, is taken away")
    spoil(relay, root, listens, "", "0644")
    root(address.SYSTEMCTL, "daemon-reload")
    check_away(relay, root, "an empty first file is taken away")
    check_up(relay, root, "after all that it can be put up again")

    address.linger(relay.account, root)
    assert address.lingers(relay.account)
    step("this account's programs run without a login")


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("owner-relay-canary: only for a machine of GitHub's own, which is thrown away afterwards")
    folder = Path(tempfile.mkdtemp(prefix="relay-", dir="/tmp"))
    relay = address.Relay(os.getuid(), pwd.getpwuid(os.getuid()).pw_name, folder / "owner.sock")
    assert left(relay) == [] and not relay.running(), left(relay)
    address.trusted(address.SYSTEMCTL)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as service:
        service.bind(str(relay.target))
        service.listen()
        Thread(target=serve, args=(service,), daemon=True).start()
        with address.administrator(print) as root:
            try:
                check(relay, root)
            finally:
                address.take_down(relay, None, root)
    print("left of the relay on this machine:", left(relay) or "nothing")
    assert left(relay) == []


if __name__ == "__main__":
    main()
