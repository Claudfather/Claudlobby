### Changed — A team's start card names the account its bots run in

- The card of a team you put together, and the card of one more bot, said "Run commands on this computer under your account." on every computer. That was wrong where the bots have an account of their own.
- They now say "Run commands on this computer as NAME.", and add it when that account is in an administrator group: that it has administrator rights without a password, or behind its password.
- The cards also carry this as data (`runs_as`): the account's name, whether the website's setup prepared it as the bots' own, and what the computer shows of administrator rights. A screen can word it from that.
- The computer never says that an account has no administrator rights: it can't see that without root. For the account that the website's setup makes, the data says only that the setup prepared it.
- To find out, the computer asks `sudo` only about an account that is in an administrator group. Any other account is not tried, so no card of such an account leaves a try in the computer's security log.
