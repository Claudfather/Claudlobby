### Changed — a card shown before a computer's connection changed asks again

When a computer is paired or linked again while a card to start a team or to sign in to Claude is open, that
card is no longer accepted: the person goes back and gets a fresh one. The workspace offers a Claude sign-in only
under the connection it was approved for. A person who connects their own computer again can still answer the teams
they started, under the same name. Another person who takes over the computer sees those requests and can't
answer them yet.

The Claude link run ends with `setup_denied` where it named `workspace_binding_required` or
`workspace_native_owner_required` before, and says so before its card when it already knows.
