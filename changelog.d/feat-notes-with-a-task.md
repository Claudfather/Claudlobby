### Added — `assignment deliver --notes` puts the titles of vault notes under the instructions

The lead names two to four words, and the title and date of at most three notes of the vault set for the lead's bot go
under the instructions, so that the worker can start from what the vault already has. `--show-notes` only shows those
lines. Titles and dates go along, never a note's text. A search that finds nothing, fails or takes more than ten seconds
does not stop the delivery, and the answer says which. Without the option nothing is searched.
