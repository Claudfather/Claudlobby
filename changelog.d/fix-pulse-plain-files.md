### Fixed — the pulse opens the record of a resume only if it is a plain file

When a usage limit still holds a bot some minutes after its reset, `fleet-pulse.sh` reads the bot's `data/.limit-resumed`, so that the alert can say whether keepalive has already resumed it. The pulse now opens that file only if it is a plain file, as it already does with `data/.limit`. Anything else in its place counts as no record.
