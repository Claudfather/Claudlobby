### Fixed — cold-start prepare empties only its own tree, and the scrub works on macOS

`coldstart-harness.sh prepare --dir` takes a new path, an empty directory or a tree an earlier
prepare made, and refuses other directories, symbolic links and paths containing `..`. `reap`
deletes the recorded tree only while it is still the one prepare made. The environment scrub in
the cold-start procedure now runs on macOS bash and zsh, and the procedure says that `reap` also
removes what others created since `prepare`.
