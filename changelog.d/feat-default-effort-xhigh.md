### Changed — the seed and example teams start at xhigh effort, not max

The seed fleet, the example fleet and the add-a-bot question now give `xhigh`, because a new team should not start at the highest effort level before anyone has chosen it. `max` is still a valid value, and a `fleet.yaml` of your own keeps what it sets. A team made with `fleet setup --template` sets no effort level, as before. The question and the `--effort` help list every level.

### Fixed — a bot added to the seed team no longer fails to load without an effort line

The seed's fleet-wide `defaults.effort` read `default`, which is not an effort level, so a bot that inherited it was refused. It now reads `xhigh`.
