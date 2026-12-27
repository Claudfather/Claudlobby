### Added — write down a weekly-limit figure once, and every manager sees how old it is (#2461)

Managers stopped work, or went on with it, on a figure that somebody had told them hours ago, and nothing said how old it was. Now a person writes down what they read: `claudlobby host usage-reading record --used 90 --source "usage page"`. From then on `claudlobby brief` has one line for every manager on that computer, for example `week 90 % used, read 3h24m ago (usage page)`. The short brief at a bot's start does not have it.

- The reading written last stands, also when it names an earlier time than the one before it. With `--read-at` it can say when the figure was read, and with `--login LABEL` each login has its own. When the shared record can't be reached, the command says so and nothing is kept for later: write it down again.
- The figure is shown until the week starts again at `--resets-at`. Without `--resets-at` it is shown for 7 days after the reading, also when the week starts again sooner. After that the line says that the week has started again and shows no figure.
- Nobody asks the provider, no sign-in is read, nothing is worked out ahead, and no work is stopped or slowed. The command refuses a bot and a timer.
