### Fixed — a briefing waits for the input box to clear (#3606)

A briefing that came due while the bot's input box held text, or showed a menu, was tried once, refused by the send and lost until its next scheduled time. `briefing-trigger.sh` now defers such a slot like that of a busy bot (`briefing_deferred`, with the reason `input_held` or `menu_open`) and sends it once the box is clear, inside the same retry window.

### Fixed — the check-in beat comes every 45 minutes, not every 60 (#2341)

The timer ticks every 15 minutes, and a beat is recorded a few seconds after its tick. So the third tick after a beat always found the 45-minute gap a few seconds short and waited for the fourth. `manager-checkin.sh` now reads a gap of 15 minutes or more as two minutes shorter.
