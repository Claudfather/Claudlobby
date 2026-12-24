### Fixed — tests that depended on the computer they ran on, or could skip their set-up unseen (#1958, #3124, #3246, #1689)

- Tests of a missing tool put `/usr/bin` on their PATH, so they failed on a computer that has the tool there. They now get
  the system's tools without that one. Three such tests failed on a computer that has npx, vcgencmd or claude there; three
  more had the same weakness.
- The fixture that checks which `claudlobby` command the tests use refused a correct one when the path of the virtual
  environment is long or holds a space. The installer then writes a small shell launcher, which names its Python on the
  second line.
- Ten test helpers linked the real scripts into a made-up folder only when no `lib` folder was there. Any fixture that made
  one would have switched the link off without a word. Six of the links were read by nothing and are gone, one test now uses
  the scripts directly, and the other three fail when they find another folder there.
