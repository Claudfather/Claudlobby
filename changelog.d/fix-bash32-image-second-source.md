### Fixed — a hiccup at Docker Hub no longer turns the tests red

Three tests run in Docker's image of bash 3.2 and skipped themselves when Docker Hub did not answer, which made more skips than
the run allows. They now try a few times and ask a second registry for the same image. If neither gives it, they say that the
image could not be downloaded.
