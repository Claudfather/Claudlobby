### Added — the owner service can read this computer's own name on Tailscale

`origin` may be left out of `host.jobs.plane-owner`, and `--origin` out of `host owner serve`.
The service then asks Tailscale for this computer's own name when it starts, and waits while
Tailscale is signed out or still starting. When the computer has been renamed and Serve sends
a request for the new name, the service ends and starts again under it. A computer whose
settings give an origin works as before.
