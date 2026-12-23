### Added — a person can replace a saved Claude sign-in

A computer whose Claude sign-in had ended could not be given a new one from the website: it refused with `already_linked`.
The computer run's start now also takes `link_claude: "replace"`. Its card says `replaces: true`, and the saved sign-in
stays in `.env` until Claude has answered once with the new one. When Claude turns the new one down, or can't be reached,
the sign-in ends with `new_signin_refused` or `new_signin_untested` and nothing changes. `link_claude: true` still never replaces a saved sign-in. Bots that
are running keep their old sign-in until they start again.
