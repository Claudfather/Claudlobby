### Fixed — a pull request's full file list is the paginated read

The GitHub integration notes, their README and the review-flow protocol name `gh api --paginate repos/OWNER/REPO/pulls/N/files --jq '.[].filename'` as a pull request's full file list, and say that `gh pr view N --json files` stops at 100 files, exits 0 and prints no warning.
