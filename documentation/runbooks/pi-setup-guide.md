# Raspberry Pi Setup Guide

Complete setup guide for preparing a Raspberry Pi 5 to run a Claude Code bot fleet.

## Base System

### OS

Raspberry Pi OS (Debian Bookworm, 64-bit). Flash with [Raspberry Pi Imager](https://www.raspberrypi.com/software/).

### Initial Config

```bash
# Update system
sudo apt update && sudo apt upgrade -y

# Set timezone
sudo timedatectl set-timezone America/New_York  # or your timezone

# Enable SSH (if not already)
sudo systemctl enable --now ssh

# Update Pi firmware (important — newer firmware is more SD/USB-tolerant)
sudo rpi-eeprom-update -a
sudo reboot
```

### SD card stability — strongly recommended

If the Pi will run 24/7 (which a fleet host does), apply this kernel cmdline param **before deploying**:

```bash
# Edit /boot/firmware/cmdline.txt — single line, APPEND to the existing line, do NOT add a newline:
sudo sed -i -e "s|\$| sdhci.debug_quirks2=0x4|" /boot/firmware/cmdline.txt
sudo reboot
```

**What it does:** drops the SD bus from UHS-I SDR104 (200 MHz, 1.8 V) to High-Speed mode (50 MHz, 3.3 V). Pi 5 + some SD cards have a known compatibility class of issues at SDR104 — the kernel logs `mmc0: Card stuck being busy! __mmc_poll_for_busy` and `jbd2/mmcblk0p2 blocked for 120+ seconds` events at random intervals, eventually wedging the system. The throttle eliminates this without needing a card replacement.

**Verify after reboot:**

```bash
cat /sys/kernel/debug/mmc0/ios | grep -E "clock|timing|signal"
# Expected:
#   clock:           50000000 Hz
#   timing spec:     2 (sd high-speed)
#   signal voltage:  0 (3.30 V)
```

Performance halves (~90 → ~45 MB/s sequential) — irrelevant for a fleet workload of logs + state writes. See `library/lessons/raspberry-pi/sdhci-uhs-quirk.md` for the full postmortem.

> **It reduces this class; it does not eliminate it.** The "eliminates" claim above predates
> counter-evidence and is being narrowed here rather than left standing. On a Pi 5 fleet host with
> the quirk **already applied and verified live** on `/proc/cmdline`, the kernel still logged
> `mmc_rescan` / `__mmc_claim_host` stalls on 2026-07-19, 07-21 and 07-29. The 07-19 trace is the
> stark one: successive lines of a *single* kernel stack trace are timestamped 10:02 through 12:28
> — over two hours to emit one trace — and that boot ends there.
>
> So: apply the quirk, it is cheap and it helps. But **do not treat it as a fix for a card that is
> failing.** If stalls persist under it, the remaining move is hardware — move the root filesystem
> to NVMe (the Pi 5 has the slot) rather than tuning the SD bus further. SD cards do not expose
> `life_time`, so wear cannot be read directly to confirm; persistence under the quirk is the
> signal you get.
>
> This matters more once a hardware watchdog is armed (below): a `pid1` blocked in uninterruptible
> D-state on a stalled controller is the failure most likely to trigger a reset, and it is invisible
> to `schedstat`, which measures runqueue wait and therefore records nothing for a D-state process.

**Note:** the legacy `dtparam=sd_overclock=N` and `dtparam=sd_disable_uhs=1` parameters from Pi 1-4 do NOT take effect on Pi 5 (different driver). Use the cmdline approach above.

## Required Software

### Node.js + npm

Required for MCP servers (most use `npx`). Bots do not read your shell's startup files: they look for `node`, `npx` and `claude` in `/usr/local/bin`, `/usr/bin`, `/bin`, `~/.local/bin`, `~/.bun/bin` and `~/.npm-global/bin`, so install Node system-wide, not through a per-shell version manager such as nvm. These are [NodeSource's](https://github.com/nodesource/distributions/blob/master/DEV_README.md) LTS commands. Keep global npm packages in `~/.npm-global`, so `npm install -g` never needs sudo.

```bash
sudo apt install -y curl
curl -fsSL https://deb.nodesource.com/setup_lts.x -o nodesource_setup.sh
sudo -E bash nodesource_setup.sh
sudo apt install -y nodejs

npm config set prefix "$HOME/.npm-global"
echo 'export PATH="$HOME/.npm-global/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc

# verify
node --version
npm --version
```

### Bun (for Telegram plugin)

```bash
curl -fsSL https://bun.sh/install | bash
echo 'export PATH="$HOME/.bun/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
```

### Python + uv/uvx (for workspace-mcp and other Python MCP servers)

```bash
# Python should already be installed. Install uv:
curl -LsSf https://astral.sh/uv/install.sh | sh
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
```

### tmux, Git and Python venv

```bash
sudo apt install -y tmux git python3-venv
```

### jq

Required by several `claudlobby/_runtime_scripts/` scripts (start-bot, reconcile-fleet, keepalive helpers, etc.) for JSON parsing.

```bash
sudo apt install -y jq
```

### Claude Code

```bash
# Install via npm
npm install -g @anthropic-ai/claude-code

# Authenticate
claude auth login
# Complete OAuth flow in browser (use SSH tunnel if headless)

# Then open Claude once: keep the text style, and press Enter past the security notes.
# If it asks whether to trust the folder, you can choose "No, exit".
claude
```

Don't skip opening `claude` once. A bot can't answer those first screens, so no bot gets ready until a person has.

### GitHub CLI

```bash
# Install (current official instructions — /etc/apt/keyrings/, not the older /usr/share/keyrings/ path)
sudo mkdir -p -m 755 /etc/apt/keyrings
curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg > /dev/null
sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list > /dev/null
sudo apt update && sudo apt install -y gh

# Authenticate
gh auth login
```

## Optional CLIs

Install these based on what your bots need to manage.

### Vercel CLI

```bash
npm install -g vercel
vercel login
# Complete browser auth via SSH tunnel
```

### Railway CLI

```bash
npm install -g @railway/cli
railway login
# Complete browser auth via SSH tunnel
```

### Neon CLI

```bash
npm install -g neon
neon auth
# Complete browser auth via SSH tunnel
```

### DigitalOcean CLI (doctl)

```bash
# Install the latest doctl release (check https://github.com/digitalocean/doctl/releases for the current version)
DOCTL_VERSION=$(curl -fsSL https://api.github.com/repos/digitalocean/doctl/releases/latest | grep -m1 '"tag_name"' | sed -E 's/.*"v([^"]+)".*/\1/')
wget "https://github.com/digitalocean/doctl/releases/download/v${DOCTL_VERSION}/doctl-${DOCTL_VERSION}-linux-arm64.tar.gz"
tar xf "doctl-${DOCTL_VERSION}-linux-arm64.tar.gz"
sudo mv doctl /usr/local/bin/
doctl auth init
# Paste API token from DO dashboard
```

### dbt Core (for data teams)

```bash
pip install dbt-snowflake  # or dbt-postgres, dbt-bigquery, etc.
```

### Tailscale (remote access)

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
# Authenticate via URL
```

## MCP Server Dependencies

Most MCP servers install on-demand via `npx` or `uvx`. Some need pre-installation:

### workspace-mcp (Gmail / Google Calendar)

```bash
# Installs on-demand via uvx, but needs a Google Cloud OAuth client:
# 1. Go to console.cloud.google.com
# 2. Create project → APIs & Services → Credentials → OAuth Client ID
# 3. Type: Desktop app
# 4. Copy Client ID and Client Secret
# 5. First run triggers OAuth flow — open URL in browser via SSH tunnel
```

### Notion MCP

```bash
# Installs on-demand via npx. Needs:
# 1. Go to notion.so/profile/integrations
# 2. Create integration → copy token (ntn_...)
# 3. Share target pages/databases with the integration
```

### Home Assistant MCP

`library/connectors/homeassistant/connector.yaml` runs the community server hass-mcp, pinned to one release, over
stdio through `uvx`; HA's built-in MCP server is not used. The host needs `uv`, which fetches a
Python 3.13 on first run if the system has none, and `claudlobby host cache warm` pre-fetches the
package so the first session start does not download it.

```bash
# Needs:
# 1. HA long-lived access token from HA dashboard → Profile → Security → HA_TOKEN
# 2. HA must be accessible from Pi (usually http://localhost:8123) → HA_URL
```

### MCP package downloads — Critical Infrastructure

Pinned MCP servers start from the copies under `$CLAUDLOBBY_ROOT/state/mcp/`, which a managed update, the daily `connector-copies` job and `host cache warm` install; a server with no copy starts from npx's cache (`~/.npm/_npx/`) or uv's. **Do not clear any of them** unless you understand the consequences:

- With warm cache: MCP servers start in ~1.5s (local resolution, no network)
- With cold cache: each package takes 30-60s to download on Pi hardware
- With 8 bots sharing the same packages, a cold cache causes catastrophic IO contention (SD card at 19 MB/s)

**Protected operations — do NOT run on a fleet host:**

```bash
npm cache clean --force    # clears ~/.npm/_npx/ among other things
rm -rf ~/.npm/_npx/        # cold start for every server with no copy
rm -rf "$CLAUDLOBBY_ROOT/state/mcp/"  # instant fleet-wide cold start regression
```

**Health check:**

```bash
# $CLI and $DATA are set in Getting started
"$CLI" --root "$DATA" --fleet <name> host cache warm --dry-run  # inspect missing packages
"$CLI" --root "$DATA" --fleet <name> host cache warm            # download missing packages
```

**Recovery if cache is cleared:**

```bash
# A stopped fleet stays stopped until you start it, so keepalive leaves it alone mid-warm
"$CLI" --root "$DATA" --fleet <name> fleet stop --now

# Re-warm the cache serially (not in parallel)
"$CLI" --root "$DATA" --fleet <name> host cache warm

"$CLI" --root "$DATA" --fleet <name> fleet start
```

> **If this procedure is interrupted**, the bots stay stopped until you run
> `fleet start`, which starts every declared bot.

The cache typically occupies 500-800 MB. This is expected and should not be reclaimed.

## SSH Tunnel for OAuth Flows

Headless Pi can't open browsers. Use SSH tunnels for OAuth:

```bash
# On your laptop — forward Pi's OAuth callback port
ssh -L 8000:localhost:8000 your-pi-host -N

# Then open the OAuth URL in your laptop's browser
# The callback redirects to localhost:8000 which tunnels to the Pi
```

For multiple Gmail accounts, each needs a unique port:
```bash
# Account 1: port 8000 (default)
# Account 2: port 8001
# Account 3: port 8002
# Give each account its own port variable in .env (GWS_<ACCOUNT>_PORT with instances:, GWS_PORT without); .mcp.json is generated, do not edit it
```

## Security Hardening

```bash
# Lock down the .env files: yours, then the data root's (root, fleet and bot).
# DATA is the data root from Getting started. Its line is skipped until DATA is
# set, so run this again after setting up a fleet.
[ -f ~/.env ] && chmod 600 ~/.env
[ -n "${DATA:-}" ] && find "$DATA" -name .env -type f -exec chmod 600 {} +
```

Before turning off password login, set up a key from your laptop: run `ssh-keygen -t ed25519` if you have no key, then `ssh-copy-id <user>@<pi-host>`. Confirm from a second terminal that key login works. Only then turn password login off:

```bash
echo 'PasswordAuthentication no' | sudo tee /etc/ssh/sshd_config.d/00-claudlobby.conf
sudo systemctl restart ssh
sudo sshd -T | grep '^passwordauthentication'   # prints: passwordauthentication no
```

Then the rest:

```bash
# Firewall
sudo apt install -y ufw
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow from YOUR_LAN_SUBNET/24 to any port 22
sudo ufw enable

# Brute-force protection
sudo apt install -y fail2ban
echo -e "[sshd]\nenabled = true\nbackend = systemd" | sudo tee /etc/fail2ban/jail.local
sudo systemctl enable --now fail2ban

# Disable unnecessary services
sudo systemctl disable --now cups cups-browsed ModemManager
```

### The `sudo` defaults every bot inherits

Every bot runs as your user and inherits its `sudo` rules (the README's [Safety model](../../README.md#safety-model)). Raspberry Pi OS ships two rules that matter here, both from its `raspberrypi-sys-mods` package:

- `/etc/sudoers.d/010_pi-nopasswd` gives the first user `sudo` with no password, and first-boot setup writes the name of the user you create into it. On a stock install `sudo -n true` succeeds, so every bot has root.
- `/etc/sudoers.d/010_global-tty` sets `Defaults timestamp_type=global`: once you type your password for `sudo` in any terminal, every process of your user, every bot included, can use `sudo` without one until that ticket times out.

What bounds a bot against these defaults is in the [Safety model](../../README.md#safety-model). The guard rail is the worker `sudo` deny (#2464): a worker's composed permissions deny `sudo`, and the fleet manager's do not. The wall is a separate OS user for the fleet, one with no `sudo` rules (#1606).

### Ask polkit what a bot may do

polkit is a second gate beside `sudo`. It decides who may reboot the host, change its network or manage its services, and on a host where you are logged in at the desktop it can answer for a bot as it does for that session. Ask it from a user service, which is where bots run:

```bash
systemd-run --user --wait --pipe --quiet sh -c \
  'pkcheck --action-id org.freedesktop.login1.reboot --process $$$$ && echo allowed'
```

`allowed` means every bot can reboot the host with no password. `systemd-run` reads `$$` as one `$`, so the shell gets `$$`, its own process ID. Ask the same of `org.freedesktop.login1.power-off`, and of `org.freedesktop.NetworkManager.settings.modify.system` for the host's network connections; `pkaction` lists every action. On a Raspberry Pi OS desktop all three print `allowed`, while managing services and installing packages still ask for a password. Only a separate account keeps these rights from the bots and leaves them with you at the desktop.

## Swap (Recommended for 4+ Bots)

**Set `CONF_MAXSWAP` as well as `CONF_SWAPSIZE`, or you silently get 2 GB.**
`/sbin/dphys-swapfile` hardcodes `CONF_MAXSWAP=2048` and clamps `CONF_SWAPSIZE`
down to it (`restricting to config limit: 2048MBytes`, easy to miss in the
output). Setting only `CONF_SWAPSIZE=4096` leaves you with half what you asked
for and no error.

```bash
sudo sed -i 's/^CONF_SWAPSIZE=.*/CONF_SWAPSIZE=4096/' /etc/dphys-swapfile
# raise the ceiling too — add the line if it is absent, it usually is
grep -q '^CONF_MAXSWAP=' /etc/dphys-swapfile \
  && sudo sed -i 's/^CONF_MAXSWAP=.*/CONF_MAXSWAP=4096/' /etc/dphys-swapfile \
  || echo 'CONF_MAXSWAP=4096' | sudo tee -a /etc/dphys-swapfile

sudo dphys-swapfile swapoff && sudo dphys-swapfile setup && sudo dphys-swapfile swapon
```

**Verify the number, do not trust the config:**

```bash
cat /proc/swaps        # Size column is in KB — 4194288 ≈ 4.0 GB, 2097148 ≈ 2.0 GB
free -h | grep Swap
```

**Before `swapoff`, check you have RAM to absorb it.** `swapoff` pages everything
back into memory; on a host already under pressure that can OOM. `free -m` should
show `available` comfortably above the in-use swap figure.

**The tradeoff, stated honestly:** on a stock Pi the swapfile lives on the SD
card, so more swap means more SD writes — and SD stress is itself a hang suspect
(see *SD card stability* above). Swap that absorbs a spike still beats a livelock,
but the two mitigations pull against each other. If the host has NVMe, put the
swapfile there and the tension disappears.

**Sizing signal:** if `/proc/swaps` shows the Used column near Size on a
199 MB default, the host is already swapping hard and this is overdue rather
than precautionary.

## Hardware watchdog (strongly recommended for unattended hosts)

A Pi running a fleet 24/7 will eventually hard-hang. Without a watchdog it stays
hung until a human power-cycles it — an overnight hang costs the whole night.
The BCM2835 watchdog is present on every Pi but ships **inactive**, and systemd
defaults `RuntimeWatchdogSec=off`, so out of the box nothing is watching.

```bash
sudo mkdir -p /etc/systemd/system.conf.d
sudo tee /etc/systemd/system.conf.d/10-claudlobby-watchdog.conf >/dev/null <<'EOF'
[Manager]
RuntimeWatchdogSec=14
RebootWatchdogSec=10min
EOF
sudo systemctl daemon-reexec
```

**Use 14s, not the 30s that circulates in most guides.** Check the ceiling first:

```bash
cat /sys/class/watchdog/watchdog0/timeout    # BCM2835: 15
```

systemd pings the watchdog at **half** the configured interval. Set a value above
the hardware ceiling and the driver clamps the timeout to its own maximum while
systemd keeps pinging on the longer schedule you asked for — so the device can
expire between pings and reset a perfectly healthy host. Stay strictly under the
ceiling; 14 on a 15s device gives a 7s ping.

**Verify it is actually armed** — enrolling is not the same as running:

```bash
systemctl show -p RuntimeWatchdogUSec          # RuntimeWatchdogUSec=14s
cat /sys/class/watchdog/watchdog0/state        # active
cat /sys/class/watchdog/watchdog0/timeleft     # counts down = being petted
journalctl -b 0 | grep -i 'hardware watchdog'  # "Watchdog running with a hardware timeout of 14s"
```

`RebootWatchdogSec` is separate: it guards the *shutdown* path so a reboot that
wedges still completes. 10min is the sensible default.

## Host jobs

`system.yaml` declares the host-level jobs. They are prepared and published with the fleet through the managed Git updater: first-time `fleet setup --plan-only` prepares them, `host update continue` applies the original operation, and later changes use `host update apply`. Follow the [cold-host walkthrough](../getting-started.md) and the [update guide](../fleet-update-lifecycle.md#managed-git-delivery) before enabling jobs; inspect their resulting state with `host doctor` and the systemd user journal.

## Installing the fleet

One supported pattern on Linux — systemd user services; the cron + tmux pattern was retired. Full reference: [install-patterns.md](../install-patterns.md).

### systemd user services (self-restarting)

Enable user lingering through your host administrator for persistence past
logout. Then follow the [cold-host walkthrough](../getting-started.md) to prepare the managed installation and first fleet, passing `--install-directory "$HOME/.config/systemd/user"` to `fleet setup`. A Pi already installed through the earlier sealed-release model is converted as [Converting an existing sealed host](../fleet-update-lifecycle.md#converting-an-existing-sealed-host) describes; do not run the walkthrough over its data root.

Each bot becomes a `systemd --user` unit with `Restart=on-failure`. View with `systemctl --user list-timers` and `journalctl --user -u <name> -f`.

### Selected operations

- `"$CLI" --root "$DATA" --fleet FLEET bot restart BOT` — supervised bot restart
- `"$CLI" --root "$DATA" --fleet FLEET fleet logs` — bounded bot log tails
- `"$CLI" --root "$DATA" host job run disk-monitor` — request the selected, enabled disk check
- Declare periodic bot prompts in fleet configuration and apply the reviewed change through `host update apply`; the private scheduled dispatcher is not a public command.
