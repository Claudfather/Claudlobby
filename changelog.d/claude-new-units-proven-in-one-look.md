### Changed — An update asks once about all the services it adds

- On Linux a computer's first start and a team's start are through sooner. Before an update adds services and timers, it makes sure that none of them is there already. It used to ask the computer's service manager about each one by itself, several times over. Now it asks once for all of them, when it is prepared and again right before it switches the files.
- Every check stays. Each service must still be seen absent, and one that is there already stops the update with the same words as before.
- When the service manager has no answer for all of them together, or none for one of them, the update asks about each of those by itself, as before.
- A Mac has no such question for many services, so nothing changes there. The update that installs this change still asks one by one, because the version before it does the asking.
