#!/usr/bin/env python3
"""
outage-monitor - watches the home internet connection from inside the LAN.

Every few seconds it checks each step of the path: the router, IPv4 internet,
IPv6 internet and DNS through the router. When something fails for longer
than a few rounds it records an outage and asks the FRITZ!Box what it saw.
When the connection is back it writes a cause report and sends it to
healthchecks.io as the "back up" ping, so the recovery email contains it.

Usage:
  outage-monitor run              run the monitor (used by the systemd service)
  outage-monitor check            test every probe once and print the results
  outage-monitor summary [DAYS]   list recorded outages (default: last 30 days)
  outage-monitor version          print the version
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import socket
import string
import subprocess
import sys
import textwrap
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

__version__ = "1.0.0"

CONFIG_PATH =Path(os.environ.get("OUTAGE_MONITOR_CONFIG", "/etc/outage-monitor.env"))

DEFAULTS = {
    "HC_PING_URL": "",
    "ROUTER_IP": "192.168.178.1",
    "FRITZ_USER": "",
    "FRITZ_PASSWORD": "",
    "FRITZ_USE_TLS": "true",
    "IPV4_TARGETS": "1.1.1.1,9.9.9.9",
    "IPV6_TARGETS": "2606:4700:4700::1111,2620:fe::fe",
    "DNS_TEST_DOMAIN": "example.com",
    "CHECK_INTERVAL": "10",
    "FAIL_ROUNDS": "3",
    "RECOVER_ROUNDS": "3",
    "HEARTBEAT_INTERVAL": "60",
    "EVENT_ARCHIVE_INTERVAL": "600",
    "DATA_DIR": "/var/lib/outage-monitor",
    "TIMEZONE": "",  # empty: use the system's time zone
    # Router events that say nothing about the internet connection and would put your
    # device names, MAC and IP addresses into the email. They stay in the local files.
    "REPORT_HIDE_EVENTS": (
        r"network device|wi-?fi device|wlan device|login to the fritz!box|"
        r"netzwerkger|wlan-ger|anmeldung an der fritz"
    ),
}

COMPONENTS = ("router", "ipv4", "ipv6", "dns")
LABELS = {
    "router": "Router",
    "ipv4": "IPv4 internet",
    "ipv6": "IPv6 internet",
    "dns": "DNS via router",
}
REQUIRED_TOOLS = ("ping", "dig", "traceroute", "curl", "ip")
REPORT_LIMIT = 9000  # healthchecks keeps roughly the first 10 kB of a ping body
BASELINE_REFRESH = 6 * 3600  # seconds between "normal path" traceroutes

TZ = ZoneInfo("UTC")


def system_timezone() -> str:
    """Name of the system time zone, e.g. 'Europe/Berlin', or 'UTC' if unknown."""
    try:
        name = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if name:
            ZoneInfo(name)
            return name
    except Exception:
        pass
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            name = target.split("zoneinfo/", 1)[1]
            ZoneInfo(name)
            return name
    except Exception:
        pass
    return "UTC"


# --------------------------------------------------------------------------
# small helpers (now() and mono() are separate so tests can replace them)
# --------------------------------------------------------------------------

def now() -> datetime:
    return datetime.now(TZ)


def mono() -> float:
    return time.monotonic()


def log(message: str) -> None:
    print(message, flush=True)


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {secs:02d} s"
    return f"{secs} s"


def short_error(error: BaseException) -> str:
    text = f"{type(error).__name__}: {error}"
    return text if len(text) <= 160 else text[:157] + "..."


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

class Config:
    def __init__(self) -> None:
        values = dict(DEFAULTS)
        if CONFIG_PATH.exists():
            for raw in CONFIG_PATH.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[key.strip()] = value
        for key in DEFAULTS:
            if key in os.environ:
                values[key] = os.environ[key]

        def targets(key: str) -> list[str]:
            return [t.strip() for t in values[key].split(",") if t.strip()]

        hc_url = values["HC_PING_URL"].strip()
        self.hc_url = "" if "your-uuid" in hc_url else hc_url
        self.router = values["ROUTER_IP"].strip()
        self.fritz_user = values["FRITZ_USER"].strip()
        password = values["FRITZ_PASSWORD"]
        self.fritz_password = "" if password == "change-me" else password
        self.fritz_tls = values["FRITZ_USE_TLS"].strip().lower() in ("1", "true", "yes", "on")
        self.ipv4_targets = targets("IPV4_TARGETS")
        self.ipv6_targets = targets("IPV6_TARGETS")
        self.dns_domain = values["DNS_TEST_DOMAIN"].strip()
        self.interval = float(values["CHECK_INTERVAL"])
        self.fail_rounds = int(values["FAIL_ROUNDS"])
        self.recover_rounds = int(values["RECOVER_ROUNDS"])
        self.heartbeat_interval = float(values["HEARTBEAT_INTERVAL"])
        self.archive_interval = float(values["EVENT_ARCHIVE_INTERVAL"])
        self.data_dir = Path(values["DATA_DIR"])
        self.timezone = values["TIMEZONE"].strip() or system_timezone()
        hide = values["REPORT_HIDE_EVENTS"].strip()
        self.hide_events = re.compile(hide, re.IGNORECASE) if hide else None


# --------------------------------------------------------------------------
# probes
# --------------------------------------------------------------------------

def run_cmd(cmd: list[str], timeout: float, stdin: str | None = None):
    try:
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


def ping(host: str, family: str = "") -> bool:
    """True if at least one of two echo requests gets an answer."""
    cmd = ["ping"] + ([f"-{family}"] if family else [])
    cmd += ["-n", "-q", "-c", "2", "-i", "0.3", "-W", "1", host]
    result = run_cmd(cmd, timeout=6)
    return result is not None and result.returncode == 0


def any_reachable(targets: list[str], family: str) -> bool:
    return any(ping(target, family) for target in targets)


def dns_works(server: str, domain: str) -> bool:
    """Ask the router for a random name, so it can't answer from its cache.
    NXDOMAIN counts as working: it means the question reached a real DNS server."""
    label = "om-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    cmd = ["dig", f"@{server}", f"{label}.{domain}", "A", "+time=2", "+tries=1", "+noall", "+comments"]
    result = run_cmd(cmd, timeout=6)
    if result is None or result.returncode != 0:
        return False
    match = re.search(r"status: (\w+)", result.stdout)
    return bool(match) and match.group(1) in ("NOERROR", "NXDOMAIN")


def traceroute(target: str, family: str) -> str:
    cmd = ["traceroute", f"-{family}", "-n", "-q", "1", "-w", "1", "-m", "8", target]
    result = run_cmd(cmd, timeout=40)
    if result is None:
        return "traceroute timed out"
    text = ((result.stdout or "") + (result.stderr or "")).strip()
    return text or "no output"


def last_answering_hop(trace: str):
    last = None
    for line in trace.splitlines():
        match = re.match(r"\s*(\d+)\s+([0-9a-fA-F:.]+)\s", line + " ")
        if match:
            last = (int(match.group(1)), match.group(2))
    return last


def hc_ping(url: str, body: str | None = None) -> bool:
    """Ping healthchecks.io over IPv4 (the DS-Lite tunnel is what we watch)."""
    if not url:
        return False
    cmd = ["curl", "-4", "-fsS", "-o", "/dev/null", "-m", "10", "--retry", "2", "--retry-delay", "2"]
    if body is not None:
        cmd += ["--data-binary", "@-"]
    cmd.append(url)
    result = run_cmd(cmd, timeout=45, stdin=body)
    return result is not None and result.returncode == 0


# --------------------------------------------------------------------------
# FRITZ!Box (TR-064)
# --------------------------------------------------------------------------

def _is_network_error(error: BaseException) -> bool:
    try:
        import requests
        if isinstance(error, requests.exceptions.RequestException):
            return True
    except ImportError:
        pass
    return isinstance(error, OSError)


class Fritz:
    # TR-064 names first; the IGD names only exist with "status via UPnP" on
    STATUS_SERVICES = ("WANIPConnection1", "WANIPConn1", "WANPPPConnection1")
    LINK_SERVICES = ("WANCommonInterfaceConfig1", "WANCommonIFC1")

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.enabled = bool(cfg.fritz_user and cfg.fritz_password)
        self._fc = None

    def connection(self):
        if self._fc is None:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # router's own certificate
            from fritzconnection import FritzConnection
            self._fc = FritzConnection(
                address=self.cfg.router,
                user=self.cfg.fritz_user,
                password=self.cfg.fritz_password,
                timeout=8,
                use_tls=self.cfg.fritz_tls,
            )
        return self._fc

    def _call(self, services, action: str) -> dict:
        last_error: BaseException | None = None
        for name in services:
            try:
                return self.connection().call_action(name, action)
            except Exception as error:
                if _is_network_error(error):
                    self._fc = None
                    raise
                last_error = error
        assert last_error is not None
        raise last_error

    def snapshot(self) -> dict:
        snap: dict = {"time": now().isoformat(timespec="seconds")}
        if not self.enabled:
            snap["error"] = "no FRITZ!Box login configured"
            return snap
        try:
            self.connection()
        except Exception as error:
            self._fc = None
            snap["error"] = f"FRITZ!Box not reachable ({short_error(error)})"
            return snap
        errors = []
        try:
            snap["device_uptime"] = int(self._call(("DeviceInfo1",), "GetInfo")["NewUpTime"])
        except Exception as error:
            errors.append(f"router uptime: {short_error(error)}")
        try:
            info = self._call(self.STATUS_SERVICES, "GetStatusInfo")
            snap["connection_status"] = str(info.get("NewConnectionStatus"))
            snap["connection_uptime"] = int(info.get("NewUptime", 0))
        except Exception as error:
            errors.append(f"connection status: {short_error(error)}")
        try:
            info = self._call(self.LINK_SERVICES, "GetCommonLinkProperties")
            snap["link"] = str(info.get("NewPhysicalLinkStatus"))
        except Exception as error:
            errors.append(f"line status: {short_error(error)}")
        if errors:
            snap["error"] = "; ".join(errors)
        return snap

    def events(self) -> list[tuple[datetime | None, str]]:
        """The router's event log as (time, 'dd.mm.yy hh:mm:ss message') pairs."""
        from fritzconnection.lib.fritzstatus import FritzStatus
        try:
            device_log = FritzStatus(fc=self.connection()).get_avm_device_log()
        except Exception as error:
            if _is_network_error(error):
                self._fc = None
            raise
        result = []
        for event in device_log:
            try:
                stamp = event.datetime.replace(tzinfo=TZ)
            except Exception:
                stamp = None
            result.append((stamp, f"{event.date} {event.time} {event.msg}"))
        return result


class EventArchive:
    """Keeps every FRITZ!Box event ever seen, so a router restart can't erase them."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.known = set(path.read_text(encoding="utf-8").splitlines()) if path.exists() else set()

    def add(self, events) -> int:
        oldest_first = sorted(events, key=lambda e: e[0] or datetime.min.replace(tzinfo=TZ))
        new = []
        for _, line in oldest_first:
            if line not in self.known:
                new.append(line)
                self.known.add(line)
        if new:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write("\n".join(new) + "\n")
        return len(new)


# --------------------------------------------------------------------------
# diagnosis and report
# --------------------------------------------------------------------------

def diagnose(inc: dict, at: datetime | None = None) -> tuple[str, str]:
    at = at or now()
    down = {c: bool(inc["intervals"][c]) for c in COMPONENTS}
    s0 = inc.get("snapshot_start") or {}
    s1 = inc.get("snapshot_end") or {}
    elapsed = (at - inc["start"]).total_seconds()

    rebooted = "device_uptime" in s1 and s1["device_uptime"] <= elapsed + 60
    reconnected = (
        ("connection_uptime" in s1 and s1["connection_uptime"] <= elapsed + 60)
        or s0.get("connection_status", "Connected") != "Connected"
        or s0.get("link", "Up") != "Up"
    )
    router_view = "connection_status" in s0 or "connection_uptime" in s1
    stayed = (
        "The FRITZ!Box reported its internet connection as up the whole time"
        if router_view
        else "The FRITZ!Box's own status couldn't be read"
    )
    ipv6_tested = bool(inc.get("ipv6_available"))

    if down["router"]:
        if rebooted:
            return (
                "FRITZ!Box restarted",
                f"The router has only been running for {fmt_duration(s1['device_uptime'])}, so it "
                "restarted during the outage: power cut, crash, firmware update or a manual reboot. "
                "The FRITZ!Box events below usually say which.",
            )
        if "device_uptime" in s1:
            return (
                "Router or home network not responding",
                "The monitor couldn't reach the router, but the router didn't restart. Either the "
                "router hung, or the connection between this server and the router (cable, switch) failed.",
            )
        return (
            "Router or home network not responding",
            "The monitor couldn't reach the router, and the router's status couldn't be read afterwards either.",
        )
    if reconnected:
        return (
            "Internet connection dropped (line or provider)",
            "The FRITZ!Box itself lost its internet connection and had to reconnect. That points at the "
            "cable line or the provider. The FRITZ!Box events and the cable statistics "
            "(Internet > Cable Information) show more.",
        )
    if down["ipv4"] and ipv6_tested and not down["ipv6"]:
        return (
            "Provider's DS-Lite gateway (IPv4 only)",
            f"{stayed}, and IPv6 kept working. Only IPv4 failed, which runs through the provider's "
            "DS-Lite tunnel, so the provider's DS-Lite gateway (AFTR) is the likely cause.",
        )
    if down["ipv4"] and down["ipv6"]:
        return (
            "Provider network beyond your router",
            f"{stayed}, but both IPv4 and IPv6 traffic was lost after it. That points at the provider's "
            "network or the cable segment, not your equipment.",
        )
    if down["ipv4"]:
        return (
            "Provider side: IPv4 lost beyond your router",
            f"{stayed}, but IPv4 traffic was lost after it. IPv6 wasn't tested, so it's unclear whether "
            "only the DS-Lite tunnel or the whole connection failed.",
        )
    if down["ipv6"]:
        return (
            "IPv6 only",
            "IPv4 kept working and only IPv6 failed. Usually a provider-side IPv6 problem; most services "
            "fall back to IPv4, so you may not have noticed.",
        )
    if down["dns"]:
        return (
            "DNS only",
            "Connections to IP addresses kept working, but name lookups through the FRITZ!Box failed: "
            "the router's DNS or the provider's DNS servers had a problem.",
        )
    return ("Unclear", "The checks failed only briefly and inconsistently.")


def describe_snapshot(snap: dict | None) -> str:
    if not snap:
        return "not available"
    parts = []
    if "connection_status" in snap:
        parts.append(f"internet {snap['connection_status']}")
    if "connection_uptime" in snap:
        parts.append(f"connected for {fmt_duration(snap['connection_uptime'])}")
    if "link" in snap:
        parts.append(f"line {snap['link']}")
    if "device_uptime" in snap:
        parts.append(f"router running for {fmt_duration(snap['device_uptime'])}")
    text = ", ".join(parts) if parts else "no data"
    if snap.get("error"):
        text += f" ({snap['error']})"
    return text


def build_report(inc: dict, cfg: Config, baseline: str | None = None) -> str:
    start, end = inc["start"], inc["end"]
    duration = (end - start).total_seconds()
    end_text = f"{end:%H:%M:%S}" if end.date() == start.date() else f"{end:%d.%m.%Y %H:%M:%S}"
    indent = " " * 10
    out = [
        "INTERNET OUTAGE REPORT",
        "",
        f"Outage:   {start:%d.%m.%Y %H:%M:%S} - {end_text} ({fmt_duration(duration)})",
        f"Verdict:  {inc['verdict']}",
    ]
    out += textwrap.wrap(inc["explanation"], width=78, initial_indent=indent, subsequent_indent=indent)

    out += ["", "What the monitor saw (from inside your home network)"]
    names = {
        "router": f"Router {cfg.router}",
        "ipv4": "IPv4 internet",
        "ipv6": "IPv6 internet",
        "dns": "DNS via router",
    }
    for c in COMPONENTS:
        intervals = inc["intervals"][c]
        if c == "ipv6" and not inc.get("ipv6_available"):
            text = "not tested (IPv6 hasn't worked since the monitor started)"
        elif not intervals:
            text = "ok the whole time"
        else:
            parts = [f"{a:%H:%M:%S}-{b:%H:%M:%S}" for a, b in intervals[:6]]
            if len(intervals) > 6:
                parts.append(f"+{len(intervals) - 6} more")
            text = "down " + ", ".join(parts)
        out.append(f"  {names[c]:<24}{text}")

    out += [
        "",
        "What the FRITZ!Box said",
        f"  When the outage was detected: {describe_snapshot(inc.get('snapshot_start'))}",
        f"  After it was over:            {describe_snapshot(inc.get('snapshot_end'))}",
    ]

    for key, label in (("trace4", "IPv4"), ("trace6", "IPv6")):
        trace = inc.get(key)
        if not trace:
            continue
        hop = last_answering_hop(trace)
        note = f"last answer from hop {hop[0]}, {hop[1]}" if hop else "no hop answered"
        lines = trace.splitlines()
        if lines and lines[0].startswith("traceroute to"):
            lines = lines[1:]
        out += ["", f"{label} traceroute during the outage ({note})"]
        out += ["  " + line.strip() for line in lines[:10]]
        if key == "trace4" and baseline:
            hops = [line.strip() for line in baseline.splitlines() if re.match(r"\s*\d+\s", line)][:3]
            if hops:
                out += ["", "Normal IPv4 path (first hops, recorded while the connection worked)"]
                out += ["  " + h for h in hops]

    low, high = start - timedelta(minutes=2), end + timedelta(minutes=2)
    out += ["", f"FRITZ!Box events {low:%H:%M}-{high:%H:%M}"]
    events = inc.get("events") or []
    shown = [e for e in events if not (cfg.hide_events and cfg.hide_events.search(e))]
    hidden = len(events) - len(shown)
    if shown:
        out += ["  " + line for line in shown[:40]]
    if hidden:
        out.append(f"  ({hidden} device or login events left out here; they're in the local files)")
    if not events:
        if inc.get("events_error"):
            out.append(f"  could not read the event log: {inc['events_error']}")
        else:
            out.append("  none")

    out += ["", f"Monitor: {socket.gethostname()}. History: 'outage-monitor summary'; files in {cfg.data_dir}"]
    report = "\n".join(out)
    if len(report) > REPORT_LIMIT:
        report = report[: REPORT_LIMIT - 20] + "\n[report shortened]"
    return report


# --------------------------------------------------------------------------
# the monitor
# --------------------------------------------------------------------------

class Monitor:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.fritz = Fritz(cfg)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.archive = EventArchive(cfg.data_dir / "fritzbox-events.log")
        since = cfg.data_dir / "monitor-since"
        if not since.exists():
            since.write_text(now().isoformat(timespec="seconds") + "\n", encoding="utf-8")

        self.down_since: dict[str, datetime | None] = {c: None for c in COMPONENTS}
        self.fail_streak = 0
        self.ok_streak = 0
        self.first_ok: datetime | None = None
        self.incident: dict | None = None
        self.pending_report: str | None = None
        self.ipv6_ever_ok = False
        self.baseline4: str | None = None
        self.baseline_at = -1e12
        self.last_heartbeat = -1e12
        self.last_report_try = -1e12
        self.last_archive = -1e12
        self.heartbeat_failing = False

    # one round ------------------------------------------------------------

    def probe(self) -> dict[str, str]:
        state = {"router": "ok" if ping(self.cfg.router) else "down"}
        state["ipv4"] = "ok" if any_reachable(self.cfg.ipv4_targets, "4") else "down"
        if self.cfg.ipv6_targets and any_reachable(self.cfg.ipv6_targets, "6"):
            state["ipv6"] = "ok"
            self.ipv6_ever_ok = True
        else:
            state["ipv6"] = "down" if self.ipv6_ever_ok else "n/a"
        state["dns"] = "ok" if dns_works(self.cfg.router, self.cfg.dns_domain) else "down"
        return state

    def tick(self) -> None:
        t = now()
        state = self.probe()
        failing = {c: state[c] == "down" for c in COMPONENTS}

        for c in COMPONENTS:
            if failing[c] and self.down_since[c] is None:
                self.down_since[c] = t
                log(f"{LABELS[c]}: down")
            elif not failing[c] and self.down_since[c] is not None:
                began = self.down_since[c]
                self.down_since[c] = None
                log(f"{LABELS[c]}: back after {fmt_duration((t - began).total_seconds())}")
                if self.incident is not None:
                    self.incident["intervals"][c].append((began, t))

        healthy = not any(failing.values())
        if healthy:
            if self.ok_streak == 0:
                self.first_ok = t
            self.ok_streak += 1
            self.fail_streak = 0
        else:
            self.fail_streak += 1
            self.ok_streak = 0

        if self.incident is None and self.fail_streak >= self.cfg.fail_rounds:
            self.open_incident(state)
        elif self.incident is not None:
            if healthy and self.ok_streak >= self.cfg.recover_rounds:
                self.close_incident(self.first_ok or t)
            elif not healthy:
                self.add_traces(state)

        self.maybe_heartbeat(healthy)
        self.maybe_archive(state["router"] == "ok")
        if healthy:
            self.maybe_baseline()

    # incidents ------------------------------------------------------------

    def open_incident(self, state: dict[str, str]) -> None:
        start = min(t for t in self.down_since.values() if t is not None)
        failing = [LABELS[c] for c in COMPONENTS if state[c] == "down"]
        log(f"OUTAGE detected (since {start:%H:%M:%S}): {', '.join(failing)} down")
        self.incident = {
            "start": start,
            "intervals": {c: [] for c in COMPONENTS},
            "ipv6_available": self.ipv6_ever_ok,
            "snapshot_start": self.fritz.snapshot(),
            "trace4": None,
            "trace6": None,
        }
        self.add_traces(state)

    def add_traces(self, state: dict[str, str]) -> None:
        inc = self.incident
        if inc is None:
            return
        if state["ipv4"] == "down" and not inc["trace4"] and self.cfg.ipv4_targets:
            inc["trace4"] = traceroute(self.cfg.ipv4_targets[0], "4")
        if state["ipv6"] == "down" and not inc["trace6"] and self.cfg.ipv6_targets:
            inc["trace6"] = traceroute(self.cfg.ipv6_targets[0], "6")

    def close_incident(self, end: datetime) -> None:
        inc, self.incident = self.incident, None
        assert inc is not None
        inc["end"] = end
        inc["snapshot_end"] = self.fritz.snapshot()
        inc["events"], inc["events_error"] = [], None
        if self.fritz.enabled:
            try:
                all_events = self.fritz.events()
                self.archive.add(all_events)
                low, high = inc["start"] - timedelta(minutes=2), end + timedelta(minutes=2)
                window = sorted((ts, line) for ts, line in all_events if ts and low <= ts <= high)
                inc["events"] = [line for _, line in window]
            except Exception as error:
                inc["events_error"] = short_error(error)
        else:
            inc["events_error"] = "no FRITZ!Box login configured"

        inc["verdict"], inc["explanation"] = diagnose(inc)
        report = build_report(inc, self.cfg, self.baseline4)
        self.save(inc, report)
        self.pending_report = report
        log(f"OUTAGE over after {fmt_duration((end - inc['start']).total_seconds())}: {inc['verdict']}")

    def save(self, inc: dict, report: str) -> None:
        with (self.cfg.data_dir / "incidents.log").open("a", encoding="utf-8") as handle:
            handle.write(report + "\n\n" + "=" * 78 + "\n\n")
        record = {
            "start": inc["start"].isoformat(timespec="seconds"),
            "end": inc["end"].isoformat(timespec="seconds"),
            "duration_s": int((inc["end"] - inc["start"]).total_seconds()),
            "verdict": inc["verdict"],
            "explanation": inc["explanation"],
            "intervals": {
                c: [[a.isoformat(timespec="seconds"), b.isoformat(timespec="seconds")] for a, b in ivs]
                for c, ivs in inc["intervals"].items()
            },
            "ipv6_available": inc["ipv6_available"],
            "snapshot_start": inc["snapshot_start"],
            "snapshot_end": inc["snapshot_end"],
            "trace4": inc["trace4"],
            "trace6": inc["trace6"],
            "events": inc["events"],
            "events_error": inc["events_error"],
        }
        with (self.cfg.data_dir / "incidents.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    # background chores ----------------------------------------------------

    def maybe_heartbeat(self, healthy: bool) -> None:
        # No pings during an outage: healthchecks notices the silence and emails you.
        if not self.cfg.hc_url or self.incident is not None or not healthy:
            return
        t = mono()
        if self.pending_report is not None:
            if t - self.last_report_try < 30:
                return
            self.last_report_try = t
            if hc_ping(self.cfg.hc_url, self.pending_report):
                log("Outage report sent to healthchecks.io")
                self.pending_report = None
                self.last_heartbeat = t
            else:
                log("Sending the outage report failed, retrying in 30 s")
            return
        if t - self.last_heartbeat < self.cfg.heartbeat_interval:
            return
        self.last_heartbeat = t
        ok = hc_ping(self.cfg.hc_url)
        if not ok and not self.heartbeat_failing:
            log("Heartbeat to healthchecks.io failed although the internet checks pass")
        elif ok and self.heartbeat_failing:
            log("Heartbeat to healthchecks.io works again")
        self.heartbeat_failing = not ok

    def maybe_archive(self, router_ok: bool) -> None:
        if not self.fritz.enabled or not router_ok:
            return
        t = mono()
        if t - self.last_archive < self.cfg.archive_interval:
            return
        self.last_archive = t
        try:
            added = self.archive.add(self.fritz.events())
            if added:
                log(f"Archived {added} new FRITZ!Box events")
        except Exception as error:
            log(f"Could not read the FRITZ!Box event log: {short_error(error)}")

    def maybe_baseline(self) -> None:
        t = mono()
        if not self.cfg.ipv4_targets or t - self.baseline_at < BASELINE_REFRESH:
            return
        self.baseline_at = t
        self.baseline4 = traceroute(self.cfg.ipv4_targets[0], "4")


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def missing_tools() -> list[str]:
    return [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]


def run_monitor(cfg: Config) -> int:
    missing = missing_tools()
    if missing:
        log(f"Missing tools: {', '.join(missing)}. Run install.sh first.")
        return 1
    monitor = Monitor(cfg)
    log(
        f"outage-monitor {__version__} started: router {cfg.router}, IPv4 {', '.join(cfg.ipv4_targets)}, "
        f"IPv6 {', '.join(cfg.ipv6_targets) or 'off'}, every {cfg.interval:g} s, "
        f"healthchecks {'on' if cfg.hc_url else 'OFF'}, FRITZ!Box login {'on' if monitor.fritz.enabled else 'OFF'}"
    )
    try:
        while True:
            started = mono()
            try:
                monitor.tick()
            except Exception as error:
                log(f"Unexpected error in this round: {short_error(error)}")
            time.sleep(max(1.0, cfg.interval - (mono() - started)))
    except KeyboardInterrupt:
        return 0


def run_check(cfg: Config) -> int:
    missing = missing_tools()
    if missing:
        print(f"Missing tools: {', '.join(missing)}. Run install.sh first.")
        return 1
    print(f"Config file: {CONFIG_PATH}")
    print(f"  healthchecks URL: {'set' if cfg.hc_url else 'NOT SET'}")
    print(f"  FRITZ!Box login:  {cfg.fritz_user + ' (password set)' if cfg.fritz_user and cfg.fritz_password else 'NOT SET'}")
    print()

    def show(name: str, func) -> bool | None:
        started = mono()
        result = func()
        took = mono() - started
        text = "skipped" if result is None else ("OK" if result else "FAILED")
        print(f"  {name:<24}{text:<8}({took:.1f} s)")
        return result

    print("Probes")
    show(f"Router {cfg.router}", lambda: ping(cfg.router))
    show("IPv4 internet", lambda: any_reachable(cfg.ipv4_targets, "4"))
    ipv6 = show("IPv6 internet", lambda: any_reachable(cfg.ipv6_targets, "6") if cfg.ipv6_targets else None)
    show("DNS via router", lambda: dns_works(cfg.router, cfg.dns_domain))
    if ipv6 is False:
        global_v6 = run_cmd(["ip", "-6", "addr", "show", "scope", "global"], timeout=5)
        has_address = bool(global_v6 and "inet6" in global_v6.stdout)
        hint = ("this container has a global IPv6 address, so IPv6 traffic itself failed"
                if has_address else
                "this container has no global IPv6 address: set IPv6 to SLAAC in the Proxmox network settings")
        print(f"    -> {hint}")

    print()
    print("FRITZ!Box")
    fritz = Fritz(cfg)
    print(f"  Status: {describe_snapshot(fritz.snapshot())}")
    if fritz.enabled:
        try:
            events = sorted(fritz.events(), key=lambda e: e[0] or datetime.min.replace(tzinfo=TZ), reverse=True)
            print("  Latest events:")
            for _, line in events[:5]:
                print(f"    {line}")
        except Exception as error:
            print(f"  Event log: FAILED ({short_error(error)})")
            print("    -> the FRITZ!Box user needs the 'FRITZ!Box Settings' permission")

    print()
    if cfg.hc_url:
        print(f"healthchecks.io ping: {'OK' if hc_ping(cfg.hc_url) else 'FAILED'}")
    else:
        print("healthchecks.io ping: skipped (HC_PING_URL not set)")
    return 0


def run_summary(cfg: Config, days: int) -> int:
    path = cfg.data_dir / "incidents.jsonl"
    records = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    current = now()
    cutoff = current - timedelta(days=days)
    since_file = cfg.data_dir / "monitor-since"
    since = cutoff
    if since_file.exists():
        try:
            since = datetime.fromisoformat(since_file.read_text(encoding="utf-8").strip())
        except ValueError:
            pass
    period_start = max(cutoff, since)
    recent = [r for r in records if datetime.fromisoformat(r["start"]) >= cutoff]
    downtime = sum(r["duration_s"] for r in recent)
    span = max(1.0, (current - period_start).total_seconds())

    print(f"Monitoring since {period_start:%d.%m.%Y %H:%M} ({fmt_duration(span)})")
    print(f"Outages: {len(recent)}   Total downtime: {fmt_duration(downtime)}   "
          f"Availability: {100 * (1 - downtime / span):.3f} %")
    if recent:
        print()
        print(f"{'Start':<18}{'Duration':<14}Verdict")
        for r in recent:
            start = datetime.fromisoformat(r["start"])
            print(f"{start:%d.%m.%Y %H:%M}  {fmt_duration(r['duration_s']):<14}{r['verdict']}")
        print()
        print("By cause:")
        for verdict, count in Counter(r["verdict"] for r in recent).most_common():
            print(f"  {count} x {verdict}")
    print()
    print(f"Full reports: {cfg.data_dir / 'incidents.log'}")
    return 0


def main(argv: list[str]) -> int:
    global TZ
    cfg = Config()
    TZ = ZoneInfo(cfg.timezone)
    command = argv[1] if len(argv) > 1 else "run"
    if command in ("version", "--version"):
        print(f"outage-monitor {__version__}")
        return 0
    if command == "run":
        return run_monitor(cfg)
    if command == "check":
        return run_check(cfg)
    if command == "summary":
        days = int(argv[2]) if len(argv) > 2 else 30
        return run_summary(cfg, days)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
