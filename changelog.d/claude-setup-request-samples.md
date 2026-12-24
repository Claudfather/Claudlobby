### Changed — the workspace card names the computer's owner

The card that links a workspace (`bind_workspace`) now says whose computer it is: `principal` and `host_uid`, under the keys the owner's own card uses. The yes counts for that owner and that link only; when the owner changes while the card waits, nothing is linked. The other keys stay as they are, and every published website version accepts the two new ones.

`tests/fixtures/front_end_contract/` now also holds what a new computer asks before it starts: every card of the setup run in `runs/computer.json`, and the plans of the system step in `setup/root.json`. Where a card shows only a hash, the sample has the file it is of. They come from the real code over an invented computer, and `tests/test_front_end_contract.py` fails when one changes.
