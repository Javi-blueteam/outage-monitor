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
  outage-monitor docsis [N]       show the cable counters now and the last N logged readings
  outage-monitor supportdata      save the FRITZ!Box support data now (to test it)
  outage-monitor version          print the version
"""

from __future__ import annotations

import gzip
import hashlib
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
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

__version__ = "1.2.2"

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
    # Optional automatic FRITZ!Box restart (0 = off). See the README before turning it on.
    "AUTO_REBOOT_AFTER": "0",        # minutes an outage must last
    "AUTO_REBOOT_MAX_PER_DAY": "3",  # at most this many automatic restarts in 24 hours
    "AUTO_REBOOT_MIN_UPTIME": "30",  # minutes the router must have been running
    # Optional extras through the FRITZ!Box web interface (same login). See the README.
    "DOCSIS_INTERVAL": "0",     # seconds between cable counter readings (0 = off; cable models only)
    "SUPPORT_DATA_AFTER": "0",  # minutes into an outage to save the router's support data (0 = off)
    "SUPPORT_DATA_KEEP": "20",  # how many support data files to keep
    "DATA_DIR": "/var/lib/outage-monitor",
    "TIMEZONE": "",  # empty: use the system's time zone
    # Router events that say nothing about the internet connection and would put your
    # device names, MAC and IP addresses into the email. They stay in the local files.
    "REPORT_HIDE_EVENTS": (
        r"network device|wi-?fi device|wlan device|login to the fritz!box|login of user|"
        r"logging in from|netzwerkger|wlan-ger|anmeldung an der fritz|anmeldung de"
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
SUPPORT_DATA_WAIT = 300  # seconds a restart waits at most for support data still being saved
DOCSIS_LOG_MAX = 20_000_000  # bytes before docsis.jsonl is rotated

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
        after = float(values["AUTO_REBOOT_AFTER"] or 0)
        self.auto_reboot_after = 0.0 if after <= 0 else max(2.0, after)  # never sooner than 2 min
        self.auto_reboot_max = int(values["AUTO_REBOOT_MAX_PER_DAY"] or 0)
        self.auto_reboot_min_uptime = float(values["AUTO_REBOOT_MIN_UPTIME"] or 0)
        docsis = float(values["DOCSIS_INTERVAL"] or 0)
        self.docsis_interval = 0.0 if docsis <= 0 else max(60.0, docsis)  # at most once a minute
        support = float(values["SUPPORT_DATA_AFTER"] or 0)
        self.support_after = 0.0 if support <= 0 else max(1.0, support)
        self.support_keep = max(1, int(values["SUPPORT_DATA_KEEP"] or 20))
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

    def reboot(self) -> None:
        """Restart the FRITZ!Box (TR-064 DeviceConfig:Reboot)."""
        self._call(("DeviceConfig1",), "Reboot")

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


# --------------------------------------------------------------------------
# FRITZ!Box web interface (cable counters, support data)
# --------------------------------------------------------------------------

class WebError(Exception):
    pass


class FritzWeb:
    """Session on the FRITZ!Box web interface, for what TR-064 doesn't offer.

    Each new session shows up as a login in the router's event log, so one
    session is kept and reused (it stays valid while it is used every few minutes).
    """

    LOGIN = "/login_sid.lua?version=2"
    NO_SID = "0" * 16

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.base = f"{'https' if cfg.fritz_tls else 'http'}://{cfg.router}"
        self.sid: str | None = None
        self.session = None
        self.retry_login_at = -1e12

    def _session(self):
        if self.session is None:
            import requests
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # router's own certificate
            self.session = requests.Session()
            self.session.verify = False
        return self.session

    @staticmethod
    def challenge_response(challenge: str, password: str) -> str:
        if challenge.startswith("2$"):  # PBKDF2, FRITZ!OS 7.24 and later
            _, iter1, salt1, iter2, salt2 = challenge.split("$")
            first = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt1), int(iter1))
            second = hashlib.pbkdf2_hmac("sha256", first, bytes.fromhex(salt2), int(iter2))
            return f"{salt2}${second.hex()}"
        digest = hashlib.md5(f"{challenge}-{password}".encode("utf-16-le")).hexdigest()
        return f"{challenge}-{digest}"

    def login(self) -> str:
        if mono() < self.retry_login_at:
            raise WebError("web login paused after a failed attempt (retrying later)")
        session = self._session()
        root = ET.fromstring(session.get(self.base + self.LOGIN, timeout=10).text)
        block = int(root.findtext("BlockTime") or 0)
        if block > 0:
            self.retry_login_at = mono() + block + 5
            raise WebError(f"the router blocks logins for {block} s after failed attempts")
        response = self.challenge_response(root.findtext("Challenge") or "", self.cfg.fritz_password)
        reply = session.post(self.base + self.LOGIN, timeout=15,
                             data={"username": self.cfg.fritz_user, "response": response})
        sid = ET.fromstring(reply.text).findtext("SID") or self.NO_SID
        if sid == self.NO_SID:
            # A wrong password makes the router block logins for longer and longer: don't keep trying.
            self.retry_login_at = mono() + 1800
            raise WebError("web login rejected: check FRITZ_USER and FRITZ_PASSWORD")
        self.sid = sid
        return sid

    def logout(self) -> None:
        if self.sid:
            try:
                self._session().get(f"{self.base}{self.LOGIN}&logout=1&sid={self.sid}", timeout=5)
            except Exception:
                pass
            self.sid = None

    def docsis(self) -> dict:
        """The cable channel table (Internet > Cable Information > Channels) as a compact sample."""
        for attempt in (1, 2):
            if not self.sid or attempt == 2:
                self.login()
            reply = self._session().post(self.base + "/data.lua", timeout=15, data={
                "xhr": "1", "sid": self.sid, "lang": "de", "page": "docInfo", "xhrId": "all",
            })
            if reply.status_code == 200:
                try:
                    payload = reply.json()
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                    return parse_docsis(payload)
            if attempt == 2:
                raise WebError(f"no cable data from the web interface (HTTP {reply.status_code})")
        raise AssertionError("unreachable")

    def support_data(self, path: Path) -> int:
        """Save the support data (as offered under Help and Info > FRITZ!Box Support), gzipped.
        Returns the uncompressed size. The router takes a while to put it together."""
        self.login()  # a fresh session: this may run next to the periodic readings
        try:
            reply = self._session().post(
                self.base + "/cgi-bin/firmwarecfg",
                files={"sid": (None, self.sid), "SupportData": (None, "")},
                stream=True, timeout=(10, 300),
            )
            if reply.status_code != 200:
                raise WebError(f"HTTP {reply.status_code} from the router")
            chunks = reply.iter_content(chunk_size=65536)
            first = b""
            for chunk in chunks:
                first += chunk
                if len(first) >= 4096:
                    break
            if b"BEGIN SECTION" not in first and b"Support Data" not in first:
                if b"<html" in first.lower() or b"<!doctype" in first.lower():
                    raise WebError("the router sent a web page instead of support data "
                                   "(the user needs the 'FRITZ!Box Settings' permission)")
                raise WebError("the router's answer doesn't look like support data")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)  # it holds private details
            partial = path.with_name(path.name + ".part")
            size = 0
            with gzip.open(partial, "wb") as handle:
                handle.write(first)
                size += len(first)
                for chunk in chunks:
                    handle.write(chunk)
                    size += len(chunk)
            os.chmod(partial, 0o600)
            partial.replace(path)
            return size
        finally:
            self.logout()


def _num(value):
    try:
        return float(str(value).replace(",", ".").strip())
    except (TypeError, ValueError):
        return None


DOCSIS_FIELDS = (
    ("channelID", "id"), ("channel", "id"), ("frequency", "freq"), ("powerLevel", "pwr"),
    ("mse", "mse"), ("mer", "mer"), ("corrErrors", "corr"), ("nonCorrErrors", "unc"),
    ("modulation", "mod"), ("type", "mod"),
)


def parse_docsis(payload: dict) -> dict:
    """Keep the numbers that matter from the web interface's docInfo answer."""
    data = payload.get("data", payload)
    downstream, upstream = data.get("channelDs"), data.get("channelUs")
    if not isinstance(downstream, dict):
        raise ValueError("no cable channel data (not a cable model, or this FRITZ!OS shows it differently)")
    sample: dict = {}
    for direction, block in (("ds", downstream), ("us", upstream if isinstance(upstream, dict) else {})):
        for kind in ("docsis30", "docsis31"):
            rows = []
            for channel in block.get(kind) or []:
                if not isinstance(channel, dict):
                    continue
                row: dict = {}
                for source, name in DOCSIS_FIELDS:
                    if source not in channel or name in row:
                        continue
                    value = channel[source]
                    number = _num(value) if name not in ("mod", "freq") else None
                    if name in ("corr", "unc", "id") and number is not None:
                        number = int(number)
                    row[name] = number if number is not None else str(value)
                rows.append(row)
            sample[direction + kind[-2:]] = rows
    if not any(sample.get(key) for key in ("ds30", "ds31")):
        raise WebError("the cable channel table is empty (cable not synchronized yet)")
    return sample


def docsis_totals(sample: dict) -> dict:
    totals: dict = {}
    for key in ("ds30", "ds31", "us30", "us31"):
        rows = sample.get(key) or []
        info: dict = {"channels": len(rows)}
        for field in ("corr", "unc"):
            values = [r[field] for r in rows if isinstance(r.get(field), int)]
            if values:
                info[field] = sum(values)
        for field in ("pwr", "mse", "mer"):
            values = [r[field] for r in rows if isinstance(r.get(field), float)]
            if values:
                info[field] = (min(values), max(values))
        totals[key] = info
    return totals


def _span(pair, unit: str) -> str:
    low, high = pair
    return f"{low:g} {unit}" if low == high else f"{low:g} to {high:g} {unit}"


def describe_docsis(sample: dict | None) -> str:
    if not sample:
        return "no reading"
    t = docsis_totals(sample)
    ds = f"downstream {t['ds30']['channels']} + {t['ds31']['channels']} channels (3.0 + 3.1)"
    for key, field, unit in (("ds30", "pwr", "dBmV"), ("ds30", "mse", "dB MSE"), ("ds31", "mer", "dB MER")):
        if field in t[key]:
            ds += f", {_span(t[key][field], unit)}"
    us = f"upstream {t['us30']['channels']} + {t['us31']['channels']}"
    powers = [t[k]["pwr"][1] for k in ("us30", "us31") if "pwr" in t[k]]
    if powers:
        us += f", up to {max(powers):g} dBmV"
    errors = []
    for key, label in (("ds30", "3.0"), ("ds31", "3.1")):
        if "corr" in t[key] or "unc" in t[key]:
            parts = [f"{t[key][f]} {name}" for f, name in (("corr", "corrected"), ("unc", "uncorrectable")) if f in t[key]]
            errors.append(f"{label}: " + " / ".join(parts))
    text = f"{ds}; {us}"
    if errors:
        text += "; errors since router start " + ", ".join(errors)
    return text


def docsis_change(old: dict | None, new: dict | None) -> dict | None:
    """Counter changes between two readings, or {'reset': True} if the router restarted in between."""
    if not old or not new:
        return None
    change: dict = {"corr": 0, "unc": 0, "unc_channels": [], "lost": [], "new": []}
    for key in ("ds30", "ds31"):
        before = {r.get("id"): r for r in old.get(key) or []}
        after = {r.get("id"): r for r in new.get(key) or []}
        change["lost"] += [f"{key[-2]}.{key[-1]}/{i}" for i in before if i not in after]
        change["new"] += [f"{key[-2]}.{key[-1]}/{i}" for i in after if i not in before]
        for channel, row in after.items():
            if channel not in before:
                continue
            for field in ("corr", "unc"):
                a, b = before[channel].get(field), row.get(field)
                if isinstance(a, int) and isinstance(b, int):
                    if b < a:
                        return {"reset": True}
                    change[field] += b - a
                    if field == "unc" and b > a:
                        change["unc_channels"].append(channel)
    return change


def describe_change(change: dict | None) -> str:
    if change is None:
        return ""
    if change.get("reset"):
        return "counters were reset in between (router restart)"
    text = f"+{change['corr']} corrected, +{change['unc']} uncorrectable"
    if change["unc_channels"]:
        text += f" (on channel {', '.join(str(c) for c in change['unc_channels'][:8])})"
    if change["lost"]:
        text += f"; channels gone: {', '.join(change['lost'][:8])}"
    if change["new"]:
        text += f"; new channels: {', '.join(change['new'][:8])}"
    return text


DOCSIS_KEYS = ("docsis_before", "docsis_start", "docsis_before_reboot", "docsis_end")
DOCSIS_LABELS = {
    "docsis_before": "Last reading before the outage",
    "docsis_start": "When the outage was detected",
    "docsis_before_reboot": "Just before the automatic restart",
    "docsis_end": "After it was over",
}


def support_record(capture: dict | None) -> dict | None:
    if not capture:
        return None
    return {key: value for key, value in capture.items() if key != "started_mono"}


def prune_support_data(folder: Path, keep: int) -> None:
    files = sorted(folder.glob("support-*.txt.gz"))
    for old in files[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass


def docsis_section(inc: dict) -> list[str]:
    readings = [(key, inc.get(key)) for key in DOCSIS_KEYS if inc.get(key)]
    if not readings:
        return []
    out = ["", "Cable signal (DOCSIS readings from the FRITZ!Box)"]
    previous = None
    for key, reading in readings:
        stamp = datetime.fromisoformat(reading["time"])
        out.append(f"  {DOCSIS_LABELS[key]} ({stamp:%H:%M:%S}):")
        out += textwrap.wrap(describe_docsis(reading["sample"]), width=78,
                             initial_indent="    ", subsequent_indent="    ")
        if previous is not None:
            change = docsis_change(previous["sample"], reading["sample"])
            if change is not None:
                since = datetime.fromisoformat(previous["time"])
                out.append(f"    change since {since:%H:%M:%S}: {describe_change(change)}")
        previous = reading
    # Did the signal change while the internet was gone? (counters restart with the router)
    first = inc.get("docsis_before") or inc.get("docsis_start")
    last = inc.get("docsis_before_reboot") or (None if inc.get("reboot_at") else inc.get("docsis_end"))
    if first and last and first is not last:
        change = docsis_change(first["sample"], last["sample"])
        if change and not change.get("reset"):
            if change["unc"] > 0 or change["lost"]:
                verdict = ("Uncorrectable errors rose or channels were lost during the outage: "
                           "the cable signal itself was disturbed.")
            else:
                verdict = ("No new uncorrectable errors and no lost channels during the outage: "
                           "the cable signal looked clean.")
            out += textwrap.wrap(verdict, width=78, initial_indent="  -> ", subsequent_indent="     ")
    return out


EVENT_LINE = re.compile(r"^(\d{2}\.\d{2}\.\d{2}) (\d{2}:\d{2}:\d{2}) ")


def event_time(line: str) -> datetime | None:
    match = EVENT_LINE.match(line)
    if not match:
        return None
    try:
        return datetime.strptime(f"{match.group(1)} {match.group(2)}", "%d.%m.%y %H:%M:%S").replace(tzinfo=TZ)
    except ValueError:
        return None


class EventArchive:
    """Keeps every FRITZ!Box event ever seen, so a router restart can't erase them."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        self.known = set(self.lines)

    def between(self, low: datetime, high: datetime) -> list[str]:
        """Archived events from low to high, oldest first."""
        found = []
        for line in self.lines:
            stamp = event_time(line)
            if stamp and low <= stamp <= high:
                found.append((stamp, line))
        found.sort(key=lambda item: item[0])
        return [line for _, line in found]

    def add(self, events) -> int:
        oldest_first = sorted(events, key=lambda e: e[0] or datetime.min.replace(tzinfo=TZ))
        new = []
        for _, line in oldest_first:
            if line not in self.known:
                new.append(line)
                self.known.add(line)
                self.lines.append(line)
        if new:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write("\n".join(new) + "\n")
        return len(new)


# --------------------------------------------------------------------------
# diagnosis and report
# --------------------------------------------------------------------------

def restart_during(inc: dict, at: datetime | None = None) -> datetime | None:
    """If the router restarted in the middle of an outage it didn't cause, when that happened."""
    if inc.get("reboot_at"):
        return inc["reboot_at"]
    router = inc["intervals"]["router"]
    if not router:
        return None
    went_down = router[0][0]
    answered_at_start = "connection_status" in (inc.get("snapshot_start") or {})
    if (went_down - inc["start"]).total_seconds() <= 0 or (
        (went_down - inc["start"]).total_seconds() <= 60 and not answered_at_start
    ):
        return None  # the router was down from the start: it's part of the cause
    s1 = inc.get("snapshot_end") or {}
    if "device_uptime" in s1:
        since = ((at or now()) - went_down).total_seconds()
        if s1["device_uptime"] > since + 120:
            return None  # unreachable for a while, but it didn't restart
    return went_down


def _diagnose_restart(inc: dict, restart: datetime) -> tuple[str, str]:
    """An outage that a router restart ended: judge it by what had failed before the restart."""
    s0 = inc.get("snapshot_start") or {}
    down = {
        c: c != "router" and any(began < restart for began, _ in inc["intervals"][c])
        for c in COMPONENTS
    }
    reconnected = s0.get("connection_status", "Connected") != "Connected" or s0.get("link", "Up") != "Up"
    stayed = (
        "The FRITZ!Box reported its internet connection as up"
        if "connection_status" in s0
        else "The FRITZ!Box's own status couldn't be read"
    )
    ipv6_tested = bool(inc.get("ipv6_available"))
    stuck = True
    if reconnected:
        title, seen = "Internet connection dropped", "The FRITZ!Box itself had lost its internet connection."
        stuck = False
    elif down["ipv4"] and ipv6_tested and not down["ipv6"]:
        title = "DS-Lite tunnel (IPv4) stuck"
        seen = f"{stayed}, and IPv6 kept working; only IPv4, which runs through the provider's DS-Lite tunnel, failed."
    elif down["ipv4"] and down["ipv6"]:
        title = "Connection stuck beyond your router"
        seen = f"{stayed}, but IPv4 and IPv6 traffic was lost after it."
    elif down["ipv4"]:
        title = "IPv4 stuck beyond your router"
        seen = f"{stayed}, but IPv4 traffic was lost after it (IPv6 wasn't tested)."
    elif down["ipv6"]:
        title, seen = "IPv6 only", "Only IPv6 failed."
    elif down["dns"]:
        title, seen = "DNS only", "Only name lookups through the FRITZ!Box failed."
    else:
        title, seen = "Unclear", "The checks failed only briefly and inconsistently."
        stuck = False
    how = " automatically" if inc.get("reboot_at") else ""
    back = fmt_duration((inc["end"] - restart).total_seconds())
    explanation = (
        f"{seen} The outage ended after the FRITZ!Box was restarted{how} at {restart:%H:%M}, "
        f"and the internet was back {back} later."
    )
    if stuck:
        explanation += (
            " A restart rebuilds the router's whole connection to the provider, so the connection was "
            "stuck rather than cut: the cause is either on the provider's side or in the router's software."
        )
    return f"{title}, fixed by router restart", explanation


def diagnose(inc: dict, at: datetime | None = None) -> tuple[str, str]:
    at = at or now()
    restart = restart_during(inc, at)
    if restart is not None:
        return _diagnose_restart(inc, restart)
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
    ]
    if inc.get("reboot_at"):
        out.append(f"  Before the automatic restart: {describe_snapshot(inc.get('snapshot_before_reboot'))}")
        out.append(f"  Restarted automatically at {inc['reboot_at']:%H:%M:%S}")
    elif inc.get("reboot_skip_reason"):
        out.append(f"  Not restarted automatically: {inc['reboot_skip_reason']}")
    out.append(f"  After it was over:            {describe_snapshot(inc.get('snapshot_end'))}")
    support = inc.get("support")
    if support:
        if support["done"] and not support["error"]:
            started = datetime.fromisoformat(support["started"])
            out.append(f"  Support data saved at {started:%H:%M:%S} ({support['size'] / 1e6:.1f} MB, "
                       f"took {support['seconds']} s):")
            out.append(f"    {support['path']}")
        elif support["done"]:
            out.append(f"  Support data not saved: {support['error']}")
        else:
            out.append(f"  Support data still being saved when the outage ended: {support['path']}")
    elif inc.get("support_skipped"):
        out.append(f"  Support data not saved: {inc['support_skipped']}")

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

    out += docsis_section(inc)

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
        # web interface extras (cable counters, support data)
        self.web = FritzWeb(cfg) if self.fritz.enabled else None
        self.make_web = lambda: FritzWeb(cfg)  # support data gets its own session
        self.start_thread = lambda target: threading.Thread(target=target, name="support-data", daemon=True).start()
        self.docsis_recent: list[dict] = []
        self.docsis_at = -1e12
        self.docsis_off: str | None = None
        self.docsis_error: str | None = None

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
                self.maybe_support_data(state)
                self.maybe_auto_reboot(state)

        self.maybe_heartbeat(healthy)
        self.maybe_archive(state["router"] == "ok")
        self.maybe_docsis(state["router"] == "ok")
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
            "reboot_at": None,
            "support": None,
            "docsis_before": next((r for r in reversed(self.docsis_recent)
                                   if 0 < (start - datetime.fromisoformat(r["time"])).total_seconds()
                                   <= max(2 * self.cfg.docsis_interval, 600)), None),
            "docsis_start": self.read_docsis("outage detected") if state["router"] == "ok" else None,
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
        inc["docsis_end"] = self.read_docsis("outage over")
        fetch_error = None
        if self.fritz.enabled:
            try:
                self.archive.add(self.fritz.events())
            except Exception as error:
                fetch_error = short_error(error)
        else:
            fetch_error = "no FRITZ!Box login configured"
        # From the local archive, so events from before a router restart are included too
        inc["events"] = self.archive.between(inc["start"] - timedelta(minutes=2), end + timedelta(minutes=2))
        inc["events_error"] = None if inc["events"] else fetch_error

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
            "auto_reboot_at": inc["reboot_at"].isoformat(timespec="seconds") if inc.get("reboot_at") else None,
            "snapshot_before_reboot": inc.get("snapshot_before_reboot"),
            "support_skipped": inc.get("support_skipped"),
            "support_data": support_record(inc.get("support")),
            "docsis": {key: inc.get(key) for key in DOCSIS_KEYS},
            "snapshot_start": inc["snapshot_start"],
            "snapshot_end": inc["snapshot_end"],
            "trace4": inc["trace4"],
            "trace6": inc["trace6"],
            "events": inc["events"],
            "events_error": inc["events_error"],
        }
        with (self.cfg.data_dir / "incidents.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    # automatic router restart ----------------------------------------------

    def recent_reboots(self) -> list[datetime]:
        path = self.cfg.data_dir / "auto-restarts.log"
        if not path.exists():
            return []
        cutoff = now() - timedelta(hours=24)
        found = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                stamp = datetime.fromisoformat(line.strip())
            except ValueError:
                continue
            if stamp >= cutoff:
                found.append(stamp)
        return found

    def maybe_auto_reboot(self, state: dict[str, str]) -> None:
        """Restart the FRITZ!Box when it says it's online but nothing gets through.

        Only once per outage, only after AUTO_REBOOT_AFTER minutes, at most
        AUTO_REBOOT_MAX_PER_DAY times a day, and never shortly after a restart.
        """
        cfg, inc = self.cfg, self.incident
        if cfg.auto_reboot_after <= 0 or not self.fritz.enabled or inc is None:
            return
        if inc.get("reboot_at") or inc.get("reboot_tried"):
            return
        if state["router"] != "ok" or state["ipv4"] != "down":
            return
        running = (now() - inc["start"]).total_seconds()
        if running < cfg.auto_reboot_after * 60:
            return
        if cfg.support_after > 0 and self.web is not None and not inc["intervals"]["router"]:
            # The restart wipes what the support data would show: save it first.
            if inc.get("support") is None:
                self.start_support_data(inc)
            capture = inc["support"]
            if not capture["done"] and mono() - capture["started_mono"] < SUPPORT_DATA_WAIT:
                if not inc.get("support_wait_logged"):
                    log("Waiting for the support data before a possible automatic restart")
                    inc["support_wait_logged"] = True
                return
        if mono() - inc.get("reboot_checked", -1e12) < 60:
            return  # look at the router at most once a minute
        inc["reboot_checked"] = mono()

        def skip(reason: str) -> None:
            if inc.get("reboot_skip_reason") != reason:
                log(f"Not restarting the FRITZ!Box: {reason}")
                inc["reboot_skip_reason"] = reason

        recent = self.recent_reboots()
        if len(recent) >= cfg.auto_reboot_max:
            return skip(f"already {len(recent)} automatic restart(s) in the last 24 hours")
        snap = self.fritz.snapshot()
        if "device_uptime" not in snap:
            return skip(f"router status unavailable ({snap.get('error', 'unknown error')})")
        if snap["device_uptime"] < cfg.auto_reboot_min_uptime * 60:
            return skip(f"the router has only been running for {fmt_duration(snap['device_uptime'])}")
        if snap.get("link", "Up") != "Up" or snap.get("connection_status", "Connected") != "Connected":
            return skip("the router itself reports its line or connection as down, so a restart is unlikely to help")

        # A restart erases the router's event log: save it first.
        try:
            self.archive.add(self.fritz.events())
        except Exception as error:
            log(f"Could not save the FRITZ!Box event log before restarting: {short_error(error)}")
        inc["snapshot_before_reboot"] = snap
        inc["docsis_before_reboot"] = self.read_docsis("before automatic restart")
        inc["reboot_tried"] = True
        log(f"Restarting the FRITZ!Box automatically: outage running for {fmt_duration(running)}, "
            "router reports connected but nothing gets through")
        try:
            self.fritz.reboot()
        except Exception as error:
            log(f"Automatic restart may have failed: {short_error(error)}")
            inc["reboot_skip_reason"] = f"restart request failed ({short_error(error)})"
            return
        inc["reboot_at"] = now()
        with (cfg.data_dir / "auto-restarts.log").open("a", encoding="utf-8") as handle:
            handle.write(inc["reboot_at"].isoformat(timespec="seconds") + "\n")

    # support data -----------------------------------------------------------

    def maybe_support_data(self, state: dict[str, str]) -> None:
        inc = self.incident
        if self.cfg.support_after <= 0 or self.web is None or inc is None or inc.get("support") is not None:
            return
        if state["router"] != "ok":
            return
        if inc["intervals"]["router"]:
            if not inc.get("support_skipped"):
                inc["support_skipped"] = "the router restarted before it was due"
                log("Not saving support data: the router restarted during this outage")
            return
        if (now() - inc["start"]).total_seconds() >= self.cfg.support_after * 60:
            self.start_support_data(inc)

    def start_support_data(self, inc: dict) -> None:
        """Save the router's support data in the background (it takes the router a while)."""
        started = now()
        folder = self.cfg.data_dir / "supportdata"
        path = folder / f"support-{started:%Y%m%d-%H%M%S}.txt.gz"
        capture = {"path": str(path), "started": started.isoformat(timespec="seconds"),
                   "started_mono": mono(), "done": False, "error": None, "size": None, "seconds": None}
        inc["support"] = capture
        log(f"Saving the FRITZ!Box support data (outage running for "
            f"{fmt_duration((started - inc['start']).total_seconds())})")

        def work() -> None:
            began = mono()
            try:
                capture["size"] = self.make_web().support_data(path)
                prune_support_data(folder, self.cfg.support_keep)
            except Exception as error:
                capture["error"] = short_error(error)
            capture["seconds"] = round(mono() - began)
            capture["done"] = True
            if capture["error"]:
                log(f"Saving the support data failed: {capture['error']}")
            else:
                log(f"Support data saved: {path} ({capture['size'] / 1e6:.1f} MB, {capture['seconds']} s)")

        self.start_thread(work)

    # cable counters -----------------------------------------------------------

    def read_docsis(self, why: str) -> dict | None:
        if self.cfg.docsis_interval <= 0 or self.web is None or self.docsis_off:
            return None
        try:
            sample = self.web.docsis()
        except ValueError as error:
            self.docsis_off = str(error)
            log(f"Cable counters switched off: {error}")
            return None
        except Exception as error:
            message = short_error(error)
            if message != self.docsis_error:
                log(f"Could not read the cable counters: {message}")
                self.docsis_error = message
            return None
        if self.docsis_error:
            log("Cable counters readable again")
            self.docsis_error = None
        reading = {"time": now().isoformat(timespec="seconds"), "why": why, "sample": sample}
        path = self.cfg.data_dir / "docsis.jsonl"
        try:
            if path.exists() and path.stat().st_size > DOCSIS_LOG_MAX:
                path.replace(path.with_name("docsis.jsonl.1"))
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(reading, ensure_ascii=False) + "\n")
        except OSError as error:
            log(f"Could not write {path}: {short_error(error)}")
        self.docsis_recent = (self.docsis_recent + [reading])[-3:]
        return reading

    def maybe_docsis(self, router_ok: bool) -> None:
        if self.cfg.docsis_interval <= 0 or not router_ok:
            return
        if mono() - self.docsis_at < self.cfg.docsis_interval:
            return
        self.docsis_at = mono()
        self.read_docsis("periodic")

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
    extras = []
    if cfg.auto_reboot_after > 0:
        extras.append(f"automatic restart after {cfg.auto_reboot_after:g} min")
    if cfg.support_after > 0:
        extras.append(f"support data after {cfg.support_after:g} min")
    if cfg.docsis_interval > 0:
        extras.append(f"cable counters every {cfg.docsis_interval:g} s")
    if extras:
        log("Extras: " + ", ".join(extras) + ("" if monitor.fritz.enabled else " (inactive: needs the FRITZ!Box login)"))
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
    if cfg.auto_reboot_after > 0:
        needs = "" if cfg.fritz_user and cfg.fritz_password else " (inactive: needs the FRITZ!Box login)"
        print(f"  Automatic router restart: after {cfg.auto_reboot_after:g} min, at most {cfg.auto_reboot_max} per day{needs}")
    else:
        print("  Automatic router restart: off")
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
        check_web(cfg)

    print()
    if cfg.hc_url:
        print(f"healthchecks.io ping: {'OK' if hc_ping(cfg.hc_url) else 'FAILED'}")
    else:
        print("healthchecks.io ping: skipped (HC_PING_URL not set)")
    return 0


def check_web(cfg: Config) -> None:
    print()
    print("FRITZ!Box web interface (cable counters, support data)")
    web = FritzWeb(cfg)
    try:
        web.login()
        print("  Web login:      OK")
    except Exception as error:
        print(f"  Web login:      FAILED ({short_error(error)})")
        return
    try:
        sample = web.docsis()
        print("  Cable counters: OK")
        print(textwrap.fill(describe_docsis(sample), width=78, initial_indent="    ", subsequent_indent="    "))
        if cfg.docsis_interval > 0:
            print(f"    logged every {cfg.docsis_interval:g} s and at every outage")
        else:
            print("    not logged: set DOCSIS_INTERVAL=300 to log them")
    except ValueError as error:
        print(f"  Cable counters: not available ({error})")
    except Exception as error:
        print(f"  Cable counters: FAILED ({short_error(error)})")
    finally:
        web.logout()
    if cfg.support_after > 0:
        print(f"  Support data:   saved {cfg.support_after:g} min into an outage, keeping the last {cfg.support_keep}")
        if 0 < cfg.auto_reboot_after <= cfg.support_after:
            print("    the automatic restart waits for it (it starts when the restart is due)")
        print("    test it once with: outage-monitor supportdata  (takes about a minute)")
    else:
        print("  Support data:   off (set SUPPORT_DATA_AFTER to turn it on)")


def run_docsis(cfg: Config, count: int) -> int:
    if not (cfg.fritz_user and cfg.fritz_password):
        print("Needs FRITZ_USER and FRITZ_PASSWORD in the config file.")
        return 1
    web = FritzWeb(cfg)
    try:
        sample = web.docsis()
    except Exception as error:
        print(f"Could not read the cable counters: {short_error(error)}")
        return 1
    finally:
        web.logout()
    print(f"Cable channels now ({now():%d.%m.%Y %H:%M:%S}); error counters count since the router started")
    for key, title in (("ds30", "Downstream DOCSIS 3.0"), ("ds31", "Downstream DOCSIS 3.1"),
                       ("us30", "Upstream DOCSIS 3.0"), ("us31", "Upstream DOCSIS 3.1")):
        rows = sample.get(key) or []
        if not rows:
            continue
        print(f"\n{title}")
        print(f"  {'ID':>4} {'Frequency':>18} {'Power':>7} {'MSE/MER':>8} {'Corrected':>11} {'Uncorr.':>9}  Modulation")
        for r in rows:
            quality = r.get("mse", r.get("mer", ""))
            print(f"  {str(r.get('id', '')):>4} {str(r.get('freq', '')):>18} {str(r.get('pwr', '')):>7} "
                  f"{str(quality):>8} {str(r.get('corr', '')):>11} {str(r.get('unc', '')):>9}  {r.get('mod', '')}")
    path = cfg.data_dir / "docsis.jsonl"
    if count > 0 and path.exists():
        readings = []
        for line in path.read_text(encoding="utf-8").splitlines()[-(count + 1):]:
            try:
                readings.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        previous = readings.pop(0) if len(readings) > count else None
        print(f"\nLast {len(readings)} logged readings, with the change since the one before ({path})")
        for reading in readings:
            stamp = datetime.fromisoformat(reading["time"])
            change = describe_change(docsis_change(previous["sample"], reading["sample"])) if previous else ""
            print(f"  {stamp:%d.%m. %H:%M:%S}  {reading.get('why', ''):<26}{change}")
            previous = reading
    return 0


def run_supportdata(cfg: Config) -> int:
    if not (cfg.fritz_user and cfg.fritz_password):
        print("Needs FRITZ_USER and FRITZ_PASSWORD in the config file.")
        return 1
    folder = cfg.data_dir / "supportdata"
    path = folder / f"support-{now():%Y%m%d-%H%M%S}-manual.txt.gz"
    print("Asking the FRITZ!Box for its support data (this takes a while)...")
    started = mono()
    try:
        size = FritzWeb(cfg).support_data(path)
    except Exception as error:
        print(f"FAILED: {short_error(error)}")
        return 1
    prune_support_data(folder, cfg.support_keep)
    print(f"Saved {path}")
    print(f"  {size / 1e6:.1f} MB uncompressed, {path.stat().st_size / 1e6:.1f} MB on disk, took {mono() - started:.0f} s")
    print(f"  Read it with: zless {path}")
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
    restarted = [r for r in recent if r.get("auto_reboot_at")]
    if restarted:
        print(f"Automatic router restarts: {len(restarted)}")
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
    if command == "docsis":
        return run_docsis(cfg, int(argv[2]) if len(argv) > 2 else 12)
    if command == "supportdata":
        return run_supportdata(cfg)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
