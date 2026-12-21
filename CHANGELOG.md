# Changelog

## 1.1.0 (2026-12-21)

- Added: optional automatic FRITZ!Box restart when the router reports it's online but nothing gets through (`AUTO_REBOOT_AFTER`, off by default), with a limit per outage and per day, and a minimum router uptime.
- Fixed: an outage that a router restart ended was reported as "FRITZ!Box restarted". It's now judged by what failed before the restart and marked "fixed by router restart".
- Fixed: reports take the router's events from the local archive, so events from before a restart are included.
- `check` shows the restart setting; `summary` counts automatic restarts.

## 1.0.0 (2026-12-17)

First public release.

- Checks the router, IPv4, IPv6 and DNS every 10 seconds and records outages longer than 30 seconds.
- Reads the FRITZ!Box's own view over TR-064 (connection status, uptime, event log) and archives its event log, so router restarts can't erase it.
- Works out the likely cause: router restart, home network, line drop, provider's DS-Lite gateway, provider network, IPv6 only or DNS only.
- Sends a heartbeat to healthchecks.io over IPv4; the "back up" ping carries the cause report, so the recovery email contains it.
- `check` and `summary` commands, installer for Debian and Ubuntu, systemd service.
