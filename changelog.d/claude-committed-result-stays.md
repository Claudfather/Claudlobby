### Fixed — an approval, an answer or a merge that was recorded is no longer reported as failed (#4158)

After recording a permission request, a decision on one, the end of a question or a project merge, the command also read the whole task, and used nothing of it. When that read failed, the command said that it could not reach its storage, although the result was recorded. These commands no longer read the task there. Trying again with the same request ID still changes nothing twice, and commands that answer with the task still read it.
