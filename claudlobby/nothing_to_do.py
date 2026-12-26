"""An empty shell: the tests of the look come first."""

from .config import telegram_handle  # noqa: F401
from .connector_changes import _channel_file  # noqa: F401
from .directory_observations import observe_sessions  # noqa: F401

_START_S = 60


def something_to_do(_root):
    return None


def _last_change(_path):
    return 0.0


def _read_at_start(_directory, _context, _name):
    return []


def _claude(*_asked):
    return None
