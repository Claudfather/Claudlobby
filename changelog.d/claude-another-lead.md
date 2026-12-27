### Added — Another bot can run a team, from the workspace

A team that was put together in the workspace, with two bots or more, can get another lead. Any bot of it can: the two change places, and the team comes out as if it had been made with this lead. Names, voices, models, missions, conversations and open tasks stay with each bot.

- **One card says all of it:** what the lead does from then on, what each of the two may do more or no longer, how many tasks are open, which approved requests the new lead has to ask for again or can use again, and which bots restart. Each rule that comes or goes belongs to one line of the card. If one belongs to none, the change is refused.
- **`overview` tells** in `takes_lead` whether another bot can run a team, and in `lead_change` where such a change stands.
- **Both bots read it once they are back:** the new lead that it runs the team and how many tasks are open, the other one that it doesn't any more.
- **The greeting of a new team stays with the bot that led at its start.** `claudlobby message open` answers a later lead with `not_a_goalless_start`, which its first prompt tells it to skip.
- **Refused, each with its own word:** a bot that doesn't run or can't come back, a request of the present lead that waits for an answer, a lead that is connected to a Telegram chat, and a team's file with something of its own in a place that has to change.

The computer half only: no page sends `set_lead` yet.
