# outage-monitor

[![tests](https://github.com/<your-username>/outage-monitor/actions/workflows/tests.yml/badge.svg)](https://github.com/<your-username>/outage-monitor/actions/workflows/tests.yml)

When your home internet drops, outage-monitor tells you, records it, and works out where it broke: your router, your home network, or your provider. When the connection is back, it emails you a report with the evidence. You can attach that report to a fault report.

It was built for a FRITZ!Box on a DS-Lite cable connection, where the router's event log is erased by every restart and "the internet is down" is hard to pin down. Without a FRITZ!Box it works with any router, with less detailed verdicts.

## Features

- **Checks every step of the path every 10 seconds:** the router, IPv4 internet, IPv6 internet and DNS through the router.
- **Alerts you while the outage is happening** through [healthchecks.io](https://healthchecks.io): your home sends a heartbeat every minute, and when it goes silent, healthchecks emails you.
- **Emails you a cause report** when the connection is back, inside the "back up" email.
- **Asks the FRITZ!Box what it saw** (connection status, uptime, event log) over TR-064, and archives the router's event log so a restart can't erase it.
- **Keeps a history:** `outage-monitor summary` lists every outage with its duration, cause and your overall availability.
- **Can restart the FRITZ!Box for you (optional):** when the router says it's online but nothing gets through for a set time, the monitor restarts it, with limits so it can't restart in a loop.
- **Collects evidence for FRITZ! support (optional):** saves the router's support data during an outage, before any restart, and logs the cable counters on FRITZ!Box Cable models.
- **Small:** one Python file and about 40 MB of RAM. No open ports or port forwarding, so it works on DS-Lite and other setups without a public IPv4 address.

## How it works

```
                     every 10 s
  outage-monitor ───► router ───► IPv4 (1.1.1.1, 9.9.9.9)
  (container, VM,             ├──► IPv6 (Cloudflare, Quad9)
   Raspberry Pi)              └──► DNS through the router
        │
        │ every 60 s, IPv4 only
        ├────────────────────► healthchecks.io ───► email: "down" / "back up" + report
        │
        │ TR-064 (optional)
        └────────────────────► FRITZ!Box: connection status, uptime, event log
```

1. An outage starts after 3 failed rounds (about 30 seconds) and ends after 3 good rounds.
2. During the outage the monitor stops the heartbeat. It records a traceroute and asks the FRITZ!Box whether it thinks it's online.
3. When the connection is back, it reads the router's event log for that period, works out the verdict, and writes a report.
4. It sends the report as the first heartbeat after the outage, so healthchecks puts it in the "back up" email.

| Outage length | What you get |
|---|---|
| Over ~3 min | A "down" email during the outage, then a "back up" email with the report |
| 30 s to ~3 min | No email. The report is saved locally and shown in the healthchecks event log |
| Under 30 s | Only a line in the service log |

The heartbeat goes over IPv4 on purpose. On DS-Lite, IPv4 runs through the provider's tunnel, which can fail while IPv6 keeps working.

## Example report

```
Outage:   03.11.2026 14:34:15 - 15:06:16 (32 min 01 s)
Verdict:  Provider network beyond your router
          The FRITZ!Box reported its internet connection as up the whole time,
          but both IPv4 and IPv6 traffic was lost after it. That points at the
          provider's network or the cable segment, not your equipment.

What the monitor saw (from inside your home network)
  Router 192.168.178.1    ok the whole time
  IPv4 internet           down 14:34:15-15:06:16
  IPv6 internet           down 14:34:15-15:06:16
  DNS via router          down 14:34:15-15:06:16
```

The full report also has traceroutes and the router's events: see [docs/example-report.txt](docs/example-report.txt).

## Verdicts

| Verdict | What happened |
|---|---|
| FRITZ!Box restarted | The router was unreachable, and its uptime afterwards is shorter than the outage |
| Router or home network not responding | The router was unreachable but didn't restart: it hung, or the cable or switch to the monitor failed |
| Internet connection dropped (line or provider) | The router itself lost its internet connection and reconnected |
| Provider's DS-Lite gateway (IPv4 only) | The router stayed connected and IPv6 worked; only IPv4 failed |
| Provider network beyond your router | The router stayed connected, but IPv4 and IPv6 both failed after it |
| Provider side: IPv4 lost beyond your router | As above, but IPv6 wasn't available to test |
| IPv6 only / DNS only | Only that part failed |
| ..., fixed by router restart | What had failed before a restart (manual or automatic) ended the outage. The router reported its connection as up, so the connection was stuck rather than cut: the cause is on the provider's side or in the router's software |

The verdict is a best guess from what's visible inside your home. Your provider can confirm it from their side, and the report gives them exact times to check.

## Requirements

- A Debian 12/13 or Ubuntu 22.04+ machine that runs around the clock on your home network: an LXC container, a VM or a Raspberry Pi. A container with 256 MB RAM and a 2 GB disk is plenty.
- **IPv6 on that machine** (recommended). Without it, the monitor can't tell a DS-Lite gateway failure from a full outage.
- A free [healthchecks.io](https://healthchecks.io) account for the email alerts (optional).
- A FRITZ!Box for the router details (optional).

## Installation (about 30 minutes)

### 1. healthchecks.io

1. Sign up with the email address that should receive the alerts.
2. **Add Check**, set **Period 1 minute** and **Grace 2 minutes**, and save.
3. Under **Integrations**, make sure email notifies you when a check goes down and when it comes back up.
4. Copy the check's **Ping URL**.

### 2. FRITZ!Box (optional)

1. **Home Network > Network > Network Settings**: tick **Allow access for applications**.
2. **System > FRITZ!Box Users > Add User**:
   - A dedicated user (for example `outagemon`) with a long random password.
   - No access from the internet.
   - Only the **FRITZ!Box Settings** permission, which reading the event log needs.

### 3. The machine

On Proxmox, create a Debian container with these settings:
- Unprivileged, 1 core, 256 MB RAM, 2 GB disk
- Network: IPv4 **DHCP**, IPv6 **SLAAC**
- Start at boot

On other systems, any always-on Debian or Ubuntu machine with IPv6 works.

### 4. Install

As root on that machine:

```bash
apt update && apt install -y git
git clone https://github.com/<your-username>/outage-monitor.git
cd outage-monitor
bash install.sh
nano /etc/outage-monitor.env          # Ping URL, router login, time zone
outage-monitor check                  # every line should say OK
systemctl enable --now outage-monitor
journalctl -u outage-monitor -f       # watch it run, Ctrl+C to leave
```

### 5. Test it end to end (optional, about 6 minutes)

This blocks IPv4 to the internet **on the monitor's machine only**, so nothing else on your network is affected:

```bash
apt install -y nftables
nft add table ip outagetest
nft add chain ip outagetest out '{ type filter hook output priority 0; }'
nft add rule ip outagetest out ip daddr != 192.168.178.0/24 drop
```

Replace `192.168.178.0/24` with your home network's range if it's different. After about 4 minutes you get the "down" email. Then lift the block (within your `AUTO_REBOOT_AFTER` time if you turned on the automatic restart, or the router will really restart):

```bash
nft delete table ip outagetest
```

About 30 seconds later the "back up" email arrives with a report, usually "Provider's DS-Lite gateway (IPv4 only)" or "Provider side", since only IPv4 was cut. To remove the test from your history, run `sed -i '$ d' /var/lib/outage-monitor/incidents.jsonl`.

## Automatic router restart (optional)

Some outages look like this: the FRITZ!Box says it's connected and the line is up, but nothing gets through, and only a restart brings the internet back. A restart rebuilds the router's whole connection to the provider at once, which clears a stuck connection on either side.

Set `AUTO_REBOOT_AFTER=15` and the monitor restarts the FRITZ!Box over TR-064 when **all** of these are true:

- The outage has lasted 15 minutes.
- The router is reachable and reports its line as up and its internet connection as connected, but IPv4 traffic doesn't get through.
- It hasn't restarted the router during this outage yet. That's one restart per outage at most.
- The router has been running for at least `AUTO_REBOOT_MIN_UPTIME` minutes (30).
- There were fewer than `AUTO_REBOOT_MAX_PER_DAY` automatic restarts (3) in the last 24 hours.

If the router itself reports its line or connection as down, the monitor doesn't restart it, because a restart rarely helps then. Before restarting, it saves the router's event log, which a restart erases. The report says when the restart happened and how long the internet took to come back. `outage-monitor summary` counts the restarts, so after a few weeks you can see whether they actually help.

Things to know before turning it on:
- Your whole home network (Wi-Fi, LAN, phones) is down for about 3 minutes while the router restarts.
- A restart also erases the router's internal diagnostics. Turn on `SUPPORT_DATA_AFTER` (next section) and the monitor saves them first.
- The monitor's FRITZ!Box user needs the "FRITZ!Box Settings" permission, which it already needs for the event log.

## Support data and cable counters (optional)

Two extras through the FRITZ!Box web interface, with the same login. Both are off by default.

**Support data during an outage.** FRITZ! support asks for the router's support data, taken during or right after the fault and before any restart. Set `SUPPORT_DATA_AFTER=5` and the monitor saves it 5 minutes into every outage, gzipped, to `/var/lib/outage-monitor/supportdata/` (about 1 MB each, the last `SUPPORT_DATA_KEEP` files are kept). If the automatic restart is on, it waits until the support data is saved, but never more than 5 minutes. Pick a value a few minutes below `AUTO_REBOOT_AFTER`, for example 5 with a restart after 8. Test it once with `outage-monitor supportdata`; the router needs a minute or two to put it together.

The support data holds private details about your network and devices. The files are readable by root only. Send them to FRITZ! support only, and don't post them publicly.

**Cable counters (FRITZ!Box Cable models).** Set `DOCSIS_INTERVAL=300` and the monitor reads the cable channel table (Internet > Cable Information > Channels) every 5 minutes, when an outage is detected, just before an automatic restart and after the outage. Each reading goes to `docsis.jsonl`, and the report gets a "Cable signal" section: channel count, power levels, signal quality and how the corrected and uncorrectable error counters changed during the outage. Uncorrectable errors rising or channels disappearing point to the cable signal; clean counters while nothing gets through point past the cable modem. The router resets the counters when it restarts.

`outage-monitor check` tests the web login and reads the cable counters once. `outage-monitor docsis` shows the channel table now and the last 12 logged readings.

The monitor keeps one web session and reuses it, so the router's event log shows a login only now and then. Those login events are left out of the emailed report.

## Configuration

All settings are in `/etc/outage-monitor.env`.

| Setting | Default | Meaning |
|---|---|---|
| `HC_PING_URL` | empty | healthchecks.io Ping URL. Empty means no alerts, but outages are still recorded |
| `ROUTER_IP` | `192.168.178.1` | Your router (the FRITZ!Box default) |
| `FRITZ_USER`, `FRITZ_PASSWORD` | empty | FRITZ!Box login. Empty means basic mode without router details |
| `FRITZ_USE_TLS` | `true` | TLS to the FRITZ!Box (port 49443) |
| `TIMEZONE` | system time zone | Your router's time zone, e.g. `Europe/Berlin` |
| `IPV4_TARGETS` | `1.1.1.1,9.9.9.9` | IPv4 addresses to ping (any one answering counts) |
| `IPV6_TARGETS` | Cloudflare, Quad9 | IPv6 addresses to ping |
| `DNS_TEST_DOMAIN` | `example.com` | Domain for the DNS test, which asks for random names under it so the router can't answer from its cache |
| `CHECK_INTERVAL` | `10` | Seconds between checks |
| `FAIL_ROUNDS` / `RECOVER_ROUNDS` | `3` / `3` | Failed or good rounds in a row that start or end an outage |
| `HEARTBEAT_INTERVAL` | `60` | Seconds between heartbeats |
| `EVENT_ARCHIVE_INTERVAL` | `600` | Seconds between saves of the router's event log |
| `DATA_DIR` | `/var/lib/outage-monitor` | Where history and reports are stored |
| `REPORT_HIDE_EVENTS` | device and login events | Regular expression for router events left out of the email |
| `AUTO_REBOOT_AFTER` | `0` (off) | Minutes an outage must last before the FRITZ!Box is restarted (at least 5) |
| `AUTO_REBOOT_MAX_PER_DAY` | `3` | Most automatic restarts in 24 hours |
| `AUTO_REBOOT_MIN_UPTIME` | `30` | Minutes the router must have been running before it's restarted again |
| `SUPPORT_DATA_AFTER` | `0` (off) | Minutes into an outage to save the FRITZ!Box support data |
| `SUPPORT_DATA_KEEP` | `20` | How many support data files to keep |
| `DOCSIS_INTERVAL` | `0` (off) | Seconds between cable counter readings (at least 60). Cable models only |

## Usage

```bash
outage-monitor summary        # outages in the last 30 days, total downtime, causes
outage-monitor summary 7      # last 7 days
outage-monitor check          # test everything once
outage-monitor docsis         # cable channel table now, plus the last 12 logged readings
outage-monitor supportdata    # save the FRITZ!Box support data now
outage-monitor version
```

Files in `/var/lib/outage-monitor/`:
- `incidents.log`: every report in full
- `incidents.jsonl`: the same data, machine-readable
- `fritzbox-events.log`: every FRITZ!Box event seen
- `auto-restarts.log`: times of automatic restarts
- `docsis.jsonl`: cable counter readings (if turned on)
- `supportdata/`: support data saved during outages (if turned on)

## Privacy and security

- **What leaves your network:** only the heartbeats and the reports, which go to healthchecks.io and from there to your email.
- **What stays local:** router events about your devices and logins (names, MAC and IP addresses) are left out of the emailed report and kept only on the monitor's machine.
- **Passwords:** the router password is in `/etc/outage-monitor.env`, readable by root only. Use a dedicated FRITZ!Box user so you can revoke it any time.
- **Root:** the service runs as root. Run it in a container or machine that does nothing else.
- **Your router:** the monitor never changes anything on it. It reads status, the event log and (if turned on) the cable counters and support data, and restarts the router only if you turn on the automatic restart.
- **Support data** contains private details about your network. It stays in `supportdata/`, readable by root only.

## Limitations

- The automatic restart has been tested with simulated outages. Watch `journalctl -u outage-monitor` the first few times it triggers.
- The monitor sees your connection from one machine. If that machine's cable or switch fails, it reports "Router or home network not responding".
- A "down" email followed by a "back up" email **without** a report means the monitor itself was offline (container, host or power), not necessarily your internet.
- Router details need a FRITZ!Box. Other routers get basic mode.
- The cable counters and support data use the FRITZ!Box web interface, which FRITZ! doesn't document and may change with an update. `outage-monitor check` shows whether they work on your box.
- It was developed with a FRITZ!Box 6690 Cable on a DS-Lite connection. Other FRITZ!Box models use the same TR-064 interface but haven't been tested.

## Troubleshooting

| `outage-monitor check` shows | Fix |
|---|---|
| `Event log: FAILED` | Give the FRITZ!Box user the "FRITZ!Box Settings" permission |
| TLS or SSL errors for the FRITZ!Box | Set `FRITZ_USE_TLS=false` |
| `IPv6 internet FAILED` with "no global IPv6 address" | Turn on IPv6 for the machine (SLAAC on Proxmox) |
| `healthchecks.io ping: FAILED` | Check the Ping URL, and that the machine can reach the internet over IPv4 |
| `Web login: FAILED` | Same login as TR-064. With TLS errors, set `FRITZ_USE_TLS=false` |
| `Cable counters: not available` | Not a cable model, or a FRITZ!OS version that shows the channel table differently |

## Updating

```bash
cd outage-monitor && git pull && bash install.sh
```

The installer keeps your settings and restarts the service.

## Uninstalling

```bash
systemctl disable --now outage-monitor
rm -rf /opt/outage-monitor /usr/local/bin/outage-monitor /etc/systemd/system/outage-monitor.service /etc/outage-monitor.env
systemctl daemon-reload
rm -rf /var/lib/outage-monitor        # only if you don't need the history any more
```

## Development

The tests simulate outages with all network access mocked, so they run anywhere:

```bash
python3 tests/test_monitor.py
pip install fritzconnection && python3 tests/test_fritz.py
```

GitHub Actions runs them on every push.

## License

[MIT](LICENSE). FRITZ!Box is a trademark of FRITZ! GmbH. This project isn't affiliated with FRITZ!, healthchecks.io or any internet provider.
