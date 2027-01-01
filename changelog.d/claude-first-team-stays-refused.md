### Fixed — a first team that was refused stays refused, and one that stopped part way can go on

When one of the last checks of a team's start refused it, the person was told that the team did not start, but what had been prepared for it stayed on the computer. Now a refusal there clears it, as an earlier refusal already did. To start the team, the person asks for it again.

Registering a new team's names happens while the computer's services are stopped. When that failed, `host update continue` refused every time and the services stayed stopped. Now `continue` registers them again, so the list is whole even when the first try stopped half way. While the cause lasts, it says what went wrong. No name or entry is recorded twice.
