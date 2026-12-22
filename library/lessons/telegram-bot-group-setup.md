---
title: Telegram bot group permissions setup
description: Fix BotFather privacy mode so bots can see all group messages, not just @mentions
---

Telegram bots default to server-side privacy mode that filters group messages before they reach the bot. Only @mentions and direct replies are delivered. To enable full group participation:

1. **Disable privacy mode** via @BotFather: `/setprivacy` → `Disable`
2. **Kick and re-add the bot** to the group — Telegram requires this for the privacy change to take effect (server-side quirk)
3. **Set `telegram.require_mention`** on the bot in `fleet.yaml`: `false` if it should see all messages, `true` for workers that should only respond when tagged. The compositor writes it into `access.json` as `requireMention`, and each generate overwrites a hand edit there. The change applies at the next generate, so ask the operator to run it

After this, the bot sees ALL group messages. Set `require_mention: false` for manager bots (who need to see everything) and `require_mention: true` for workers (who respond only when dispatched or tagged).
