"""Temporary: leaves a directory that cannot be deleted, to show the job fails."""
import os
import pathlib


def test_leaves_a_locked_directory():
    locked = pathlib.Path(os.environ["TMPDIR"], "locked")
    locked.mkdir()
    (locked / "file").touch()
    locked.chmod(0o500)
