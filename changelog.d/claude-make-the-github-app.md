### Added — this computer can have a team's GitHub App made and keep its key (#3403)

The part of the key window that gives a team a GitHub App of its own, without the page for it, which comes next. So nothing opens it yet, and `claudlobby connector link github --existing` stays the way to link an App.

- It names the account by the team's projects, asks GitHub whether that is a person or an organization, and has what GitHub's own form is to be filled in with: a private App for that account alone, without webhooks, with what bots' work needs and nothing else. Changing the files of GitHub Actions is off unless the person wants it.
- Once the person has confirmed at GitHub, this computer fetches the App's number and key itself. It saves both at once, since GitHub gives the key only this time. The key is a file that only the account of the bots can read, under `state/keys/`, as every other key file.
- Then it asks GitHub until the person has chosen the App's repositories, saves where the App is, and restarts the bots whose settings give them the team's App. It says which repositories of the team's projects the App doesn't reach, and which permissions it lacks.
- A link that breaks off goes on from the saved key. A disk that refuses the key gets it again, for as long as the window is open. A team that has an App gets no second one, unless that App is on no account yet.
