### Changed — approve a website link by typing the eight digits its page shows

`claudlobby host owner confirm-workspace` asked for a 43-character code at a hidden prompt.
It now asks for the eight digits the website shows, which both sides work out from the
request. The digits only choose a request: the terminal still shows what it is for and asks
before it approves. A wrong or expired code can be typed again, three times at most, and a
computer that already has a link says so first. Guided setup is unchanged.

### Added — a page can ask whether its own link was approved

`POST /api/owner/workspace/link` answers the paired owner, on the website's page only,
whether exactly this account and workspace is linked, whether another link is in the way, or
neither. It works before any link exists and opens no session.
