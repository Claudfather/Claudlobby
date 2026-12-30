### Added — allow answers from the website at the computer

`claudlobby host owner connect` asks for writing to your teams and answering their bots' questions with one yes. A team that
you could only write to until now gets a question of its own the next time the command runs, and nothing changes for it
before your yes.

`claudlobby host owner revoke-messages` ends both for a team, and says so first. `claudlobby host owner revoke-answers` ends
only answering. `claudlobby host owner status` shows the two separately, and `allow-actions` takes `answers`.
