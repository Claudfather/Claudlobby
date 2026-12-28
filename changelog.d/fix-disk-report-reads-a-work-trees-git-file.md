### Fixed — the disk report keeps a work tree's age when `head` fails after its reader has left (#1619)

On a system whose `head` fails once the reader of its output has left, the disk report can show a work tree as "age unknown" until the folders are next measured, up to a week later. It now reads the work tree's `.git` file with a reader that reads to the end. A tree of unknown age is kept, so nothing is removed by this.
