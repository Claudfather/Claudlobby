### Security — the GitHub guards cover the App's tools (#3399)

The mention guard now rewrites `@handle` in the posts of every GitHub server, the App's `github-app` and plugin servers included, where it matched only `github` before. It decides by the tool's name, so a shell command whose text merely names a server is still checked as a command. A monitor bot is denied the merge tool of both GitHub servers.

### Security — a failed GitHub App login never posts as the owner (#3399)

The GitHub App's tool server no longer starts on `GITHUB_PAT` when the App's login fails, which made a bot post as the owner. It waits for the App's login instead. Its log and the `auth_mint_failed` alert name the fix: correct the App's key, then restart any bot whose GitHub tools did not start.
