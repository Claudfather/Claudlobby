### Added — The workspace's Bots tab shows each bot in plain words

The Bots tab now shows a card for each bot in the chosen team: its role and what it does (the starter team's words), the model it runs on, whether auto mode is on, and what it is told, with Show all for a long paragraph. It is read only and comes from the inventory read the view already makes. It reads only while the Bots tab is open, at most once a minute, and never shows an alias, a mode's raw name or an equipment id. `tests/fixtures/bot-words.json` keeps the view's role and model words equal to `plane/team_words.py`.

### Changed — A workspace opened from the website no longer shows Team settings

The website's road already refuses every instruction edit. The connected view now offers none, so Team settings, which could only end in a refusal there, stays hidden. The enrolled owner Plane and the command line keep it.
