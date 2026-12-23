### Fixed — tests that start a web server no longer wait 35 seconds on GitHub's Macs

Python's web server looks up the name of the address it listens on, and GitHub's Macs
take 35 seconds to give up on 127.0.0.1. No test reads that name, so the lookup is
skipped in tests.
