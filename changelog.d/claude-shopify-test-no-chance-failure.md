### Fixed — the Shopify skill's own test no longer fails by chance

- Two checks in `library/skills/shopify/test.sh` piped text into `grep -q` under `pipefail`. When grep found the word and left before the text was written, the match counted as a miss and the whole test failed. Both now compare in the shell (#2428).
