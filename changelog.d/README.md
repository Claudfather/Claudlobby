# Changelog fragments

Each PR adds its changelog entry here, as a file of its own, instead of editing
`CHANGELOG.md`. A PR that edits `CHANGELOG.md` conflicts with every other open PR
that does; a new file conflicts with nothing. Once a week, a roll-up moves the
files into `CHANGELOG.md` and deletes them.

## Your fragment

- **Name:** `changelog.d/<head branch>.md`, with each `/` in the branch name written
  as `-`. The branch `fix/1234-short-name` adds `changelog.d/fix-1234-short-name.md`.
- **Text:** the entry exactly as it should read in `CHANGELOG.md`: a heading
  `### <Category> — <what changed>`, then what changed and why:

  ```markdown
  ### Fixed — what a reader would notice, in one line (#1234)

  What changed and why, in a few sentences.
  ```

- **Categories:** Added, Changed, Deprecated, Removed, Fixed, Security, Docs.
- One file can hold more than one entry, each under its own `### ` heading.
- A PR that needs no entry says why in its description, on a line of its own:
  `Changelog: none — <why>`.

## The check

The `Changelog fragment` check (`.github/workflows/changelog.yml`) passes a PR that
adds an entry to its fragment, or whose description says why it needs none. It
refuses a fragment under any other name, a heading not in that form, and a new
entry written straight into `CHANGELOG.md`. It runs the default branch's copy
of `bin/changelog.py`, so a PR that edits the script is still judged by the old one.

It reads what the PR's **Files changed** shows: the changes from where the PR's
head meets the live tip of its base branch, not the base the PR was opened against,
so a stacked PR is not charged with a PR its base has merged since. If the base has
already merged this exact head with a merge commit, the check uses the base tip
just before that merge.

A PR whose head collects other PRs, merged with GitHub's merge commit (`Merge pull request #N from
<owner>/<branch>`), may carry each one's fragment, named after that PR's own head
branch, when that merge commit added it. Such a PR still needs an entry in its own
fragment, or a `Changelog: none — <why>` line, even when its other fragments came
from sub-PRs. The exemption trusts GitHub's default merge-commit subject: a squash
merge, a subject renamed at merge, or a repository setting that changes the default
merge message leaves no subject it can read, so the fragment counts as misnamed and
the check fails closed. Merge sub-PRs with GitHub's default merge commit, or move
the entry into the branch's own fragment. Git cannot tell GitHub's subject from the
same subject typed by hand in `git merge -m`, so such a merge passes too: the
exemption saves moving entries, and is no proof that a sub-PR was reviewed.

## The weekly roll-up

On a branch off fresh `main`, run:

```bash
python3 bin/changelog.py assemble
```

It moves every fragment into `CHANGELOG.md`, directly under `## [Unreleased]` and
newest merge first, and deletes the fragments. Commit the result unchanged, with
nothing else, and open it as an ordinary PR with `N/A: docs-only` under its
`## Rollout check`. The check recomputes the roll-up from the fragments it deletes
and refuses one that drops, adds or changes anything. With `--version X`, the
entries go under a new `## [X] - <date>` heading instead.
