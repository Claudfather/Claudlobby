The updater now verifies removal of switched-off jobs through the Python supervisor, including when it continues an interrupted update.
On macOS a full private socket queue no longer counts as proof that a bot stopped.
Fleet reconciliation now shows how to recover a ready bot without a service. The bot start --adopt command checkpoints the session before returning it to supervision.
