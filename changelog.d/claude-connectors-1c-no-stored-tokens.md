### Security — no stored GitHub App tokens (#3399)

`git` no longer keeps GitHub App tokens. The composed git settings put a shared cache in front of the App helper, and every bot on a computer shared it, so a bot could be handed a token of another bot's App for the same repository. Each git connection now asks the helper for a new token, as `gh` already did at each call, so a replaced App key counts at once. A bot's own App values now reach only that bot, and the validator no longer warns about them. Closes #1286.
