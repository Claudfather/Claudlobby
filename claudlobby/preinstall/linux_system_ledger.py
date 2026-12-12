"""Earlier System tools leaves whose completed card already leaves what this revision
of Claudlobby needs from root. pack_linux_system.py writes it and copies it into
host-install-v1.sh; never part of the leaf, which it names. LEAF is sha256 of
linux-system-v1.sh; CONTRACT fingerprints what the card leaves that this revision
relies on; SUFFICIENT maps each earlier leaf, newest first, to (its CONTRACT, why
the change to the next newer leaf is optional). A changed CONTRACT empties it."""
LEAF = "13b58e8ec822d1f7f9116a3984081ca6227b95d63d54a59f29db366d27231daa"
CONTRACT = "2b7d85f0f426c1858a7d60483f5e5ad8ba39081e5581884cfb4ba47570237817"
SUFFICIENT = {
    "c53907a6234dd4f94f18aabbb862a3a1e0fc015d61c978b6b736326047cfb2e9": ("2b7d85f0f426c1858a7d60483f5e5ad8ba39081e5581884cfb4ba47570237817", "gh as an OPTIONAL seed: package_plan, inspect_plan"),
    "c41b326aa5c0751dcaa6f3199aa1c39d118522600bbf3566d17ec5518a17b8d1": ("2b7d85f0f426c1858a7d60483f5e5ad8ba39081e5581884cfb4ba47570237817", "Tailscale releases from a minimum: NATIVE_VERSION, VersionRefusal, binding"),
}
