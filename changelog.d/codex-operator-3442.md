### Added — Follow a managed update and see when it needs help (#3442)

Follow one managed update with `host update status --watch`, or check it once with `--progress`. Both commands distinguish a verified live wait from an interrupted worker and accept `--expected-request UUID` to stay with the original operation. Add `--json` for one bounded progress frame per observation.
