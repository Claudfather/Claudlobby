### Added — `inventory` and `equipment` say which bot its team names as manager

Each bot in `/api/inventory`, and `/api/equipment`, now has `manager`: the bot that `fleet.yaml` names as the team's manager, the same value as in `/api/org`, or null when the team itself has no record. `reports_to` stays what the bot's own file says, which is null both for the manager and for a bot whose file says nothing, so a screen could not tell those two apart. Both reads now go through the recorded configuration once instead of once for each kind of record.
