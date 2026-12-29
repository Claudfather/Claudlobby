---
title: Help with setup
description: Missing programs, setup's error messages, and the questions macOS may ask
---

# Help with setup

Setup installs none of the programs below and never uses `sudo`. Install what is missing, open a new terminal, and run the same command again with the same inputs. [Prerequisites](../getting-started.md#prerequisites) has the full list.

## Programs

| Program | Check it with | Where to get it |
|---|---|---|
| Git | `git --version` | [git-scm.com](https://git-scm.com/downloads) |
| Python 3.10 or newer | the check in [getting started](../getting-started.md#prove-the-python-executable-once) | [python.org](https://www.python.org/downloads/); on Debian you may also need the `python3-venv` package |
| `tmux` | `tmux -V` | [tmux's install page](https://github.com/tmux/tmux/wiki/Installing) |
| `jq` 1.6 or newer | `jq --version` | [jqlang.org](https://jqlang.org/download/) |
| Claude Code | `claude --version` | [Claude Code setup](https://code.claude.com/docs/en/setup) |

Step by step for one kind of computer: [a Mac mini](mac-mini-setup-guide.md) (its package step uses [Homebrew](https://brew.sh)) or [a Raspberry Pi](pi-setup-guide.md).

Bots do not use your terminal's `PATH`. They look in the folder of the `claudlobby` command, `/usr/local/bin`, `/usr/bin`, `/bin`, `~/.local/bin`, `~/.bun/bin`, `~/.npm-global/bin` and, on a Mac, Homebrew's `bin`. A program installed anywhere else can pass your check and still be missing for a bot.

## What setup says

| Message | What to do |
|---|---|
| `unavailable: required bot runtime executable: …` | Install the programs it names (of `tmux`, `claude` and `jq`). |
| `unavailable: installed package or native user manager` | Setup could not read its own package or your user's service manager (launchd on a Mac, systemd on Linux). On Linux, run it from a login session of that user. |
| `Git preparation refused` | It does not say why. Check Git, the repository address and version you gave, the Python check above and your network. |
| `Git preparation filesystem or executable …` | Check that the folders you gave can be written and that the programs above run. |
| `… the hooks need jq 1.6 or newer` (from `host doctor`) | Update `jq`. |

On Linux, bots that should keep running after you sign out need "user lingering", which an administrator turns on.

## Questions macOS may ask

Claudlobby installs services for your user (launchd agents on a Mac). macOS can show windows of its own for this. **These are not checked here**: we have not tried them on a fresh Mac for this page.

- **Command line developer tools.** A Mac without them opens a window when `git` first runs. If that install fails, see [Command Line Tools](mac-mini-setup-guide.md#phase-2-install-command-line-tools-clt).
- **Background items.** macOS may say that a new item can run in the background. The bots are started by such items, so leave them allowed.
- **Access to your files.** macOS may ask before a program reads Desktop, Documents or Downloads. Keeping the installation, data and project folders elsewhere avoids this.

A Mac that restarts starts your user's services only once that user has logged in.
