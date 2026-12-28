### Fixed — a refused Telegram post is named by a fixed phrase

When a post through `tg-post.sh` is refused, the script now says in its own words what came back: "the answer was not
Telegram's JSON, 162 characters, HTTP 502", "no answer, curl exit 28", or Telegram's description as one line of at most
200 characters. The post's record holds the same words. Before, a reply that was not JSON was printed as it came, and
the record said only "rejected". The script's standard output is now JSON in every case, with the same keys as before.
