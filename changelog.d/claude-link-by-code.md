### Changed — approve a website link by typing the eight digits its page shows

`claudlobby host owner confirm-workspace` asked for a 43-character code at a hidden prompt.
It now asks for the eight digits the website shows, which both sides work out from the
signed request. The digits only choose a request: the terminal still shows what it is for and asks
before it approves. It takes three codes at most, for one mistyped or run out, and a
computer that already has a link says so first. Guided setup is unchanged.

Every `Type WORD to continue` question of `claudlobby host owner` and of permission decisions
now drops what was typed or pasted before it was on screen, so one paste can't answer two
questions.

### Added — a page can ask whether its own link was approved

`POST /api/owner/workspace/link` answers the paired owner, on the website's page only,
whether exactly this account and workspace is linked, whether another link is in the way, or
neither. It works before any link exists, once workspace storage is prepared, and opens no
session.

### Fixed — a clock a few seconds off no longer refuses the website's signed notes

Linking a workspace and opening a connected session compared the time a note was signed
with this computer's clock to the second, so a clock two seconds off refused every link, and
one a second behind refused sessions. Both now allow the five seconds the signature check
already allowed.
