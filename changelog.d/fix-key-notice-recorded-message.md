### Fixed — a key notice is a message its bot can check

The hourly key check ends its notice to a bot with a receipt line, and that line named a message the Plane did not hold, so `message receipt` answered `not_found` for every key notice. The check now records the notice first, as a message from `system:key-check`, and then how its sending went, so the bot's own receipt check reads `received` and `delivered`. A notice the Plane cannot record is still sent, without the receipt line. Rooms shows a key notice as one event line, not as a chat message.
