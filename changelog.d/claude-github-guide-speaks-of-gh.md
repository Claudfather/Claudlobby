### Changed — GitHub's guide tells a bot to use `gh` (#3402)

- The guide of the `github` connector names `gh` commands for the usual work: list and read pull requests, create an issue, open a pull request, comment on a line, search code. What holds for the GitHub server's tools stands in a section of its own, for a bot that has them.
- A bot where nobody is signed in to GitHub says so to whoever gave it the task, with the command that failed, and goes on with its other work. A refused login is no reason for it to look for another key.
