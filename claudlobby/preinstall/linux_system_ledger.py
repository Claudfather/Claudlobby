"""Earlier System tools leaves whose completed card already leaves what this revision
of Claudlobby needs from root. pack_linux_system.py writes it and copies it into
host-install-v1.sh; never part of the leaf, which it names. LEAF is sha256 of
linux-system-v1.sh; CONTRACT fingerprints what the card leaves that this revision
relies on; SUFFICIENT maps each earlier leaf, newest first, to (its CONTRACT, why
the change to the next newer leaf is optional). A changed CONTRACT empties it."""
LEAF = "7f85e44e5bc0a79d4ecbbacb2ba901843d45f8e074e96705a3fa2595c97c9a37"
CONTRACT = "d3ea0ed45da06a935b680d09f796fbd53cd4fe995d34b5d4b47e3f50731de126"
SUFFICIENT = {}
