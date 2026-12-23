### Added — setup says when the computer's Claude sign-in was refused

`provider.state` in `setup/state` is `signed_out`, with `signed_out_since`, when a sign-in is saved and Claude refused a
bot that uses it. It is `linked` again once a new one is saved, or while another bot that uses it has
used a tool since. `provider.can_replace` is true while
the computer would take a new sign-in in place of the saved one, and is left out otherwise.

### Fixed — setup no longer says "not linked" when it can't tell

When the computer's `.env` was there but couldn't be read, `provider.state` in `setup/state` said `not_linked`. It now
says `unknown`. A sign-in that replaces a saved one is shown in `provider.signin` while the saved one is still in use, so
a page that was closed can go on with it.
