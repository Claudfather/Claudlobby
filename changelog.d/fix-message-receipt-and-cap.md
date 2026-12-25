### Fixed — a message whose marker is cut by the paste frame gets its receipt (#3137)

Claude Code frames a long paste in `<pasted_content>` tags, and the closing tag can fall inside the marker that a
delivery ends with. The receiving hook can take the tags out, but when the cut lay inside the word it first looks for, it
dropped the prompt before that. The message was there, and `message receipt` said that nobody had received it. A framed
prompt now always gets as far as that repair. A long paste without a marker costs one short Python start, and still
records nothing.

### Fixed — a refused message body names its own cause (#3392)

`message send`, `message reply` and `assignment deliver` answered "message body is empty, invalid or over the byte cap"
whatever was wrong. They now say which it is. For a body that is too long they name the limit in bytes and what to do.
