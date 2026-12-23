### Added — a turn that ends on an error is recorded, and the manager is told (#3126)

When an API error ended a bot's turn, the bot sat idle in the middle of its task and nothing said so. The bot's `StopFailure` hook now records `turn_failed` with the error's name, and `data/.turn-ended` names it too. While nothing has come after such a turn, the five-minute pulse tells the fleet manager, once for each stop, and sends the line again only while it has reached nobody, for a day at most. When the bot is the manager itself, the fleet's alert channel gets it as well, once until a turn has ended normally; the manager's pane gets it again once the manager has worked since, or after six hours. A turn that ends normally closes it.

The event list says what the manager does: send the bot one message, and it carries on from where it stopped. Usage limits and refused sign-ins keep their own alerts.
