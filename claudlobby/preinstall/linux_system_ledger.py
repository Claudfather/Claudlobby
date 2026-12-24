"""Earlier System tools leaves whose completed card already leaves what this revision
of Claudlobby needs from root. pack_linux_system.py writes it and copies it into
host-install-v1.sh; never part of the leaf, which it names. LEAF is sha256 of
linux-system-v1.sh; CONTRACT fingerprints what the card leaves that this revision
relies on; SUFFICIENT maps each earlier leaf, newest first, to (its CONTRACT, why
the change to the next newer leaf is optional). A changed CONTRACT empties it."""
LEAF = "a4f5b2d14ed850fb2ca9c1f6c32161b730da26ba4997c32bf5cff19e28097026"
CONTRACT = "402211bb29b8f5068a49955fb7d3139bca0a01d2b55d2b09375b46517f56f65c"
SUFFICIENT = {}
