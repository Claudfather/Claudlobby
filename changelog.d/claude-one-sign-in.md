### Removed — the direct browser sign-in to a computer

The owner service answers only the website's connected sessions; the direct browser sign-in made for the pages that were removed is gone. Its addresses (`/api/owner/status`, `pair`, `login`, `renew`, `logout` and `actions/*`) and reads that carry its cookie now get the refusal of any unknown address. `/owner` still says that the service is up, and pairing, the workspace link, connected sessions and local grants are unchanged.

A service without the website's addresses answers only `/owner`. The SSH carrier no longer has a `status` operation: it reads a session with `session-status`. The owner database keeps its shape, so an existing one opens as before.

The mission and permission decisions that only the direct sign-in carried are gone with it: use `claudlobby config mission` and `claudlobby task permission` on the computer, or the website's confirmed answer.
