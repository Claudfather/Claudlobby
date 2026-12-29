### Fixed — `host credentials reconcile` names a `secret_files:` entry by its place and its kind

Where a `secret_files:` entry in `fleet.yaml` is a list, a mapping, a number or a date, `claudlobby host credentials reconcile` ended in an internal error. It now refuses with the sentence `config validate` gives: an entry is named by its place and its kind. The command changes nothing, and an entry that is a path, or holds nothing, is taken as before.
