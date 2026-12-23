### Fixed

- A test of a bot start's lock no longer leaves a Python process running for ever. It
  released its child and ended without waiting, so its folder could be gone before the
  child looked for the release. The child now also ends when its folder is gone, or after
  two minutes.
