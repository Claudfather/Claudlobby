"""Earlier System tools leaves whose completed card already leaves what this revision
of Claudlobby needs from root. pack_linux_system.py writes it and copies it into
host-install-v1.sh; never part of the leaf, which it names. LEAF is sha256 of
linux-system-v1.sh; CONTRACT fingerprints what the card leaves that this revision
relies on; SUFFICIENT maps each earlier leaf, newest first, to (its CONTRACT, why
the change to the next newer leaf is optional). A changed CONTRACT empties it."""
LEAF = "95d0220ccfb304240a3cf3fe98d2fea5d8b8cdbf9c3f1a0604d34840e5e53f5a"
CONTRACT = "8a55cf5cb23ceed0ed30c3ff4ea61e113acc51457a7c309635869ff5ea642a60"
SUFFICIENT = {}
