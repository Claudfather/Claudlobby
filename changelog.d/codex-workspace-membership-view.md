### Added — Show computers visible to an attached workspace

Allow the existing workspace read listener to mount a read-only directory for an independently verified workspace attachment. It reuses the listener’s dedicated Tailscale daemon and checks the website attachment generation before and after reading. The directory differentiates offline peers from unknown visibility and keeps Linux return targets visible even when SSH setup is unavailable. The installed listener continues to serve its existing routes until its lifecycle supplies a verified attachment.
