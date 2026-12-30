"""Read the per-bot tmux binding without sourcing bot.conf."""

import os
from pathlib import Path
import re


def tmux_socket_for_bot(bot_dir: Path) -> str:
    """Resolve a bot's per-bot tmux server socket name from its ``bot.conf``.

    Mirrors the bash SSOT ``tmux_socket_for_bot`` (claudlobby/_runtime_scripts/lib-common.sh): prefer the
    explicit ``TMUX_SOCKET`` field, fall back to ``BOT_SERVICE`` (equal by
    construction). When neither resolves (an un-regenerated or missing
    ``bot.conf``):

      * ``FLEET_NAME`` set → raise ``ValueError`` (fail-fast). An empty socket in
        a real fleet is a misconfigured bot; silently resolving a bare socket
        would collide across fleets and reintroduce the shared-server SPOF. This
        is the twin of the bash guard's ``return 1`` + 'refusing' stderr, so
        ``doctor``/``status`` error identically on misconfig instead of quietly
        resolving a wrong socket.
      * ``FLEET_NAME`` unset (CLI / pre-fleet) → return "" and let the caller
        decide its own fallback.

    The single Python reader for the socket field, so ``doctor``/``status``/
    ``move_bot`` don't each fork their own.
    """
    socket, _ = private_server(bot_dir)
    if socket:
        return socket
    if os.environ.get("FLEET_NAME"):
        raise ValueError(
            f"tmux_socket_for_bot: empty BOT_SERVICE for '{bot_dir}' while "
            "FLEET_NAME is set — refusing a bare socket name that would collide "
            "across fleets and reintroduce the shared-server SPOF"
        )
    return ""


def plain_session_config(config: bytes, label: str, tmpdir: str) -> bool:
    """Only the literal composer form can skip shell config and bridge reads."""
    if b"\0" in config:
        return False
    expected = {b"BOT_SERVICE": label.encode(), b"TMUX_SOCKET": label.encode(),
                b"TMUX_TMPDIR": tmpdir.encode()}
    seen = set()
    for line in config.split(b"\n"):
        key, _, value = line.removeprefix(b"export ").partition(b"=")
        if key == b"TELEGRAM_BOT_HANDLE":
            return False
        if key in expected:
            if key in seen or value != expected[key]:
                return False
            seen.add(key)
    # Older snapshots can omit TMUX_SOCKET and use BOT_SERVICE directly.
    return b"BOT_SERVICE" in seen and b"TMUX_TMPDIR" in seen


def private_server(bot_dir: Path, *, config: bytes | None = None) -> tuple[str, str]:
    """Read both configured coordinates from the same bot.conf without sourcing it."""
    conf = bot_dir / "bot.conf"
    found: dict[str, str] = {}
    if config is not None or conf.is_file():
        try:
            content = conf.read_text() if config is None else config.decode()
            for line in content.splitlines():
                key, separator, value = line.removeprefix("export ").partition("=")
                if key in ("TMUX_SOCKET", "BOT_SERVICE", "TMUX_TMPDIR") and separator and key not in found:
                    if value.startswith(("'", '"')):
                        if len(value) >= 2 and value.endswith(value[0]):
                            value = value[1:-1]
                    else:
                        value = re.split(r"\s", value, 1)[0]
                    found[key] = value
        except OSError:
            pass
    tmpdir = found.get("TMUX_TMPDIR", "")
    for key in ("HOME", "CLAUDLOBBY_ROOT"):
        if tmpdir.startswith("$" + key):
            root = os.environ.get(key)
            tmpdir = root + tmpdir[len(key) + 1:] if root else ""
            break
    return found.get("TMUX_SOCKET") or found.get("BOT_SERVICE") or "", tmpdir
