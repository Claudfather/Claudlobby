### Fixed — a refused Telegram post without a description is named too

`tg-post.sh` names a refused post by a fixed phrase. Three replies had none, or a wrong one. A refusal without a
description is now "the answer gave no reason, HTTP 400", on standard error, in the JSON and in the post's record. JSON
with neither `ok` nor a description is named by its size and status, as a page is. A page just below 64 KB is named by
its size or as longer than 64 KB, no longer by an exit of `curl`. After a refused post, `error` in the JSON is always a
text.
