### Changed — a project team's mission is the goal, in the person's own words

A team started from the `project-team` template no longer carries working rules in its missions. Its mission is exactly the goal it was started with, or none, and each bot's own mission is one plain sentence. The lead's rules are in a new file, `library/expertise/project-team-lead.md`, which the fleet manager gets and no other bot does, together with the permission to run `claudlobby project merge`. Nobody lists that file: change `fleet.manager`, and the rules move with it. Teams that already exist keep their missions, and their manager gets the new file with the next update.

Each bot on the team is now told the `role:` its team file gives it, so a renamed reviewer with a new mission still knows that it reviews, and `bot show` lists it for the lead. Teams without that line go by the bot's mission and then its name, as before.
