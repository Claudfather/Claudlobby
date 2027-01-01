### Added — A team can leave the connections of your Claude account alone

`account_connectors: false`, under `fleet.defaults` or on one bot, means the bot doesn't use the connections, such as Gmail or Google Calendar, that you added to your own Claude account. The ready-made teams now ship with it, so a team you start from one of them doesn't use those connections. A team that already exists keeps what it does today. `config validate` refuses a bot that lists `gmail` or `google-calendar` while its connections are off.
