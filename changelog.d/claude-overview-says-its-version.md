### Added — the workspace's overview says which version a computer runs

`GET /api/overview`, and the same read for a connected page, now has `host.version`: the installed commit of Claudlobby.
A page that offers an update can say whether one is there without a look of its own at the computer. It is null when the
computer doesn't know its version, and a computer that was not updated leaves it out. Both mean "can't tell".
