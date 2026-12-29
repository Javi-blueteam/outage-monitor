"""Simulated outages against outage_monitor.py with all network access mocked.

Run:  python3 tests/test_monitor.py
"""
import re
import importlib.util
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

MODULE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "outage_monitor.py"
TZ = ZoneInfo("Europe/Berlin")


def load(data_dir):
    os.environ["OUTAGE_MONITOR_CONFIG"] = "/nonexistent.env"
    os.environ["DATA_DIR"] = str(data_dir)
    os.environ["HC_PING_URL"] = "https://hc-ping.com/test"
    os.environ["FRITZ_USER"] = "outagemon"
    os.environ["FRITZ_PASSWORD"] = "secret"
    spec = importlib.util.spec_from_file_location("om", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.TZ = TZ
    return mod


class World:
    """Scripted network state plus a fake clock."""

    def __init__(self, mod, start):
        self.mod = mod
        self.t = start
        self.m = 1000.0
        self.state = {"router": True, "ipv4": True, "ipv6": True, "dns": True}
        self.hc_calls = []
        self.router_boot = start - timedelta(days=3)
        self.conn_since = start - timedelta(hours=1)
        self.router_connected = True
        self.events = [(start - timedelta(hours=2), "17.12.26 10:39:00 Internet connection established successfully.")]
        self.schedule = []
        self.reboots = []
        self.unc = 0                 # uncorrectable cable errors the fake router reports
        self.support_seconds = 60    # how long saving support data takes (None: never finishes)
        self.support_calls = []
        mod.now = lambda: self.t
        mod.mono = lambda: self.m
        mod.ping = lambda host, family="": self.state["router"] if host == "192.168.178.1" else False
        mod.any_reachable = lambda targets, fam: self.state["router"] and self.state["ipv4" if fam == "4" else "ipv6"]
        mod.dns_works = lambda server, domain: self.state["router"] and self.state["dns"]
        mod.traceroute = lambda target, fam: (
            f"traceroute to {target} ({target}), 8 hops max\n 1  192.168.178.1  0.5 ms\n 2  *\n 3  *"
            if not self.state["ipv4" if fam == "4" else "ipv6"]
            else f"traceroute to {target}\n 1  192.168.178.1  0.5 ms\n 2  10.20.30.1  8.1 ms\n 3  84.116.1.1  9.0 ms"
        )
        mod.hc_ping = self.hc_ping

    def hc_ping(self, url, body=None):
        ok = self.state["router"] and self.state["ipv4"] and self.state["dns"]
        self.hc_calls.append((self.t, body is not None, ok))
        return ok

    def patch_fritz(self, monitor):
        world = self

        def snapshot():
            if not world.state["router"]:
                return {"time": world.t.isoformat(), "error": "FRITZ!Box not reachable (ConnectionError)"}
            return {
                "time": world.t.isoformat(),
                "device_uptime": int((world.t - world.router_boot).total_seconds()),
                "connection_status": "Connected" if world.router_connected else "Disconnected",
                "connection_uptime": int((world.t - world.conn_since).total_seconds()),
                "link": "Up",
            }

        def events():
            if not world.state["router"]:
                raise OSError("unreachable")
            return list(reversed(world.events))  # newest first, like the box

        def reboot():
            world.reboots.append(world.t)
            world.simulate_restart()

        monitor.fritz.snapshot = snapshot
        monitor.fritz.events = events
        monitor.fritz.reboot = reboot
        monitor.web = FakeWeb(world)
        monitor.make_web = lambda: FakeWeb(world)

        def start_thread(target):
            # run the background job when the simulated time says it is finished
            if world.support_seconds is not None:
                world.schedule.append((world.t + timedelta(seconds=world.support_seconds), target))

        monitor.start_thread = start_thread

    def run(self, monitor, seconds):
        for _ in range(int(seconds // 10)):
            monitor.tick()
            self.t += timedelta(seconds=10)
            self.m += 10
            for item in [i for i in self.schedule if i[0] <= self.t]:
                self.schedule.remove(item)
                item[1]()

    def event(self, text):
        self.events.append((self.t, f"{self.t:%d.%m.%y %H:%M:%S} {text}"))

    def simulate_restart(self, down_for=150, internet_after=60):
        """Router off now, back after down_for seconds, internet internet_after seconds later."""
        begin = self.t

        def off():
            self.state["router"] = False
            self.events = []  # a restart wipes the router's own log

        def on():
            self.state["router"] = True
            self.router_boot = self.t
            self.conn_since = self.t + timedelta(seconds=internet_after)
            self.event("FRITZ!Box started")

        def online():
            self.state.update(ipv4=True, ipv6=True, dns=True)
            self.router_connected = True

        self.schedule += [
            (begin, off),
            (begin + timedelta(seconds=down_for), on),
            (begin + timedelta(seconds=down_for + internet_after), online),
        ]


class FakeWeb:
    """The web interface part: cable channels and support data."""

    def __init__(self, world):
        self.world = world

    def docsis(self):
        w = self.world
        if not w.state["router"]:
            raise OSError("unreachable")
        up = int((w.t - w.router_boot).total_seconds())
        ds30 = [{"id": i, "freq": str(570 + 8 * i), "pwr": 6.0 + i / 10, "mse": -40.4, "corr": up // 60 + i,
                 "unc": w.unc if i == 5 else 0, "mod": "256QAM"} for i in range(1, 9)]
        ds31 = [{"id": 33, "freq": "134 - 325", "pwr": 5.4, "mer": 42.0, "mod": "4096QAM"}]
        us30 = [{"id": i, "freq": str(30 + 7 * i), "pwr": 44.6, "mod": "64QAM"} for i in range(1, 5)]
        us31 = [{"id": 5, "freq": "48.025 - 64.825", "pwr": 36.5, "mod": "256QAM"}]
        return {"ds30": ds30, "ds31": ds31, "us30": us30, "us31": us31}

    def support_data(self, path):
        self.world.support_calls.append(self.world.t)
        path.parent.mkdir(parents=True, exist_ok=True)
        import gzip
        with gzip.open(path, "wb") as handle:
            handle.write(b"##### BEGIN SECTION Support_Data\nfake\n")
        return 4_000_000

    def logout(self):
        pass


def scenario(name, setup, env=None):
    data_dir = Path(tempfile.mkdtemp())
    mod = load(data_dir)
    for key in ("AUTO_REBOOT_AFTER", "AUTO_REBOOT_MAX_PER_DAY", "AUTO_REBOOT_MIN_UPTIME",
                "DOCSIS_INTERVAL", "SUPPORT_DATA_AFTER", "SUPPORT_DATA_KEEP"):
        os.environ.pop(key, None)
    os.environ.update(env or {})
    start = datetime(2026, 12, 17, 12, 30, tzinfo=TZ)
    world = World(mod, start)
    cfg = mod.Config()
    monitor = mod.Monitor(cfg)
    world.patch_fritz(monitor)
    setup(world, monitor)
    records = []
    path = data_dir / "incidents.jsonl"
    if path.exists():
        records = [json.loads(l) for l in path.read_text().splitlines()]
    print(f"\n===== {name}: {len(records)} incident(s) =====")
    for r in records:
        print(f"  {r['start']} -> {r['end']}  {r['duration_s']} s  verdict: {r['verdict']}")
    return mod, world, monitor, records, data_dir


def provider_outage(world, monitor):
    world.run(monitor, 300)  # healthy 5 min
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 1200)  # 20 min down
    world.events.append((world.t - timedelta(seconds=300), "17.12.26 12:49:19 Network device: PC-192-168-178-20, MAC: 02:00:00:00:00:01 connected to the FRITZ!Box."))
    world.events.append((world.t - timedelta(seconds=17), "17.12.26 12:54:43 DNS disruption detected; name resolution will now take place via public DNS servers."))
    world.state.update(ipv4=True, ipv6=True, dns=True)
    world.run(monitor, 300)


def dslite_outage(world, monitor):
    world.run(monitor, 120)
    world.state.update(ipv4=False, dns=False)
    world.run(monitor, 600)
    world.state.update(ipv4=True, dns=True)
    world.run(monitor, 120)


def router_reboot(world, monitor):
    world.run(monitor, 120)
    world.state.update(router=False, ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 200)
    world.router_boot = world.t
    world.events.append((world.t + timedelta(seconds=5), "17.12.26 12:35:25 FRITZ!Box started"))
    world.run(monitor, 30)
    world.state.update(router=True)
    world.run(monitor, 60)
    world.conn_since = world.t
    world.events.append((world.t, "17.12.26 12:37:05 Internet connection established successfully. IPv4 is used over DS-Lite."))
    world.state.update(ipv4=True, ipv6=True, dns=True)
    world.run(monitor, 120)


def line_drop(world, monitor):
    world.run(monitor, 120)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.router_connected = False
    world.run(monitor, 180)
    world.router_connected = True
    world.conn_since = world.t
    world.state.update(ipv4=True, ipv6=True, dns=True)
    world.run(monitor, 120)


def dns_only(world, monitor):
    world.run(monitor, 120)
    world.state.update(dns=False)
    world.run(monitor, 240)
    world.state.update(dns=True)
    world.run(monitor, 120)


def short_blip(world, monitor):
    world.run(monitor, 120)
    world.state.update(ipv4=False)
    world.run(monitor, 20)
    world.state.update(ipv4=True)
    world.run(monitor, 120)


def flapping(world, monitor):
    world.run(monitor, 120)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 120)
    world.state.update(ipv4=True, ipv6=True, dns=True)
    world.run(monitor, 10)  # back for one round only
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 240)
    world.state.update(ipv4=True, ipv6=True, dns=True)
    world.run(monitor, 120)


def manual_restart(world, monitor):
    """Like 17 Dec: provider-side outage, ended 25 min in by a manual router restart."""
    world.run(monitor, 300)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 600)
    world.event("DS-Lite internet connection failed: Reason for error: 2, AFTR aftr.example.net cannot be resolved")
    world.run(monitor, 900)  # the 10-minute archive run saves that event
    world.simulate_restart()
    world.run(monitor, 400)


def auto_restart(world, monitor):
    world.run(monitor, 300)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.event("DS-Lite internet connection failed: Reason for error: 2")
    world.run(monitor, 3600)  # would have lasted an hour without the restart


def line_down_no_restart(world, monitor):
    world.run(monitor, 120)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.router_connected = False
    world.run(monitor, 1500)
    world.router_connected = True
    world.conn_since = world.t
    world.state.update(ipv4=True, ipv6=True, dns=True)
    world.run(monitor, 120)


def daily_limit(world, monitor):
    world.run(monitor, 300)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 1200)  # restarted after 15 min, back soon after
    world.run(monitor, 3000)  # 50 min fine, so the router uptime rule doesn't apply
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 1500)
    world.state.update(ipv4=True, ipv6=True, dns=True)
    world.run(monitor, 120)


def outage_with_extras(world, monitor):
    world.run(monitor, 310)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.event("DNS disruption detected; name resolution will now take place via public DNS servers.")
    world.run(monitor, 3600)


def outage_with_cable_errors(world, monitor):
    world.run(monitor, 310)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 400)
    world.unc = 57
    world.run(monitor, 500)
    world.state.update(ipv4=True, ipv6=True, dns=True)
    world.run(monitor, 300)


def run_extras_scenarios():
    extras = {"AUTO_REBOOT_AFTER": "8", "SUPPORT_DATA_AFTER": "5", "DOCSIS_INTERVAL": "300"}
    _, world, _, recs, d = scenario("support data and cable counters", outage_with_extras, extras)
    start = datetime.fromisoformat(recs[0]["start"])
    assert len(recs) == 1 and len(world.reboots) == 1, (recs, world.reboots)
    support_at = (datetime.fromisoformat(recs[0]["support_data"]["started"]) - start).total_seconds()
    reboot_at = (world.reboots[0] - start).total_seconds()
    assert 300 <= support_at <= 320, support_at
    assert world.support_calls[0] < world.reboots[0]  # finished before the restart
    assert 480 <= reboot_at <= 540, reboot_at
    assert recs[0]["support_data"]["size"] == 4_000_000 and not recs[0]["support_data"]["error"], recs[0]["support_data"]
    assert Path(recs[0]["support_data"]["path"]).exists()
    docsis = recs[0]["docsis"]
    assert all(docsis[k] for k in ("docsis_before", "docsis_start", "docsis_before_reboot", "docsis_end")), docsis
    assert datetime.fromisoformat(docsis["docsis_before"]["time"]) < start
    report = (d / "incidents.log").read_text()
    flat = " ".join(report.split())  # the report wraps long lines
    for text in ("Support data saved at", "Cable signal (DOCSIS", "the cable signal looked clean",
                 "Just before the automatic restart", "counters were reset in between (router restart)"):
        assert text in flat, text
    logged = (d / "docsis.jsonl").read_text().splitlines()
    assert len(logged) >= 8, len(logged)
    print(f"  support data {support_at:.0f} s in, restart {reboot_at:.0f} s in, {len(logged)} cable readings logged")
    print("\n--- report with support data and cable counters ---")
    print(report.split("=" * 78)[0])

    late = {"AUTO_REBOOT_AFTER": "8", "SUPPORT_DATA_AFTER": "10", "DOCSIS_INTERVAL": "300"}

    def slow(world, monitor):
        world.support_seconds = 90
        outage_with_extras(world, monitor)

    _, world, _, recs, d = scenario("support data due after the restart time", slow, late)
    start = datetime.fromisoformat(recs[0]["start"])
    support_at = (datetime.fromisoformat(recs[0]["support_data"]["started"]) - start).total_seconds()
    reboot_at = (world.reboots[0] - start).total_seconds()
    assert 480 <= support_at <= 500, support_at  # started when the restart was due
    assert support_at + 90 <= reboot_at <= support_at + 90 + 70, (support_at, reboot_at)  # restart waited
    print(f"  support data {support_at:.0f} s in (took 90 s), restart {reboot_at:.0f} s in")

    def stuck(world, monitor):
        world.support_seconds = None
        outage_with_extras(world, monitor)

    _, world, _, recs, d = scenario("support data never finishes", stuck, extras)
    start = datetime.fromisoformat(recs[0]["start"])
    reboot_at = (world.reboots[0] - start).total_seconds()
    assert 600 <= reboot_at <= 680, reboot_at  # waited 5 minutes at most
    assert "Support data still being saved when the outage ended" in (d / "incidents.log").read_text()
    print(f"  restart went ahead {reboot_at:.0f} s in")

    _, world, _, recs, d = scenario("cable errors during the outage", outage_with_cable_errors, {"DOCSIS_INTERVAL": "300"})
    report = " ".join((d / "incidents.log").read_text().split())
    assert "+57 uncorrectable (on channel 5)" in report, report
    assert "the cable signal itself was disturbed" in report
    assert not world.reboots and not world.support_calls


def restart_before_support_data(world, monitor):
    """Like 20 Dec 22:35: the router restarts 4 minutes into the outage, before support data is due."""
    world.run(monitor, 310)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 240)
    world.simulate_restart(down_for=90, internet_after=120)  # internet back 3.5 min later
    world.run(monitor, 900)


def run_fixes_scenarios():
    extras = {"AUTO_REBOOT_AFTER": "8", "SUPPORT_DATA_AFTER": "5", "DOCSIS_INTERVAL": "300"}
    mod, world, monitor, recs, d = scenario("router restarted before support data was due",
                                            restart_before_support_data, extras)
    assert len(recs) == 1 and not world.support_calls and not world.reboots, (world.support_calls, world.reboots)
    assert recs[0]["support_skipped"] == "the router restarted before it was due"
    assert "Support data not saved: the router restarted before it was due" in (d / "incidents.log").read_text()

    # An empty channel table (cable still synchronizing after a restart) must not switch logging off.
    class Syncing(FakeWeb):
        def docsis(self):
            raise mod.WebError("the cable channel table is empty (cable not synchronized yet)")

    monitor.web = Syncing(world)
    assert monitor.read_docsis("test") is None and monitor.docsis_off is None
    monitor.web = FakeWeb(world)
    assert monitor.read_docsis("test") is not None
    try:
        mod.parse_docsis({"data": {"channelDs": {"docsis30": [], "docsis31": []}, "channelUs": {}}})
        raise AssertionError("expected WebError")
    except mod.WebError:
        pass

    # A reading from long before the outage isn't shown as "the last reading before it".
    monitor.docsis_recent = [{"time": (world.t - timedelta(hours=2)).isoformat(), "why": "periodic",
                              "sample": FakeWeb(world).docsis()}]
    monitor.incident = None
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 60)
    assert monitor.incident is not None and monitor.incident["docsis_before"] is None

    # The monitor's own logins stay out of the email.
    pattern = mod.DEFAULTS["REPORT_HIDE_EVENTS"]
    for line in ("Login of user outagemon to the FRITZ!Box user interface from the IP address 192.168.178.99.",
                 "App belonging to user outagemon logging in from IP address 192.168.178.99.",
                 "Anmeldung der Benutzerin outagemon an der FRITZ!Box-Benutzeroberfläche von IP-Adresse 192.168.178.99."):
        assert re.search(pattern, line, re.I), line
    for line in ("DNS disruption detected; name resolution will now take place via public DNS servers.",
                 "Internet connection established successfully. IPv4 is used over DS-Lite."):
        assert not re.search(pattern, line, re.I), line
    sample = FakeWeb(world).docsis()
    assert "?" not in mod.describe_docsis(sample), mod.describe_docsis(sample)
    print("  restart before support data, empty channel table, stale reading, hidden logins: ok")


def quick_power_cut(world, monitor):
    """Like 28 Dec: stuck connection, and the router's power is cut about 40 seconds in."""
    world.run(monitor, 300)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 40)
    world.simulate_restart(down_for=90, internet_after=60)
    world.run(monitor, 400)


def fast_auto_restart(world, monitor):
    world.run(monitor, 2000)
    world.state.update(ipv4=False, ipv6=False, dns=False)
    world.run(monitor, 1200)


def run_restart_scenarios():
    _, world, _, recs, d = scenario("manual restart during a provider outage", manual_restart)
    assert len(recs) == 1, recs
    assert recs[0]["verdict"] == "Connection stuck beyond your router, fixed by router restart", recs[0]["verdict"]
    assert any("DS-Lite internet connection failed" in e for e in recs[0]["events"]), recs[0]["events"]
    assert any("FRITZ!Box started" in e for e in recs[0]["events"]), recs[0]["events"]
    assert not world.reboots
    print("  " + recs[0]["explanation"])

    _, world, _, recs, d = scenario("power cut 40 s into a stuck outage", quick_power_cut)
    assert len(recs) == 1 and recs[0]["verdict"] == "Connection stuck beyond your router, fixed by router restart", recs[0]["verdict"]

    _, world, _, recs, d = scenario("automatic restart after 2 minutes", fast_auto_restart,
                                    {"AUTO_REBOOT_AFTER": "2", "AUTO_REBOOT_MIN_UPTIME": "5"})
    after = (world.reboots[0] - datetime.fromisoformat(recs[0]["start"])).total_seconds()
    assert len(world.reboots) == 1 and 120 <= after <= 180, (world.reboots, after)
    print(f"  restarted {after:.0f} s into the outage")

    auto = {"AUTO_REBOOT_AFTER": "15"}
    _, world, _, recs, d = scenario("automatic restart", auto_restart, auto)
    assert len(world.reboots) == 1, world.reboots
    after = (world.reboots[0] - datetime.fromisoformat(recs[0]["start"])).total_seconds()
    assert 900 <= after <= 960, after
    assert recs[0]["auto_reboot_at"] and recs[0]["verdict"].endswith("fixed by router restart"), recs[0]
    assert any("DS-Lite internet connection failed" in e for e in recs[0]["events"]), recs[0]["events"]
    report = (d / "incidents.log").read_text()
    assert "Restarted automatically at" in report and "restarted automatically at" in report
    print(f"  restarted {after:.0f} s into the outage, which lasted {recs[0]['duration_s']} s")
    print("\n--- report with automatic restart ---")
    print(report.split("=" * 78)[0])

    _, world, _, recs, d = scenario("line down: no restart", line_down_no_restart, auto)
    assert not world.reboots
    assert recs[0]["verdict"] == "Internet connection dropped (line or provider)", recs[0]["verdict"]
    assert "Not restarted automatically: the router itself reports" in (d / "incidents.log").read_text()

    _, world, _, recs, d = scenario("daily limit", daily_limit, {**auto, "AUTO_REBOOT_MAX_PER_DAY": "1"})
    assert len(world.reboots) == 1 and len(recs) == 2, (world.reboots, recs)
    assert recs[1]["verdict"] == "Provider network beyond your router", recs[1]["verdict"]
    assert "already 1 automatic restart(s) in the last 24 hours" in (d / "incidents.log").read_text()


if __name__ == "__main__":
    mod, world, monitor, recs, data_dir = scenario("provider outage", provider_outage)
    assert len(recs) == 1 and recs[0]["verdict"] == "Provider network beyond your router", recs
    print("\n--- report as sent to healthchecks ---")
    print((data_dir / "incidents.log").read_text().split("=" * 78)[0])
    # heartbeat behaviour: no pings during the outage, first ping afterwards carries the report
    start = datetime(2026, 12, 17, 12, 35, tzinfo=TZ)
    during = [c for c in world.hc_calls if start + timedelta(seconds=40) <= c[0] <= start + timedelta(minutes=20)]
    assert not during, f"pinged during the outage: {during}"
    body_calls = [c for c in world.hc_calls if c[1]]
    assert len(body_calls) == 1 and body_calls[0][2], body_calls
    after = [c for c in world.hc_calls if c[0] > body_calls[0][0]]
    gaps = [(b[0] - a[0]).total_seconds() for a, b in zip(after, after[1:])]
    assert all(g == 60 for g in gaps), gaps
    print("heartbeat checks passed:", len(world.hc_calls), "pings, report ping at", body_calls[0][0].time())

    _, _, _, recs, _ = scenario("DS-Lite gateway", dslite_outage)
    assert len(recs) == 1 and recs[0]["verdict"] == "Provider's DS-Lite gateway (IPv4 only)", recs

    _, _, _, recs, d = scenario("router reboot", router_reboot)
    assert len(recs) == 1 and recs[0]["verdict"] == "FRITZ!Box restarted", recs
    print("  events in report:", recs[0]["events"])
    assert any("FRITZ!Box started" in e for e in recs[0]["events"])
    archived = (d / "fritzbox-events.log").read_text().splitlines()
    print("  archive:", archived)

    _, _, _, recs, _ = scenario("line drop / reconnect", line_drop)
    assert len(recs) == 1 and recs[0]["verdict"] == "Internet connection dropped (line or provider)", recs

    _, _, _, recs, _ = scenario("DNS only", dns_only)
    assert len(recs) == 1 and recs[0]["verdict"] == "DNS only", recs

    _, _, _, recs, _ = scenario("20 s blip", short_blip)
    assert len(recs) == 0, recs

    _, _, _, recs, _ = scenario("flapping (back for 10 s)", flapping)
    assert len(recs) == 1, recs
    print("  intervals:", recs[0]["intervals"]["ipv4"])

    run_restart_scenarios()
    run_extras_scenarios()
    run_fixes_scenarios()

    # summary command on the last scenario's data
    print("\n--- summary ---")
    mod.now = lambda: datetime(2026, 12, 17, 13, 30, tzinfo=TZ)
    mod.run_summary(mod.Config(), 30)
    print("\nALL SCENARIOS PASSED")
