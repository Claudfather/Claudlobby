### Fixed — changed permissions on the bot lock no longer block `bot stop`, `bot start` and `bot restart`

All three were refused once the permissions of `state/bot-lifecycle.lock` had changed. Claudlobby now sets them back, and
those of `state/stop-requests` too, as long as this account owns them and no other account can change them. Otherwise it
still refuses. The other files in `state` have to keep the permissions they had, `state/host-uid` above all, so copy and
restore that folder with its permissions.
