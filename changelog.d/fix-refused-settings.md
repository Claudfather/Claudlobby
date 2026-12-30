### Fixed — a refused setting is named by its place and its kind

When a bot's setting can't be used as a path, the message now says where it stands and what is wrong there, such as
"'$' at character 15", "two '/' in a row" or "a link". Before, the message printed the setting as it was written, and the
reader had to search for the spot. An absolute path that is refused is shown as far as it is a plain path, with "…" for the
rest. A mistake in the YAML of a library file's head, of a `connector.yaml` or of this host's override of `system.yaml` is
named by what is wrong and by its line and column, and the line in a library file is counted from the start of the file.
What is refused stays the same.
