### Changed — keep a managed update tied to the settings it reviewed (#3447)

The updater can keep pending edits out of a software change and bind a settings publication to the installed version. Both use the existing update record and service plan. These two kinds of request keep an incomplete restart notice open for recovery under their original request ID.
