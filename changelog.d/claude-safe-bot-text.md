### Changed — one browser module turns bot text into page nodes

`claudlobby/plane/ui/bot-text.js` is new. It holds the message formatting and the link check that were inside `app.js`, and builds everything from elements and text nodes, never from HTML: `plainText` for a name or a reason, `messageNodes` for a message (bold, inline code, bullet lines and line breaks) and `webLink` for an address, which becomes a link only when it opens the site it shows. All three write hidden and direction-changing characters out, for example `[U+202E]`, using the same list as the website.

Nothing changes on screen. `app.js` now draws message text and checks report links through the module, and asks it to leave hidden characters as they were sent, which is what the page has always done. A line with a very long run of spaces after a bullet is drawn without a delay.

The website's Plane publisher accepts only the files in its lock list, so the next pin has to add `bot-text.js`.
