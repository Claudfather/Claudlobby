### Changed — Freshbox boot checks run on synthetic transcripts (#3070)

The freshbox harness now checks composed settings, tool use, permissions and
workspace trust in Python. Tests replay successful and failing boots with local
fixtures. The real boot still requires explicit opt-in with host authentication.
