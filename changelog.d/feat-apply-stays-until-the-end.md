### Changed — `host update apply` stays until the update has ended

At a terminal, `claudlobby host update apply` and `continue` printed the update's whole record as one line of JSON and
came back while the update had only begun. Now they show in one line what the update does, and at the end they say that it
is done and how long the bots were away, or why it stopped and the command that goes on. The exit status says the same.
Once the update's own job has taken over, closing the terminal or Ctrl-C ends only the watching. The same command again
joins the update that runs. For a script nothing has changed: when the output is no terminal, or with `--json`, it gets
the JSON at once.
