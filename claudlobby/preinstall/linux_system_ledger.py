"""Earlier System tools leaves whose completed card already leaves what this revision
of Claudlobby needs from root. pack_linux_system.py writes it and copies it into
host-install-v1.sh; never part of the leaf, which it names. LEAF is sha256 of
linux-system-v1.sh; CONTRACT fingerprints what the card leaves that this revision
relies on; SUFFICIENT maps each earlier leaf, newest first, to (its CONTRACT, why
the change to the next newer leaf is optional). A changed CONTRACT empties it."""
LEAF = "86c7583cfbe05e0e7976ec87d87b6745e4d4d5190aa96a683e69a1b4c9351d45"
CONTRACT = "ab457e7e68c3a0b74fe605e5a6cacd4b8a1253799f79b38c333d43c809c113e4"
SUFFICIENT = {}
