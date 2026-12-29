### Changed — An update that is refused because of edits says so to its caller

When team files on a computer have edits that are not in use yet, `claudlobby host update apply` refuses a new version, stops nobody and now ends with exit status 10. The installer's `update` answers `edits_pending` for it, so a page can tell the person to run `claudlobby config apply` there. When a file can't be read, or the updater is an older one, the answer is `unavailable` as before.
