### Fixed — A bot that an update stopped no longer stays down for hours because of a note to leave it alone

An update restarts a bot also when somebody asked with `bot leave-alone` that nothing does, and the note is over with the bot's new session. When that start failed before the bot had a session, the note went on, and keepalive did not bring the bot back until the note ran out, up to 72 hours later. The note now ends once the update has stopped the bot. A bot that the update found without a session, and doesn't start, keeps its note.
