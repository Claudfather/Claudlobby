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
    from claudlobby.resources import get_resources

    root = Path(fixture["root"])
    paths = Paths.detect(root, fleet=fixture["fleet"], package=get_resources())
    log = paths.bot_runtime("manager") / "logs" / LOG
    if not log.resolve().is_relative_to(root):
        raise ValueError("redirected channel log")
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as tmp:
        directory = Path(tmp)
        receiver = directory / "curl"
        receiver.write_bytes(f"#!{sys.executable} -I\n".encode() + Path(__file__).read_bytes())
        receiver.chmod(0o700)
        # Refuse all protocols even if a real curl is selected by mistake.
        (directory / ".curlrc").write_text('proto = "-all"\n')
        (directory / ".env").write_text("TELEGRAM_BOT_TOKEN=offline placeholder\n")
        yield dict(env, PATH=tmp + os.pathsep + env["PATH"], CURL_HOME=tmp,
                   FLEET_PULSE_ESCALATION_CHAT_ID=CHAT, FLEET_PULSE_ESCALATION_STATE_DIR=tmp,
                   CANARY_ALERT_LOG=str(log))


if __name__ == "__main__":
    # The receiver has no network client. Never open the sender config or
    # copy free text from the alert into the manager's public log.
    texts = [arg for arg in sys.argv[1:] if arg.startswith("text=")]
    chats = [arg for arg in sys.argv[1:] if arg.startswith("chat_id=")]
    label = "other"
    if chats == [f"chat_id={CHAT}"] and len(texts) == 1 and texts[0].startswith(
            "text=FLEET ALERT (canary manager): manager pane_unknown — "):
        label = "manager pane_unknown"
    fd = os.open(os.environ["CANARY_ALERT_LOG"], os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as log:
        print(label, file=log)
    print('{"ok":true,"result":{"message_id":1}}')
