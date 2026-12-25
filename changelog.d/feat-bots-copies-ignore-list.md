### Added — a bot's new copy of a project without a `.gitignore` leaves packages and caches out

When a bot adds everything to a commit there, `node_modules`, `.venv`, `__pycache__`, `.pytest_cache` and `.DS_Store` now stay out. The list stands only in that copy, never in the project. A name the project's default branch already has files under is not on it. A project with a `.gitignore` at its top decides for itself, as before, and copies that bots already have stay as they are.
