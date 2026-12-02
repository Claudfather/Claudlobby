### Removed — three legacy fleet layout converters (#2959)

`claudlobby migration env`, `data`, and `cron` moved data from a pre-Claudlobby fleet directory. Neither of the two first-class hosts had that source directory when they were checked on November 21. The three commands now return usage error 2.

`migration memory`, `migration lessons`, `migration status`, `migration workstreams`, and `migration workstream-backfill` remain available. The shared private writer still serves fleet setup, bot creation, and the compositor.
