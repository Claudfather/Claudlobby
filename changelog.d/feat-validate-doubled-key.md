### Added — `config validate` names a key that stands twice in one table

A key written twice in one table of `fleet.yaml` or `projects.yaml` passed without a word, and only the last one counted. `config validate` now warns (`doubled-key`) with the file, the lines, the place and the key, never the value. A second `<<` in one table is an error, and the line says how to write one list instead. Like every error of this check, it stops `generate`, and an update before any bot is stopped.
