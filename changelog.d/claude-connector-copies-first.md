### Fixed — The guides download a new service's server before the bot restarts

The guides for Google Search Console and Meta Ads said to run `claudlobby host cache warm` after `claudlobby config apply`. By then the bot has restarted, and it started that service without the downloaded copy. They now name the download first. The README of the connectors says which command installs those copies and which doesn't.
