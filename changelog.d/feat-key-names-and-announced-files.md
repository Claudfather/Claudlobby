### Changed — more names may hold a key, and `host doctor` tells an announced file from a staged one (#1968)

`secrets.txt`, `secret.txt`, a name that ends in `credentials.json`, a file called `.secrets` or `.secrets.toml`, and the files in a folder called `.secrets` now count as files that may hold a key. A name with `example`, `sample`, `template` or `schema` in it does not, and neither do `.gitignore`, `.gitkeep`, `.gitattributes` and a README in such a folder. `project look` lists these files under `May hold a key`; they are copied as before, and nothing new is refused or left behind. `host doctor` names them in a vault's repository.

A file only announced with `git add -N` is no longer called staged: a plain git commit leaves it, `git commit -a` or `git add -A` takes it. One that is also gone from the folder gets no line.
