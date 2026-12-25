"""Standard-library support retained across a change of checkout and environment."""


class UpdateError(ValueError):
    """Current operation is unavailable, changed, or not admitted for cutover."""
