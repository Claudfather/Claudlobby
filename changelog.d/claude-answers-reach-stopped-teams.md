### Changed — an answer to a bot that is down reaches it once it runs again

An answer to a bot's question is saved even when the bot is stopped. Until now the person had to start the bot and run the
same command again. Now the team's every-minute job sends the saved answer by itself, once, when the bot is running and its
input box is free. Until then `claudlobby fleet inbox` lists it: "saved; NAME does not have it yet, and it goes out once
NAME is running and its input box is empty", and `--json` has `attention.answers_on_their_way`. When the bot runs but is
signed out, at a menu or a question, without an input box, or has text in it, the line says that instead (`waits_for`), and
nothing is typed or tried meanwhile. An answer whose task ends first is not sent. One that can no longer be sent, because
the bot has left the team, stays in that list and says so. A team whose records keep no words keeps none of the answer's
either, so there the same command still sends it.
`task permission list` now writes out control characters in titles and targets.
