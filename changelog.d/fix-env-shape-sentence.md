### Fixed — `env:` or `secret_files:` that is no mapping is named

- A bot's `env:` or `secret_files:`, or `secret_files:` under `defaults:`, written as a list, a text, a number or `true`, ended in an internal error. It is now one sentence that names the place in `fleet.yaml` and what is needed.
- Only `config validate`, `config explain` and composing refuse a wrong `env:`. `secret_files:` is refused while `fleet.yaml` is loaded, as before.
- `config explain` names a `secret_files:` entry that is no text, in place of an internal error.
- An `env:` or `secret_files:` entry that is a mapping reads `a mapping`: an entry is named by its place and its kind.
