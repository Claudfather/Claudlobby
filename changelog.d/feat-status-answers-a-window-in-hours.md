### Added — `/status` answers for a window in hours, from the record (#815)

A manager asked "what did we ship in the last 3 hours?" finds `/status`. For the
window it reads the tasks that ended, the merged and open pull requests and the
issues filed, writes one line per piece of work, and names what it could not read.
