### Added — a page that says how to replace a key (#3401)

`documentation/runbooks/replace-a-key.md` has the steps in order: see where a key comes from, make the new one, save it,
restart the bots, read whether the old one can go, and check. It also covers a key that every team reads, a key that is a
file, one in fleet.yaml, a Telegram channel or a Claude settings file, a key that stops working, taking a key away, and
giving a computer that was set up again its keys and sign-ins. The key commands, the list of events, the backup page and
the GitHub App page link to it.

The module map has `claude_signin.py`, and the script reference says what `usage-limit-hook.sh` keeps when Claude refuses
a bot's sign-in.
