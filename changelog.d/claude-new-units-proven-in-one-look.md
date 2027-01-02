### Changed — An update asks once about all the services it adds

- Before an update adds services and timers, it makes sure that none of them is there already. On Linux it used to ask the computer's service manager about each one by itself, several times over. Now it asks once for all of them, when it is prepared and again right before it switches the files. A computer's first start and a team's start make far fewer calls for it; how much time that saves has not been measured.
- Each service must still be seen absent by the same checks, and one that is there already stops the update with the same words as before. The service manager's folders are read once for the group, where each single question read them again; every later step reads them anew before a file is written.
- When the service manager has no answer for all of them together, or none for one of them, the update asks about each of those by itself, as before.
- A Mac has no such question for many services, so nothing changes there. The update that installs this change still asks one by one, because the version before it does the asking.
