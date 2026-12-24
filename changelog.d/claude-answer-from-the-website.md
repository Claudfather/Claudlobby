### Added — answer a bot's question from the website

A person can answer a bot's question from the website, as they already can with `claudlobby task question answer`. The answer
is recorded once, goes to the bot that asked, and approves nothing. Pressing twice never says it twice.

Answering has a permission of its own. A connection that may send messages can't answer until the person allows it at the
computer. The question that allows it is not in this change yet, so nobody can answer from the website until it is. Taking the
permission back stops the answers that have not gone out yet.

A task now lists the questions asked on it, each with its answer, and a team's conversation lists the answers people gave. A
waiting question says "start the team first" when its team keeps no words and its bot is not running, on the website and in
`claudlobby fleet inbox`.
