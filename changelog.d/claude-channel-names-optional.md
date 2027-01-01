### Fixed — conversations and task details open when the file with channel names is damaged (#4158)

`state/plane/channels.json` is optional and gives a Telegram destination its name. When its bytes were no readable text, every conversation and every task detail failed to open. Such a file now counts as malformed, like one that is not JSON: the destination reads `Telegram`, its raw address stays hidden, and the names are back once the file is corrected.
