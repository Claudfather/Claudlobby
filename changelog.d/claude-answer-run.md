### Added — answer a team's request from the workspace, one confirmation per answer (#3397)

A team's request for your approval (adding work to a project, and the deploy, spend and delete requests) can now be answered from the workspace on your computer's own run, one request at a time. A yes shows one card that the computer builds only from its own records: the request, its task, the project and its git repository, and the reviewer's own report naming that exact commit (or "No review of this commit"). The yes is recorded under the name the team was started with and the team's lead is told; "Not yet" records a decline without a card. No standing approval is created, and the approved work is still done by the team's lead afterwards. A new `setup-requests` read lists what is waiting, and `setup-state` now carries how many requests wait (`team.requests_waiting`, at most 99). The project team's reviewer now starts a verdict with `APPROVE <full commit>` or `CHANGES <full commit>` so the card can show it.

A new read-only `claudlobby task permission list` shows the same waiting requests on the command line (add `--json` for full rows).

A run repeated after a lost reply answers again with the same decision (and sends the lead's notice if it never went) instead of saying the request is no longer waiting.
