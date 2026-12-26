### Fixed — an update that a restart of the computer cut off can be ended (#3988)

When the computer went down while an update waited for the bots, or while it stopped them, `claudlobby host update continue` refused every time. The bots' services were down, and it said that no command clears this. A newer update was refused as well, and no bot could start. Now `claudlobby host update continue` goes on, and at its end every bot that ran before is up again.

- A bot passes its stop once its session is proven gone, whatever its service is doing, as long as the service is still enrolled and loaded as before. The service is then stopped as any bot's is.
- On a Mac, launchd loads the services of stopped bots again when the computer starts. `continue` unloads them once more before it switches any file.
- A Mac can give its disk another device number when it starts. So `continue` no longer compares that number for a bot's saved conversation, or for the folders in which the update switches its files. Everything else that it compared still has to match.

As before, nothing goes on by itself after such a restart: a person has to run `continue`. The stop is made by the version that is installed at that moment, so this counts from the update after the one that brings it.
