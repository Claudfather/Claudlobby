### Changed — a team lead answers a person's message in one step

A lead used to look up who wrote a message, make up a request ID and only then reply. Now its first step is the reply: the answer itself where it can be given right away, else one line that says what it does next.

- **`message reply` needs no `--request-id`.** It makes one from the message and the text, and returns it. The same command run again finds its first run and never sends twice. An ID of your own works as before.
- **The result of the reply shows who wrote the message,** from the records. A lead still takes new work only from a person.
- **Longer work still starts with one line to the person.** The two rules in `inbound-acknowledgment` that contradicted each other are one now.

### Changed — `claudlobby` commands start faster

Every command compiled Claudlobby's own code again. Now the compiled code is kept in `pycache/` in the installation folder, beside the checkout. Measured on a Mac, a reply takes 0.37 s instead of 0.50 s, and reading a message 0.27 s instead of 0.36 s.
