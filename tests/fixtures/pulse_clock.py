"""Give a public pulse a fixed epoch, leaving the host clock alone."""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile


@contextmanager
def pulse_clock(env, epoch):
    if epoch is None:
        yield env
        return
    # Only the child sees this PATH. Keep calendar formatting, the supervisor,
    # the recorder, filesystem timestamps and the test runner on real time.
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as directory:
        date = Path(directory) / "date"
        date.write_text(
            '#!/bin/sh\n'
            'if [ "$#" = 1 ] && [ "$1" = +%s ]; then\n'
            f'    echo {int(epoch)}\n'
            'else\n'
            '    exec /bin/date "$@"\n'
            'fi\n'
        )
        date.chmod(0o700)
        yield {**env, "PATH": directory + os.pathsep + env["PATH"]}
