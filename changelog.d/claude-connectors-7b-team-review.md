### Added — A bot delivers a review with one command, and the pull request shows what the team found (#2188)

`claudlobby --json task review OWNER/REPO --pr N --commit FULL_SHA (--approve | --request-changes) --body-file FILE --request-id UUID` posts a bot's review on the commit it read, files its reviewed report and sets a commit status named "Team review". With `--assignment ID` the report ends that assignment's task; without it, it goes to the manager. The review is always a comment that says a bot wrote it, never GitHub's own approval. The command writes the verdict line from the flag, so a body with a verdict line of its own is refused.

The status follows `claudlobby task reviews`: failure while any reviewer's newest verdict asks for changes, success for an approval of the newest commit, and pending when nothing on record says that somebody else opened the pull request. Nothing is posted for a person, for the bot on record as having opened the pull request, for a closed pull request or for an older commit. Run again after a break, the command finds what is done and does only the rest.

`claudlobby task reviews` now also says which of this computer's bots opened each pull request (`opened_by`), from the record of its `gh pr create`. Under the guardrail `merge-policy-auto-admin`, a manager does not merge a pull request for which nothing is on record.

To show the status, a GitHub App needs the permission "Commit statuses: read and write", which its owner approves on GitHub. Without it the review and the report still go out, and the command says that there is no status. A bot can set this status itself, so it protects nothing: only a person's own approval on GitHub is independent.

The protocol `same-identity-fallback` is gone. A fleet file that still lists it gets a warning that names the command, and its bots still start. The opt-in guard on public writes also reads the text this command posts, and any text given to it, to `gh` or to `git` as `/dev/stdin`.
