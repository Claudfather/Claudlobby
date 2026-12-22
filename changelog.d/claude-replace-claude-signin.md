### Added — a person can replace a saved Claude sign-in

A computer whose Claude sign-in had ended could not be given a new one from the website: it refused with `already_linked`.
The computer run's start now also takes `link_claude: "replace"`. Its card says `replaces: true`, and the saved sign-in
stays in `.env` until Claude has made the new one. `link_claude: true` still never replaces a saved sign-in. Bots that
are running keep their old sign-in until they start again.
