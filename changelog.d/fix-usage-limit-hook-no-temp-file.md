### Fixed — the usage-limit hook writes its records where the temporary folder takes no file

`usage-limit-hook.sh` read its Python program from a here-document. Bash before 5.1 puts one in a temporary file, so
where none could be made the hook wrote no usage-limit or refused-sign-in record and cleared none. The program is now
a quoted word in the script, and needs no file. The plane record of the stop is sent by another part, unchanged here.
