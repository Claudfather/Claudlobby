### Docs — the validation guide runs the harness through its own test (#2622)

The guide showed `bash harness/validate-bot-change.sh`, which exits 2 without a named test CLI. It now runs the harness through its test with `bin/test-local.py`, which gives it an export, an environment and a `HOME` of its own. Two other testing pages drop a line about required checks that was out of date and put a removed fixture in the past tense, and the P3 summaries plan runs the harness the same way and says to merge `main` in instead of rebasing.
