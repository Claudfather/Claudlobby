### Changed — `message wait` prints the reply, not only its ID

- Without `--json`, `claudlobby message wait` printed two IDs, yours and the reply's, and a second command showed the reply. Now the reply stands under that line: a line with its ID, who wrote it, to whom and whether its text is whole, and then the text. The text keeps its line breaks and tabs; every other control character is written out, for example `\u001b`.
- Where the text is withheld or cut, the output says so, in the words of `message show`.
- A program that takes the whole output as two IDs must read the first line only, or pass `--json`. With `--json` nothing changes.
