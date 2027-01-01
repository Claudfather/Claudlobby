### Added — A bot's question to you can offer choices

- A bot can give its question two to four choices, each with a short name and one line about it, and say which one it would take: `task escalate --choice NAME [LINE]`, two to four times, with `--recommended N`.
- `claudlobby task question show` lists them by number, and `task question answer QUESTION_ID --choice N` takes one. `--text` adds something to it, and `--text` alone is an answer in your own words, as before.
- The reads a screen works with carry the choices, so that it can show them as buttons under the question, and say which one an answer took.
- A question without choices, and every question asked before this version, reads and is answered as before. A team that keeps no words keeps no choices either.
- Team leads are told to give choices where you choose between a few ways. One question at a time stays.
