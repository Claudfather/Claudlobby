### Added — answer a bot's question from the computer, once, on the record

`claudlobby task question answer QUESTION_ID --text "…" --request-id UUID` answers a question a bot asked a person. The answer
is recorded first and then sent to the bot that asked, once; the command says whether the bot has it. The question then
leaves the inbox, the task card and the list of what waits. Only a person at the computer's own terminal can answer, and an
answer approves nothing: merge, deploy, spend and delete still need their own approval. `task question show` reads a
question and its answer, and `task question withdraw` lets the bot that asked, or its team's lead, take one back. A team
whose records keep no words keeps none of the answer's words either. `fleet inbox` now writes out control characters in titles,
questions and notes.
