### Fixed — a new key file is no longer taken for the old one

`connector keys set NAME --file` tells an old key file also by its number on the disk, so that it finds one that was moved or that a link leads to. When the old file was deleted while the question was open, Linux could give that number to a file that the save itself wrote. The command then said that the restarted bots still ran with the old key, and asked to keep that key. It no longer takes a file that it just wrote for the old one.
