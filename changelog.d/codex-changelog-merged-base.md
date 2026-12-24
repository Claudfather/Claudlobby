### Fixed — late changelog checks still see the merged pull request

When a pull request merged before its check ran, the check could report a missing
entry even though the fragment had landed. It now checks the original changes
against the base branch as it stood just before the merge.
