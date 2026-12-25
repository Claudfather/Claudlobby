"""Defaults shared by argument registration and execution.

Keep this module dependency-free so parsing never imports the task or message runtime.
"""

DEFAULT_MAX_AGE_H = 48.0
DEFAULT_REPEAT_H = 24.0

#: How long a message waits until its recipient is free, in minutes, and the longest time that can be asked for (#3578).
WHEN_IDLE_MINUTES = 120
WHEN_IDLE_MOST_MINUTES = 24 * 60
