### Added — the workspace's overview says how Claude is signed in on a computer

`GET /api/overview`, and the same read for a connected page, now has `host.claude`: whether a Claude sign-in is saved,
whether Claude has refused it, and whether a new one can take its place now. A page can offer that, or say what to type at the computer, without
the setup read, which not every session may ask. It doesn't say which account it is. It is null when the computer can't
tell, and a computer that was not updated leaves it out. Both mean "can't tell".
