### Fixed — the test of a refreshed Git index no longer trusts the clock

It needs files and an index that carry the same second. It took the clock's word for that,
and once on GitHub the files carried another second than the clock showed. That test and
the one after it now look at the seconds the files carry.
