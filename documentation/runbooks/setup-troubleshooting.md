---
title: Help with setup
description: Missing programs, setup's error messages, and the questions macOS may ask
---

# Help with setup

Setup installs none of the programs below and never uses `sudo`. Install what is missing, open a new terminal, set the command's variables again and run it once more. [Prerequisites](../getting-started.md#prerequisites) has the full list.

## Programs

| Program | Check it with | Where to get it |
|---|---|---|
| Git | `git --version` | [git-scm.com](https://git-scm.com/downloads) |
| Python 3.10 or newer | the check in [getting started](../getting-started.md#prove-the-python-executable-once) | [python.org](https://www.python.org/downloads/); on Debian you may also need the `python3-venv` package |
| `tmux` | `tmux -V` | [tmux's install page](https://github.com/tmux/tmux/wiki/Installing) |
| `jq` 1.6 or newer | `jq --version` | [jqlang.org](https://jqlang.org/download/) |
| Claude Code | `claude --version` | [Claude Code setup](https://code.claude.com/docs/en/setup) |
| Node.js, for connectors that start through `npx` | `npx --version` | [nodejs.org](https://nodejs.org/en/download) |
| uv, for connectors that start through `uvx` | `uvx --version` | [uv's install page](https://docs.astral.sh/uv/getting-started/installation/) |

Step by step for one kind of computer: [a Mac mini](mac-mini-setup-guide.md) (its package step uses [Homebrew](https://brew.sh)) or [a Raspberry Pi](pi-setup-guide.md).

A bot does not use your terminal's `PATH`. A program outside the usual system, Homebrew and user bin folders can pass your check and still be missing for a bot. That is also so for Node.js from a version manager such as nvm, which only your terminal knows about.

## What setup says

| Message | What to do |
|---|---|
| `unavailable: required bot runtime executable: …` | Install the programs it names (of `tmux`, `claude` and `jq`). |
| `connector copy … npm not found` or `… uv not found` | Setup goes on. Install Node.js or uv before you start the team, or the bots don't get that connector's tools. If the team runs already, install it and restart the bots that use the connector. |
| `unavailable: installed package or native user manager` | Setup could not read its own package or your user's service manager (launchd on a Mac, systemd on Linux). On Linux, run it from a login session of that user. |
| `Git preparation refused` | It does not say why. Check Git, the repository address and version you gave, the Python check above and your network. To change the address, version or Python, use a new, empty installation folder. |
| `Git preparation filesystem or executable …` | Check that the folders you gave can be written and that the programs above run. |
| `… the hooks need jq 1.6 or newer` (from `host doctor`) | Update `jq`. |

## Questions macOS may ask

Claudlobby installs services for your user (launchd agents on a Mac). macOS may ask about these things. **We have not tried them on a fresh Mac for this page.**

- **Command line developer tools.** A Mac without them opens a window when `git` first runs. If that install fails, see [Command Line Tools](mac-mini-setup-guide.md#phase-2-install-command-line-tools-clt).
- **Background items.** macOS may say that a new item can run in the background. Bots start from such items, so allow them.
- **Access to your files.** macOS may ask before a program reads Desktop, Documents or Downloads. Keeping the installation, data and project folders elsewhere avoids this.

A Mac that restarts starts your user's services only once that user has logged in.
