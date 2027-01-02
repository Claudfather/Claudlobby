### Added — Answering the questions of a team that already runs can be allowed from the workspace

The computer half only: no page sends `allow_answers` yet. Until now a team whose start allowed messages alone could get answers only in the computer's terminal.

- One card, one yes, once per team. The card names the team, the name you have there and whose permission it is, and says what a bot makes of your answer and that it lasts until you take it back at the computer.
- From then on you can answer the questions of that team's bots from the website. A bot takes an answer as your own words. An answer approves no merge, deployment, spending or deletion.
- It is given to the person who may already write to that team, under the same name, and to nobody else. A team you may not write to is refused.
- Nothing is written when something the card showed has changed before your yes: the card is asked for again.
- No bot restarts. `claudlobby host owner revoke-answers --target-fleet NAME` takes it back, with the team's name; the card gives that line whole.
- `host owner revoke-answers`, and the five other `revoke-` commands that take back one team's permission (`revoke-messages`, `revoke-nudges`, `revoke-feedback`, `revoke-permissions`, `revoke-mission`), take the team's name with `--target-fleet`. Until now they took only `--fleet-uid`, which the card didn't give. `--fleet-uid` works as before, and is the way for a team that is no longer set up. A name this computer's configuration doesn't have is refused, and nothing is taken back.
