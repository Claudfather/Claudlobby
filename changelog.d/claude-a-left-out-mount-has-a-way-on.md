### Fixed — A team with a mount that is left out can be updated and changed

A folder outside your home folder can't be mounted, so a bot gets no link for such a mount. A team that started with one could
then take no update, and no change of its file. Now both work. A mount that was left out all along is no change, and once you
take it out of the team's file, `claudlobby config apply` shows that and asks once. `claudlobby config validate` now names
such a mount (`mount-left-out`).

On a computer where such a team runs already, `claudlobby host update apply` asks once, in your own terminal, whether to take
the computer's own files as they are. Leave the team's file as it is until that update is through.
