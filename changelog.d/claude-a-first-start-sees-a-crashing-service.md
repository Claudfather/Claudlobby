### Fixed — a first start says when one of its services does not answer

On Linux, at the end of a computer's own first start, one without a team, the recorder and the service behind the workspace chat are now asked whether they answer. Before, a service that stopped right after its start could count as started.

- **When one does not answer,** the start does not read as finished. The message names the service: "The recorder (plane-daemon) of this computer was started, but it does not answer and may keep stopping."
- **`claudlobby host update continue`** asks both again. Once they answer, the start is finished.
- **Nothing changes** for a service that is switched off, for a first start with a team, on a Mac, and for ordinary updates. A service that only waits for Tailscale is not named, but the start takes 15 seconds longer then.
