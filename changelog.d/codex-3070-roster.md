### Fixed — runtime canary roster (#3070, #415)

The offline canary writes the block YAML layout read by the original supervisor. The new `canary up --with-undeclared-dir` check verifies that pulse reports a missing worker and ignores an undeclared directory.
