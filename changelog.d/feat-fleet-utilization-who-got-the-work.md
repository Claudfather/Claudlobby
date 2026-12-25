### Added — `fleet utilization` says who got the work (#1541, #1643, first part)

A manager could see how busy each bot was, but not who had been given the work. For
each bot the table now shows, over the last 7 days, the tasks it got, how long it had
no open task, what it finished and what it passed on to another bot, what is open, the
median time from the assignment to its end, and the busy share. One line names the
bots that got nothing; the manager, who hands the work out, is not counted there.
`--json` has the last 24 hours too, and the tasks that were given back, failed or
taken back.
