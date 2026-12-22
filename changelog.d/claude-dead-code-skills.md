### Removed — three skills nothing installs (#2967)

The skills `cost-vs-quality`, `plan-health-audit` and `review-status` are removed from `library/skills/`. No bundled setup (fleet example, seed, template or archetype that composes skills) uses them. `status-personal` and `eng-status` stay because they are in use. A fleet that lists a removed skill in its `fleet.yaml` gets a "skill-missing" warning from `config validate` and the link is skipped.

### Fixed — the dispatch protocol names the lens files where clauDNA keeps them (#2967)

`fleet-dispatch-capability` told a manager to have each worker read `skills/<lens>/SKILL.md`. clauDNA keeps its `/ironclad` lenses at `skills/ironclad/lenses/<lens>.md` (and `adversarial-review` as a skill), so the protocol now has the manager write that absolute path, and the lens result contract, into each worker's instructions. `README.md` now counts 53 skills.
