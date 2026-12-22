### Removed — Claudlobby's own web pages, and `claudlobby plane open`

Opening `http://127.0.0.1:8899` in a browser no longer shows a page. Every screen now
belongs to the website, so Claudlobby stops shipping screens of its own: the page on port
8899, the pages of the private owner service, and `claudlobby plane open`, which opened
the first one.

The reads stay. `claudlobby plane view` and its background service keep running on the
same port and answer the same read-only JSON under `/api/`, plus `/healthz`. Nothing
changes in an installed service, its settings or an update. What a screen can read and do
is listed in `documentation/architecture/front-end-contract.md`.

On the private owner service, `/owner` answers one plain line saying the service is
running, so the setup commands can still tell that it is up.

### Changed — a first pairing starts from the website's setup

`claudlobby host owner setup`, typed in a terminal on a computer that is not paired, now
stops at once, changes nothing and says to open setup on the website. It used to wait for
a page that is gone. On a paired computer the command works as before.
