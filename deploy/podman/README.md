# Podman Quadlet Deployment Templates

This directory contains rootless Podman + systemd Quadlet unit templates for
running Penguin Overlord without a root container daemon.

## Files

| File | Install destination (rootless user) | Purpose |
|------|-------------------------------------|---------|
| `penguin-overlord.container` | `~/.config/containers/systemd/penguin-overlord.container` | Main Discord bot service (`penguin-overlord.service`) |
| `penguin-news@.container` | `~/.config/containers/systemd/penguin-news@.container` | Oneshot news fetcher template (`penguin-news@<category>.service`) |
| `penguin-news@.timer` | `~/.config/systemd/user/penguin-news@.timer` | Systemd timer template triggering `penguin-news@<category>.service` |

## Key Design Points

- **Deterministic UID/GID mapping**: The image pins `penguin` to `999:999`, and
  every Quadlet unit sets `UserNS=keep-id:uid=999,gid=999` so host files in
  `./data` stay owned by your unprivileged host user and timer containers never
  fight the main bot over `/app/data` permissions.
- **Shared SELinux labeling**: Volumes use `:z` (lowercase, shared) so the bot
  and timer containers can access the same `/app/data` directory concurrently on
  SELinux-enforcing systems.
- **Native journald logging**: All units set `LogDriver=journald` and drop
  Docker's `json-file` driver.
- **Quadlet healthchecks**: `penguin-overlord.container` runs
  `python scripts/healthcheck.py` via native Quadlet `Health*` directives.

## Full Guide

See [docs/deployment/PODMAN.md](../../docs/deployment/PODMAN.md) for the
complete installation, Docker-to-Podman migration, CIA pre-flight checklist,
networking tradeoff guide, verification commands, and rollback steps.
