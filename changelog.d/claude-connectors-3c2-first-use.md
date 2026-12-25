### Changed — the first-use pages say how a key is entered today (#3401)

Getting started and the first-team guide say where a key goes that a team needs from its first start, with the line's form
`export NAME='VALUE'`, and that `connector keys list` and `connector keys set` take over once the team is set up.
`.env.example` and `.env.seed.example` have their lines in that form, so a line copied by hand looks like one that the
command writes.

The guides that sign in to Claude also say to open `claude` once afterwards. A bot can't answer Claude's own first screens,
the text style and the security notes, so no bot gets ready until a person has been past them.

Getting started also says which of the offered folders for the services to take, the one in your own home, and where the
team's file goes when you add bots to it with `bot create` first: `$DATA/local/<fleet>/fleet.yaml`. It says that
`host update apply` works without a commit, too.
