### Fixed — the workspace chat stays readable while an update restarts the team

An update (a team start or a change to a team's projects) stops the computer's owner service, the server behind the
workspace chat, while it publishes the new code and settings. The update now stops that service last before the
recorder and starts it first after the recorder, so it is away only while the cutover needs it. While the view checks
the connection again by itself, the chat keeps the conversation it last read for the room and says "Restarting your
team…" (or "Reconnecting…" when the computer had not said a change was under way), and the composer's access line says
the same instead of asking for a connection check. Nothing is sent from the kept copy: the composer still follows the
real reads, and a send made before the restart is still held for restarting bots as before.
