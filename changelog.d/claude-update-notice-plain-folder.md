### Fixed — the daily look for updates runs on a computer whose data is in a plain folder (#4144)

`notify-behind.sh` skipped every computer whose data folder is not a Git checkout, which is how a managed installation
sets one up. Nobody there heard of a newer version. It now compares the version that runs with the source that the
installation was prepared from, and sends the same notice as elsewhere, with the command that applies the update. A
current version stays quiet. The installation's own checkout is only read: what is new is fetched into a temporary
folder that goes when the job ends. The tools beside Claudlobby are looked at there too, also when that source does not
answer. If the record of the source cannot be read, a notice says that nothing was compared.

A computer that is linked to the website gets no such notice about Claudlobby: the website offers its updates, and the
job's log says so. A link that cannot be read counts as a link.
