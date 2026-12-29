### Fixed — `host credentials reconcile` names a `secret_files:` entry by its place and its kind

Where a `secret_files:` entry in `fleet.yaml` is a list, a mapping, a number, a date or `true`, `claudlobby host credentials reconcile` ended in an internal error, or, where every declared key had a value in the team's own levels, answered without a word about the entry. It now refuses in both cases with the sentence `config validate` gives: an entry is named by its place and its kind. The command changes nothing, and an entry that is a path, or holds nothing, is taken as before.
