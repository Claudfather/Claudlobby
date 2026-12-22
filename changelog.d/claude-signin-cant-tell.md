### Fixed — setup no longer says "not linked" when it can't tell

When the computer's `.env` was there but couldn't be read, `provider.state` in `setup/state` said `not_linked`. It now
says `unknown`. A sign-in that replaces a saved one is shown in `provider.signin` while the saved one is still in use, so
a page that was closed can go on with it.
