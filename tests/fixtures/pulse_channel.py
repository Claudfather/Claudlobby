"""A private offline alert receiver for a single public pulse."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile


CHAT = "-1001234567890"
LOG = "canary-alerts.log"


@contextmanager
def offline_channel(env, fixture):
    from claudlobby.paths import Paths
    from claudlobby.standalone.resources import get_resources

    root = Path(fixture["root"])
    paths = Paths.detect(root, fleet=fixture["fleet"], package=get_resources())
    log = paths.bot_runtime("manager") / "logs" / LOG
    if not log.resolve().is_relative_to(root):
        raise ValueError("redirected channel log")
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as tmp:
        directory = Path(tmp)
        receiver = directory / "curl"
        # The receiver runs standalone under the prepared interpreter.
        receiver.write_bytes(f"#!{sys.executable} -I\n".encode() + Path(__file__).read_bytes())
        receiver.chmod(0o700)
        # Refuse all protocols even if a real curl is selected by mistake.
        (directory / ".curlrc").write_text('proto = "-all"\n')
        # An explicit sender prevents fallback to a default channel.
        (directory / ".env").write_text("TELEGRAM_BOT_TOKEN=offline placeholder\n")
        yield dict(env, PATH=tmp + os.pathsep + env["PATH"], CURL_HOME=tmp,
                   FLEET_PULSE_ESCALATION_CHAT_ID=CHAT, FLEET_PULSE_ESCALATION_STATE_DIR=tmp,
                   CANARY_ALERT_LOG=str(log))


def receipt(arguments):
    """Record only a known alert sent once to the selected test channel."""
    texts = [arg for arg in arguments if arg.startswith("text=")]
    chats = [arg for arg in arguments if arg.startswith("chat_id=")]
    if chats != [f"chat_id={CHAT}"] or len(texts) != 1:
        return "other"
    pairs = list(zip(arguments, arguments[1:]))
    if ("-X", "POST") not in pairs or ("-d", chats[0]) not in pairs or ("--data-urlencode", texts[0]) not in pairs:
        return "other"
    if texts[0].startswith("text=FLEET ALERT (canary manager): manager pane_unknown — "):
        return "manager pane_unknown"
    for names in ("worker absent", "absent worker"):
        if texts[0].startswith(f"text=FLEET ALERT: unit_missing on 2 bots ({names})."):
            return "unit_missing on worker and absent"
    return "other"


if __name__ == "__main__":
    # No network client. Never open the sender config or retain free text.
    fd = os.open(os.environ["CANARY_ALERT_LOG"], os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    label = receipt(sys.argv[1:])
    with os.fdopen(fd, "a") as log:
        print(label, file=log)
    print('{"ok":false}' if label == "other" else '{"ok":true,"result":{"message_id":1}}')
