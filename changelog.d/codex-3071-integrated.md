The updater now verifies removal of switched-off jobs through the Python supervisor, including when it continues an interrupted update.
On macOS a full private socket queue no longer counts as proof that a bot stopped.
Fleet reconciliation now shows how to recover a ready bot without a service. The bot start --adopt command checkpoints the session before returning it to supervision.
Stopping a host or fleet job and rolling back an interrupted recorder enrollment now use the Python supervisor directly. The CLI verifies the job definition, process identity and child policy before stopping it and keeps unconfirmed stops visible.
