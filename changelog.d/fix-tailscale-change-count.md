### Fixed — setup admits a Tailscale release whose version carries a change count (#3617)

Tailscale 1.106.6 reports its version as `1.106.6-1-t30c547a20-g232ccd588`. The `-1` is a change count, which Tailscale adds to a stable build made from a release-branch commit that has no patch tag yet. Setup did not know that shape and refused the release as `unrecognized`: the System tools card and the workspace entry preflight both answered `native_version_unqualified`.

One optional change count is now admitted by `claudlobby/plane/native_versions.py`, by the installer's copy of it in `host-install-v1.sh` and by the packed leaf `linux-system-v1.sh`. The count is never part of the release found or of the comparison with the minimum, and any other malformed version is still refused.

This is a required root change. Once the website pins the new files, a computer that already ran the System tools card is asked to run it once more.
