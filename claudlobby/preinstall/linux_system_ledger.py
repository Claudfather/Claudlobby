"""Earlier System tools leaves whose completed card already leaves what this revision
of Claudlobby needs from root. pack_linux_system.py writes it and copies it into
host-install-v1.sh; never part of the leaf, which it names. LEAF is sha256 of
linux-system-v1.sh; CONTRACT fingerprints what the card leaves that this revision
relies on; SUFFICIENT maps each earlier leaf, newest first, to (its CONTRACT, why
the change to the next newer leaf is optional). A changed CONTRACT empties it."""
LEAF = "b58b1a6fe36f9a06000807fe5cac2a79403564c5b3118ee7dae08a6dfe605f1e"
CONTRACT = "414c00051ae8eb0986215415c7fec22588d83764ff161d48c95bc653c023a60b"
SUFFICIENT = {}
