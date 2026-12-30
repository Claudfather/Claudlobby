### Added — a team gets its own GitHub App from a page in the browser (#3403)

`claudlobby --fleet TEAM connector link github` opens a page of this computer that has GitHub make an App for the team. The app can open the same page for its owner, as it does for a key.

- The page asks whose repositories the team works in and says what the App may do there. Then it goes to GitHub with everything filled in. You confirm the App there and come back.
- This computer fetches the App's key from GitHub itself and saves it at once. No page, website, log or message ever has it. The key is a file that only the account of the bots can read.
- You choose the App's repositories at GitHub, and the page sees that by itself. It restarts the bots whose settings give them the team's App, and says what is left to write in `fleet.yaml`.
- A link that broke off goes on with the same command. While an update holds this computer up, the page keeps GitHub's answer and tries again by itself. When GitHub may have made an App that can't be used here, the page and the command say so, and what to do with it.
- `connector link github --existing` stays as it was, for an App that is there already and for a computer without a screen.
- The window for a typed key no longer says "No key was changed" on a page whose link or code was used before, since that page can't know it.
