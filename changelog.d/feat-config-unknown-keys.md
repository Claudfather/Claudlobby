### Added — `config validate` names a key in `fleet.yaml` that nothing reads (#1807)

A misspelled key such as `permission_modes:` was ignored without a word. `config validate` now warns (`unknown-key`) with the place, the key and a close name when there is one, never the value, and the file loads as before. `config validate --strict` therefore now fails on a misspelled key. A key that is no plain name is shown cut, here and in the older warnings and refusals that name an unknown key.
