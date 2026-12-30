# Rootless Podman and systemd Quadlet Deployment

This guide covers deploying Penguin Overlord with rootless Podman and systemd
Quadlet, and migrating an existing host from rootful Docker +
`penguin-overlord.service` to rootless Podman.

Quadlet compiles declarative `.container` files directly into systemd units at
`daemon-reload` time, replacing shell wrappers around `docker run -d` and
removing the root-privileged Docker daemon from the runtime path.

## 1. Prerequisites

- **Podman 5.0 or newer** with the Quadlet systemd generator
  (`/usr/libexec/podman/quadlet` or
  `/usr/lib/systemd/system-generators/podman-system-generator`). Template
  `.container` units (`penguin-news@.container`) and `Type=oneshot` container
  units require Podman 5.0+; hosts on Podman 4.7 to 4.9 (such as stock Ubuntu
  24.04 with Podman 4.9.3) can only use non-templated main-bot units.
- **Rootless networking backend**: `pasta` (default in Podman 5+) or
  `slirp4netns`.
- **Subordinate UID/GID ranges** configured in `/etc/subuid` and `/etc/subgid`
  for the service account.
- **Systemd user lingering** enabled so user services start on boot and keep
  running after you log out:

```bash
# Verify Podman and subordinate IDs
podman --version
grep "^${USER}:" /etc/subuid /etc/subgid

# Enable lingering for your unprivileged user
loginctl enable-linger "$USER"
loginctl show-user "$USER" -p Linger
```

Expected output includes `Linger=yes`.

## 2. CIA Pre-Flight Check

Before cutting a live host over from Docker to Podman, verify Confidentiality,
Integrity, and Availability:

| Pillar | What could break | Pre-flight safeguard |
|--------|------------------|----------------------|
| **Confidentiality** | `.env` file world-readable or copied into a shared directory | Confirm `chmod 600 ~/penguin-overlord/.env` and prefer Doppler (`DOPPLER_TOKEN`) over static keys |
| **Integrity** | Duplicate Discord posts if Docker and Podman run simultaneously, or state file corruption from mismatched UIDs | Stop and disable the old Docker units before starting Quadlet; back up `./data` first; verify `UserNS=keep-id:uid=999,gid=999` on every unit |
| **Availability** | Bot stops on SSH logout, or SELinux denies `/app/data` writes across bot and timers | Verify `loginctl enable-linger "$USER"`, validate Quadlet syntax with `-dryrun`, use `:z` (shared) on `/app/data`, and keep the Docker service file intact until Podman is verified live |

Back up your existing state before making changes (choose the command matching
your current Docker storage):

```bash
chmod 600 ~/penguin-overlord/.env

# Option A: if your Docker setup uses a host bind mount (~/penguin-overlord/data):
cp -a ~/penguin-overlord/data ~/penguin-overlord/data.pre-podman.bak

# Option B: if your Docker setup uses a named volume (verify exact name first;
# stream tar into a new 0600 temp file and atomically replace on success so an
# existing backup is never truncated on error or left with permissive mode):
docker volume ls --filter name=penguin
VOLUME_NAME=penguin-overlord_penguin-data
(
  umask 077 &&
    docker volume inspect "$VOLUME_NAME" >/dev/null &&
    TMP_ARCHIVE=$(mktemp ~/penguin-overlord/data.pre-podman.tar.gz.XXXXXX) &&
    if docker run --rm \
      --mount "type=volume,source=${VOLUME_NAME},target=/src,readonly" \
      docker.io/library/alpine:latest \
      tar -czf - -C /src . > "$TMP_ARCHIVE"; then
      mv -f "$TMP_ARCHIVE" ~/penguin-overlord/data.pre-podman.tar.gz
    else
      rm -f "$TMP_ARCHIVE"
      false
    fi
)
```

## 3. UID/GID 999:999 Ownership and SELinux `:z`

The `Dockerfile` pins the non-root container user `penguin` to `UID 999` and
`GID 999`. Every Quadlet unit in `deploy/podman/` sets:

```ini
UserNS=keep-id:uid=999,gid=999
Volume=%h/penguin-overlord/data:/app/data:z
```

What this does:

- **Host-to-container UID mapping**: `UserNS=keep-id:uid=999,gid=999` maps your
  unprivileged host user directly to UID `999` / GID `999` inside the container.
  Files written to `/app/data` by the bot or any timer container appear on the
  host as owned by `$USER:$USER`, so the main bot and all oneshot timers never
  fight over file ownership.
- **Migrating existing `./data` ownership from Docker**: Older Docker
  deployments often leave `./data` owned by `root:root` or numeric `999:999`.
  Reclaim ownership to your host user before starting Podman:

```bash
# If migrating a host bind mount from Docker (owned by root or UID 999):
sudo chown -R "${USER}:${USER}" ~/penguin-overlord/data

# If migrating from a Docker named volume (penguin-overlord_penguin-data),
# run the final cold export AFTER stopping the Docker bot and timers in
# Section 8 Step C so SQLite WAL/SHM and JSON state files are consistent and
# no writes occur after the copy:
mkdir -p ~/penguin-overlord/data
docker run --rm \
  -v penguin-overlord_penguin-data:/src:ro \
  -v "${HOME}/penguin-overlord/data:/dst" \
  docker.io/library/alpine:latest \
  sh -c 'cp -a /src/. /dst/'
sudo chown -R "${USER}:${USER}" ~/penguin-overlord/data

# If a prior rootless Podman run without keep-id left subordinate-UID files:
podman unshare chown -R 0:0 ~/penguin-overlord/data
```

- **Shared SELinux labeling (`:z`)**: Always use lowercase `:z` (shared across
  containers), not uppercase `:Z` (private to one container). If you use `:Z`
  when news or background timers share `~/penguin-overlord/data`, each timer
  relabels the directory exclusively for itself and breaks writes for the main
  bot.

## 4. Installing the Quadlet Units

### Main Bot

```bash
mkdir -p ~/.config/containers/systemd
cp deploy/podman/penguin-overlord.container ~/.config/containers/systemd/
```

If your checkout is not at `~/penguin-overlord`, edit the `EnvironmentFile=`
and `Volume=` paths in
`~/.config/containers/systemd/penguin-overlord.container`.

### Optional: News Fetcher Timers

If you run news fetching via systemd timers instead of in-bot loops, set
`NEWS_AUTO_POST=false` in `.env` so the bot does not post duplicates, then
install the template container and timer:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/podman/penguin-news@.container ~/.config/containers/systemd/
cp deploy/podman/penguin-news@.timer ~/.config/systemd/user/
```

Enable the categories you want and apply staggered schedules with drop-ins
(matching the schedules in [SYSTEMD.md](SYSTEMD.md)):

```bash
systemctl --user daemon-reload

# Example: enable cybersecurity and tech news timers
systemctl --user enable --now penguin-news@cybersecurity.timer
systemctl --user enable --now penguin-news@tech.timer

# Override schedule for a specific category
systemctl --user edit penguin-news@cybersecurity.timer
# Add:
# [Timer]
# OnCalendar=
# OnCalendar=*-*-* 00,03,06,09,12,15,18,21:01:00
```

### Optional: Background Runner Units (KEV, Solar, XKCD, Comics)

To run standalone background posters (`kev_runner.py`, `solar_runner.py`,
`xkcd_runner.py`, `comics_runner.py`) as Quadlet oneshot services, copy the
exact same `UserNS=keep-id:uid=999,gid=999`, `:z` volume mount,
`LogDriver=journald`, `HealthCmd=none`, and `Type=oneshot` (without
`RemainAfterExit=yes`) from `deploy/podman/penguin-news@.container`, changing
only `ContainerName=` and `Exec=`:

```ini
[Unit]
Description=Penguin Overlord KEV Poster (Podman Quadlet)
# Quadlet automatically injects podman-user-wait-network-online.service in user mode.

[Container]
ContainerName=penguin-kev
Image=ghcr.io/chiefgyk3d/penguin-overlord:latest
EnvironmentFile=%h/penguin-overlord/.env
Volume=%h/penguin-overlord/data:/app/data:z
UserNS=keep-id:uid=999,gid=999
LogDriver=journald
HealthCmd=none
Exec=python3 /app/penguin-overlord/kev_runner.py

[Service]
Type=oneshot
MemoryMax=300M
CPUQuota=50%
TasksMax=50
TimeoutStartSec=90
```

Pair it with a `~/.config/systemd/user/penguin-kev.timer` using the `OnCalendar`
schedule from [SYSTEMD.md](SYSTEMD.md) (`*-*-* 00,04,08,12,16,20:00:00`).

## 5. Logging (`journald`)

Podman does not use Docker's `json-file` driver. All Quadlet templates set
`LogDriver=journald`, and `LOG_FILE` should remain unset in `.env` so
`systemd-journald` handles rotation centrally.

```bash
# Follow main bot logs
journalctl --user -u penguin-overlord.service -f

# Inspect a news timer run
journalctl --user -u penguin-news@cybersecurity.service -n 50 --no-pager

# Follow all penguin user units together
journalctl --user -f -u 'penguin-*'
```

## 6. Healthchecks and Auto-Updates

`deploy/podman/penguin-overlord.container` declares native Quadlet healthcheck
directives:

```ini
HealthCmd=python scripts/healthcheck.py
HealthInterval=30s
HealthTimeout=10s
HealthStartPeriod=30s
HealthRetries=3
HealthOnFailure=none
```

- When `METRICS_ENABLED=true`, `scripts/healthcheck.py` queries
  `http://127.0.0.1:${METRICS_PORT:-9200}/metrics` and requires
  `penguin_bot_connected 1`. When metrics are off, it exits `0`.
- `HealthOnFailure=none` is the safe default while migrating. Once
  `METRICS_ENABLED=true` is confirmed healthy in production, you can change it
  to `HealthOnFailure=kill` so systemd restarts the container automatically if
  the Discord gateway wedges.
- To enable automatic image updates from GHCR, uncomment `AutoUpdate=registry`
  in `penguin-overlord.container`, run `systemctl --user daemon-reload`, and
  enable the user auto-update timer:

```bash
systemctl --user enable --now podman-auto-update.timer
```

## 7. Networking: Rootless `pasta` vs Rootful Macvlan / Static IP

| Mode | Unit directory | Outbound Discord/RSS | Dedicated VLAN / Static IP | Security posture |
|------|----------------|----------------------|----------------------------|------------------|
| **Rootless (`pasta` / `slirp4netns`, default)** | `~/.config/containers/systemd/` | Full outbound egress; no host port binding needed | Not supported for L2 macvlan (unprivileged users cannot bind raw host VLAN NICs) | Best: zero root daemon, unprivileged user namespace |
| **Rootful macvlan** | `/etc/containers/systemd/` | Full outbound egress via VLAN gateway | Supported via `.network` Quadlet (`Driver=macvlan`) + `IP=` / `DNS=` | Requires rootful Podman; keep `User=penguin` (`999:999`) inside the container |

Most deployments only need outbound HTTPS and WebSocket egress to Discord and
RSS feeds, so **rootless mode is the recommended default**.

If your network policy requires placing the bot on a dedicated VLAN with a
static IP (the Podman equivalent of `docker-compose.macvlan.example.yml`),
deploy rootful Quadlet units under `/etc/containers/systemd/` (RFC 5737
documentation IPs shown; substitute your own subnet and parent interface):

```ini
# /etc/containers/systemd/penguin-vlan.network
[Network]
Driver=macvlan
Subnet=192.0.2.0/24
Gateway=192.0.2.1
Options=parent=eth0
```

Then in `/etc/containers/systemd/penguin-overlord.container` (note that rootful
units use absolute paths instead of `%h`, omit `UserNS=keep-id:...`, keep
`chown -R 999:999` on the host data directory, and set `DNS=` on `[Container]`
because Netavark disables network-level DNS for `macvlan` networks):

```ini
Network=penguin-vlan.network
IP=192.0.2.54
DNS=192.0.2.1
```

## 8. Cutover and Live Verification

### Step A: Dry-run the Quadlet Generator

Validate unit syntax before touching the running Docker service:

```bash
/usr/libexec/podman/quadlet -dryrun -user
```

Verify the generated `penguin-overlord.service` output shows no parse errors
and includes `--userns=keep-id:uid=999,gid=999`, `--log-driver=journald`, and
`:z` on `/app/data`.

### Step B: Pull the Image

```bash
podman pull ghcr.io/chiefgyk3d/penguin-overlord:latest
```

### Step C: Stop Rootful Docker Units and Start Quadlet

```bash
# Stop and disable the legacy rootful Docker service and all penguin timers
# (checks both loaded units and enabled unit files, skipping bare templates).
sudo systemctl disable --now penguin-overlord.service
{
  systemctl list-units --type=timer --all 'penguin-*.timer' --no-legend --plain | awk '{print $1}'
  systemctl list-unit-files 'penguin-*.timer' --state=enabled --no-legend | awk '$1 !~ /@\.timer$/ {print $1}'
} | sort -u | while read -r unit; do
  [ -n "$unit" ] && sudo systemctl disable --now "$unit"
done

# If migrating from a Docker named volume, run the cold volume export from
# Section 3 now (while Docker is stopped) before fixing ownership below.

# Fix data ownership for your unprivileged user
sudo chown -R "${USER}:${USER}" ~/penguin-overlord/data

# Reload user systemd (runs Quadlet generator) and start the bot
systemctl --user daemon-reload
systemctl --user start penguin-overlord.service
```

Note: Quadlet-generated services are transient units enabled via their
`[Install]` section during `daemon-reload`, so you do not run
`systemctl --user enable penguin-overlord.service`.

### Step D: Live Verification

Run every check below and confirm the expected output:

```bash
# 1. Service active
systemctl --user status penguin-overlord.service --no-pager

# 2. Container running and healthy
podman ps --filter name=penguin-overlord
podman healthcheck run penguin-overlord

# 3. Verify UID/GID 999:999 and writable /app/data in logs
journalctl --user -u penguin-overlord.service -n 40 --no-pager | grep -E "is writable|Logged in|PERMISSION ERROR"

# 4. Verify host files in ./data stay owned by your host user
ls -la ~/penguin-overlord/data | head -n 10

# 5. If news timers are enabled, run one manually and check exit status + ownership
systemctl --user start penguin-news@tech.service
journalctl --user -u penguin-news@tech.service -n 20 --no-pager
```

Confirm in Discord that the bot responds to `/help` (or `!help`) and no
`PERMISSION ERROR` lines appear in `journalctl`.

## 9. Rollback to Docker

If anything fails during cutover, revert cleanly to the previous Docker unit:

```bash
# 1. Stop Quadlet user service and disable all loaded or enabled user timers
# (including instantiated template symlinks under timers.target.wants/).
systemctl --user stop penguin-overlord.service
{
  systemctl --user list-units --type=timer --all 'penguin-*.timer' --no-legend --plain | awk '{print $1}'
  systemctl --user list-unit-files 'penguin-*.timer' --state=enabled --no-legend | awk '$1 !~ /@\.timer$/ {print $1}'
  for link in ~/.config/systemd/user/timers.target.wants/penguin-*.timer; do
    [ -e "$link" ] || [ -L "$link" ] && basename "$link"
  done
} | sort -u | while read -r unit; do
  [ -n "$unit" ] && systemctl --user disable --now "$unit"
done

# 2. Move Quadlet files out of the active directory and reload
mkdir -p ~/.config/containers/systemd.disabled
mv ~/.config/containers/systemd/penguin-*.container ~/.config/containers/systemd.disabled/
systemctl --user daemon-reload

# 3. Restore data ownership for the Docker container user (999:999) if needed
sudo chown -R 999:999 ~/penguin-overlord/data
# Or restore from the pre-migration backup:
# rm -rf ~/penguin-overlord/data && cp -a ~/penguin-overlord/data.pre-podman.bak ~/penguin-overlord/data

# 4. Re-enable and start the previous Docker service
sudo systemctl enable --now penguin-overlord.service
sudo systemctl status penguin-overlord.service --no-pager
```
