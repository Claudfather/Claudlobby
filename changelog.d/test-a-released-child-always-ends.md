### Fixed — two tests no longer leave a process running for ever

One tests the lock a bot's start holds, the other a killed holder of the heavy slot.
Each released a process it had started and ended without waiting for it. When the test's
folder was deleted before that process looked again, it waited for ever. Both now also
end when their folder is gone, and at the latest two minutes after they started.
