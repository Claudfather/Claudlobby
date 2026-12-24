### Added — Get a team's result as a folder of its own, and give the team your newer files

For a project that came from a folder on this computer. No command gives a team such a folder yet; that comes next.

- `claudlobby project bring-back PROJECT` puts the team's version in a new folder beside yours, such as "shop from the team, 24 December". Your own folder isn't changed. It says what is new, changed and gone, and what isn't in it, such as your `.env`. If you use git, it gives you one line to take everything over, or says why there is none.
- `claudlobby project take-latest PROJECT` gives the team what you added, changed and removed since the last time. The team's own work stays. Where you both changed the same places, your files wait beside the team's until its lead combines both.

Both show first what would happen, and do it only with `--yes` and the code of that review. Only a version you approved comes back.
