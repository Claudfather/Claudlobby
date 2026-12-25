### Fixed — the emails skill reads sent mail before it proposes a reply (#2600)

The skill only read unread inbound mail, so it could list an answered email as needing action and propose a second reply. It now checks sent mail by the triage skill's rule: it lists answered mail apart, and it says so when sent mail cannot be read.
