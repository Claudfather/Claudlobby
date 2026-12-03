### Fixed — a plain heavy-slot run whose job dies by SIGKILL ends by SIGKILL, not in a traceback

When its job dies by a signal, `heavy-slot.py run` ends the same way, so a shell reports the status it would have reported for the job (128 plus the signal's number). For SIGKILL it first tried to reset the signal's action, which the kernel refuses, so after writing its release the run ended in a Python traceback at exit 1. It now ends by SIGKILL, which a shell reports as 137, with no traceback, and its release records exit 137 as before.
