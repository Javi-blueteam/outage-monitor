# Changelog

## 1.2.2 (2026-12-29)

- Changed: `AUTO_REBOOT_AFTER` can now be as low as 2 minutes (was 5).
- Fixed: an outage ended by a quick manual restart (for example a power cut less than a minute in) was reported as "Router or home network not responding". It's now reported as "fixed by router restart" when the router was still answering at the start of the outage.
- The installer also links the command into `/usr/bin`, so it works in shells without `/usr/local/bin` in their path, such as the Proxmox console.

## 1.2.1 (2026-12-23)

- Fixed: cable counter logging switched itself off for good when it read the channel table while the cable was still synchronizing after a restart. An empty table now counts as a temporary failure.
- Fixed: a cable reading from hours before an outage was shown as "the last reading before the outage". Only readings from up to 10 minutes before (or two intervals) are shown now.
- Fixed: support data was saved after the router had restarted during the outage, so it showed the fresh state instead of the fault. It's skipped then, and the report says why.
- The monitor's own web and app logins are left out of the emailed report. DOCSIS 3.1 error counters the router doesn't report are no longer shown as "?".

## 1.2.0 (2026-12-22)

- Added: saves the FRITZ!Box support data during an outage (`SUPPORT_DATA_AFTER`, off by default). An automatic restart waits for it, for 5 minutes at most.
- Added: logs the cable counters of FRITZ!Box Cable models (`DOCSIS_INTERVAL`, off by default): every few minutes, when an outage is detected, before an automatic restart and afterwards. Reports get a "Cable signal" section.
- Added: `outage-monitor docsis` and `outage-monitor supportdata` commands; `check` tests the web login and the cable counters.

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
