### Added — write down a weekly-limit figure once, and every manager sees how old it is (#2461)

Managers stopped work, or went on with it, on a figure that somebody had told them hours ago, and nothing said how old it was. Now a person writes down what they read: `claudlobby host usage-reading record --used 90 --source "usage page"`. From then on the brief of every manager on that computer has one line, for example `week 90 % used, read 3h24m ago (usage page)`.

- A newer reading replaces the one before. With `--read-at` it can say when the figure was read, and with `--login LABEL` each login has its own.
- Once the week has started again, at `--resets-at` or 7 days after the reading, the line says so and shows no figure.
- Nobody asks the provider, no sign-in is read, nothing is worked out ahead, and no work is stopped or slowed. Only a person at the computer can write one down.
