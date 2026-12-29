### Added — the heavy-job slot runs a type check or a lint when asked

`heavy-slot.py run -- npx tsc --noEmit` now runs in the slot, with the queue, the memory reading, the stop line and the record of every other run. The same goes for `vue-tsc`, `eslint`, `next lint` and the package scripts for them. The hook does not send them there: a bot's own `tsc` or `eslint` starts as before. The refusal for any other command now says that it is not on the slot's list.
