### Fixed — a note whose reason breaks the rules counts as one that can't be read

`bot leave-alone` takes a reason of one line, 1 to 200 characters that can be seen. The same rules now hold when the note is read: one whose reason breaks them counts as a note that can't be read. It counts until its own end, and only a person can take it away. Other notes read as before.
