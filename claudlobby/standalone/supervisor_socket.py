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
    conf = bot_dir / "bot.conf"
    found: dict[str, str] = {}
    if conf.is_file():
        try:
            for line in conf.read_text().splitlines():
                key, separator, value = line.removeprefix("export ").partition("=")
                if key in ("TMUX_SOCKET", "BOT_SERVICE") and separator and key not in found:
                    if value.startswith(("'", '"')):
                        if len(value) >= 2 and value.endswith(value[0]):
                            value = value[1:-1]
                    else:
                        value = re.split(r"\s", value, 1)[0]
                    found[key] = value
        except OSError:
            pass
    socket = found.get("TMUX_SOCKET") or found.get("BOT_SERVICE") or ""
    if socket:
        return socket
    if os.environ.get("FLEET_NAME"):
        raise ValueError(
            f"tmux_socket_for_bot: empty BOT_SERVICE for '{bot_dir}' while "
            "FLEET_NAME is set — refusing a bare socket name that would collide "
            "across fleets and reintroduce the shared-server SPOF"
        )
    return ""
