### Changed — a pull request runs the Linux harness only when it changes what the harness tests

A pull request that changes only documents (`documentation/`, `README.md`, the changelog) runs the pinned lists and the
tests that read documents, not the whole Linux suite. Main's Linux runs still hold everything.
