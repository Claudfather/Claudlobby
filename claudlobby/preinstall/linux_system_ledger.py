"""Earlier System tools leaves whose completed card already leaves what this revision
of Claudlobby needs from root. pack_linux_system.py writes it and copies it into
host-install-v1.sh; never part of the leaf, which it names. LEAF is sha256 of
linux-system-v1.sh; CONTRACT fingerprints what the card leaves that this revision
relies on; SUFFICIENT maps each earlier leaf, newest first, to (its CONTRACT, why
the change to the next newer leaf is optional). A changed CONTRACT empties it."""
LEAF = "13b58e8ec822d1f7f9116a3984081ca6227b95d63d54a59f29db366d27231daa"
CONTRACT = "3327b5c1d83d6952e174edd4d5077bf24fad7349e90b1841621611c3cfe03285"
SUFFICIENT = {}
