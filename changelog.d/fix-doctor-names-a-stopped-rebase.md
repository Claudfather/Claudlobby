### Fixed — `doctor` names a stopped rebase in the vault (#1650)

`claudlobby host doctor` said "no upstream — pushes are not configured" for a vault whose rebase had stopped part-way,
and for one on a detached HEAD, and let both pass. It now names each of them and warns. The line says first how to keep
the commits that no branch holds, and only then how to go on.
