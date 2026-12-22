### Added — `bot show` reports the size of a bot's composed CLAUDE.md, by source (#1674)

`claudlobby bot show BOT` gains `claude_md_size`: the size in characters of the CLAUDE.md a fresh compose writes, beside the 150,000 warning line; the five largest parts by kind, name, tier and path; the rest that the template and fleet configuration add; anything unattributed; and whether the installed file equals the fresh compose. `--parts` lists every part. A compose that fails reads `unknown`, with the reason.
