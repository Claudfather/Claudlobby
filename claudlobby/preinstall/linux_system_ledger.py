"""Earlier System tools leaves whose completed card already leaves what this revision
of Claudlobby needs from root. pack_linux_system.py writes it and copies it into
host-install-v1.sh; never part of the leaf, which it names. LEAF is sha256 of
linux-system-v1.sh; CONTRACT fingerprints what the card leaves that this revision
relies on; SUFFICIENT maps each earlier leaf, newest first, to (its CONTRACT, why
the change to the next newer leaf is optional). A changed CONTRACT empties it."""
LEAF = "847009cedd84dd46cfd7f8fa9e7b881cafaa1e05747a3dd803a67346a4aadcac"
CONTRACT = "77ab04377e3234a6460f3814cb2d94af3dd86e3934b8279e9914f1539e279cad"
SUFFICIENT = {}
