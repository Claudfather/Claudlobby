### Removed — two skills nothing installs (#2967)

The skills `cost-vs-quality` and `review-status` are removed from `library/skills/`. No bundled setup (fleet example, seed, template or archetype that composes skills) uses them. `status-personal` and `eng-status` stay because they are in use, and `plan-health-audit` stays because the `fleet-dispatch-capability` protocol still points at it by path. A fleet that lists a removed skill in its `fleet.yaml` gets a "skill-missing" warning from `config validate` and the link is skipped.
