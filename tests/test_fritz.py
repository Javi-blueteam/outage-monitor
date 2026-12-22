"""FRITZ!Box parsing with a fake router (needs: pip install fritzconnection).

Run:  python3 tests/test_fritz.py
"""
import importlib.util, os, sys
from pathlib import Path
os.environ.update(OUTAGE_MONITOR_CONFIG="/nonexistent", FRITZ_USER="u", FRITZ_PASSWORD="p", DATA_DIR="/tmp/omtest")
MODULE = sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parent.parent / "outage_monitor.py")
spec = importlib.util.spec_from_file_location("om", MODULE); om = importlib.util.module_from_spec(spec); spec.loader.exec_module(om)
from fritzconnection.core.exceptions import FritzServiceError
import fritzconnection.lib.fritzstatus as fs
import xml.etree.ElementTree as ET

class FakeFC:
    address = "https://192.168.178.1"; port = 49443; session = None
    def call_action(self, service, action):
        if service in ("WANIPConnection1", "WANCommonInterfaceConfig1"):
            raise FritzServiceError(f'unknown service: "{service}"')
        table = {("DeviceInfo1","GetInfo"): {"NewUpTime": 4000},
                 ("WANIPConn1","GetStatusInfo"): {"NewConnectionStatus": "Connected", "NewUptime": 1234, "NewLastConnectionError": "ERROR_NONE"},
                 ("WANCommonIFC1","GetCommonLinkProperties"): {"NewPhysicalLinkStatus": "Up"},
                 ("DeviceInfo1","X_AVM-DE_GetDeviceLogPath"): {"NewDeviceLogPath": "/devicelog.lua?sid=x"}}
        return table[(service, action)]

xml = """<DeviceLog><Event><id>1</id><group>net</group><date>17.12.26</date><time>12:59:43</time><msg>DNS disruption detected.</msg></Event>
<Event><id>2</id><group>sys</group><date>17.12.26</date><time>12:42:29</time><msg>Login to the FRITZ!Box user interface</msg></Event></DeviceLog>"""
fs.get_xml_root = lambda url, session=None: ET.fromstring(xml)

cfg = om.Config(); f = om.Fritz(cfg); f._fc = FakeFC()
print("snapshot:", f.snapshot())
print("describe:", om.describe_snapshot(f.snapshot()))
print("events:", f.events())

# dig output parsing
class R:  # fake CompletedProcess
    def __init__(s, rc, out): s.returncode, s.stdout, s.stderr = rc, out, ""
om.run_cmd = lambda cmd, timeout, stdin=None: R(0, ";; Got answer:\n;; ->>HEADER<<- opcode: QUERY, status: NXDOMAIN, id: 4242\n")
print("dns NXDOMAIN ok:", om.dns_works("192.168.178.1", "example.com"))
om.run_cmd = lambda cmd, timeout, stdin=None: R(0, ";; ->>HEADER<<- opcode: QUERY, status: SERVFAIL, id: 1\n")
print("dns SERVFAIL ok:", om.dns_works("192.168.178.1", "example.com"))
om.run_cmd = lambda cmd, timeout, stdin=None: R(9, ";; connection timed out; no servers could be reached\n")
print("dns timeout ok:", om.dns_works("192.168.178.1", "example.com"))
t6 = "traceroute to 2606:4700:4700::1111 (2606:4700:4700::1111), 8 hops max, 80 byte packets\n 1  2001:db8:1::1  0.6 ms\n 2  2001:db8:2::5  9.1 ms\n 3  *\n"
print("last hop v6:", om.last_answering_hop(t6))

# ---------------------------------------------------------------------------
# web interface: login, cable counters, support data (fake HTTP session)
# ---------------------------------------------------------------------------
import json, tempfile, gzip

# Examples from AVM's technical note on session IDs
W = om.FritzWeb
assert W.challenge_response("1234567z", "äbc") == "1234567z-9e224a41eeefa284df7bb0f26c2913e2"
assert W.challenge_response("2$10000$5A1711$2000$5A1722", "1example!") == \
    "5A1722$1798a1672bca7c6463d6b245f82b53703b0f50813401b03e4045a5861e689adb"
print("login hashes match AVM's examples")

DOCINFO = {"pid": "docInfo", "data": {
    "channelDs": {
        "docsis30": [{"powerLevel": "5.4", "nonCorrErrors": 0, "modulation": "256QAM", "corrErrors": 22,
                      "latency": 0.32, "mse": "-40.9", "channelID": 5, "frequency": "586.000"},
                     {"powerLevel": "9.0", "nonCorrErrors": 3, "modulation": "256QAM", "corrErrors": 0,
                      "latency": 0.32, "mse": "-40.4", "channelID": 24, "frequency": "746.000"}],
        "docsis31": [{"powerLevel": "5.4", "modulation": "4096QAM", "channelID": 33, "plc": "264",
                      "mer": "42", "frequency": "134 - 325", "fft": "4K"}]},
    "channelUs": {
        "docsis30": [{"powerLevel": "44.6", "modulation": "64QAM", "multiplex": "ATDMA", "channelID": 3, "frequency": "44.6"}],
        "docsis31": [{"powerLevel": "36.5", "modulation": "256QAM", "channelID": 5, "frequency": "48.025 - 64.825"}]}}}
SID = "1234567890abcdef"
CHALLENGE = "2$10000$5A1711$2000$5A1722"

class Resp:
    def __init__(self, text="", status=200, content=b""):
        self.text, self.status_code, self._content = text, status, content or text.encode()
    def json(self): return json.loads(self.text)
    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._content), 1000):
            yield self._content[i:i + 1000]

class FakeSession:
    def __init__(self, support=b"##### TITLE Version 8.54\n##### BEGIN SECTION Support_Data\n" + b"x" * 9000):
        self.logins = 0; self.valid = set(); self.support = support; self.calls = []
    def get(self, url, timeout=None):
        self.calls.append(("GET", url))
        if "logout=1" in url:
            self.valid.discard(url.rsplit("sid=", 1)[1]); return Resp("<SessionInfo><SID>0000000000000000</SID></SessionInfo>")
        return Resp(f"<SessionInfo><SID>0000000000000000</SID><Challenge>{CHALLENGE}</Challenge><BlockTime>0</BlockTime></SessionInfo>")
    def post(self, url, data=None, files=None, stream=False, timeout=None):
        self.calls.append(("POST", url))
        if url.endswith("/login_sid.lua?version=2"):
            ok = data["username"] == "u" and data["response"] == W.challenge_response(CHALLENGE, "p")
            self.logins += 1
            sid = f"{SID[:-1]}{self.logins}" if ok else "0" * 16
            if ok: self.valid.add(sid)
            return Resp(f"<SessionInfo><SID>{sid}</SID></SessionInfo>")
        if url.endswith("/data.lua"):
            assert data["page"] == "docInfo"
            if data["sid"] not in self.valid:
                return Resp("<!DOCTYPE html><html>login</html>")
            return Resp(json.dumps(DOCINFO))
        if url.endswith("/cgi-bin/firmwarecfg"):
            assert set(files) == {"sid", "SupportData"} and files["SupportData"] == (None, ""), files
            if files["sid"][1] not in self.valid:
                return Resp("<!DOCTYPE html><html>login</html>")
            return Resp(content=self.support)
        raise AssertionError(url)

web = W(cfg); web.session = FakeSession()
assert web.base == "https://192.168.178.1"
sample = web.docsis()
print("docsis:", sample["ds30"][0], "|", om.describe_docsis(sample))
assert sample["ds30"][0] == {"id": 5, "freq": "586.000", "pwr": 5.4, "mse": -40.9, "corr": 22, "unc": 0, "mod": "256QAM"}
assert sample["ds31"][0]["mer"] == 42.0 and sample["us31"][0]["pwr"] == 36.5
web.docsis(); assert web.session.logins == 1, "session reused"
web.session.valid.clear(); web.docsis(); assert web.session.logins == 2, "expired session renewed"

later = json.loads(json.dumps(sample)); later["ds30"][1]["unc"] = 10; later["ds30"][0]["corr"] = 30
print("change:", om.describe_change(om.docsis_change(sample, later)))
assert om.docsis_change(sample, later) == {"corr": 8, "unc": 7, "unc_channels": [24], "lost": [], "new": []}
assert om.docsis_change(later, sample) == {"reset": True}
fewer = json.loads(json.dumps(sample)); fewer["ds30"].pop(0)
assert om.docsis_change(sample, fewer)["lost"] == ["3.0/5"]

try:
    om.parse_docsis({"data": {"wlan": []}}); raise SystemExit("expected ValueError")
except ValueError as error:
    print("non-cable box:", error)

folder = Path(tempfile.mkdtemp()) / "supportdata"
path = folder / "support-1.txt.gz"
web = W(cfg); web.session = FakeSession()  # the monitor uses a separate session for this
size = web.support_data(path)
assert size == len(web.session.support) and gzip.open(path).read() == web.session.support
assert oct(path.stat().st_mode & 0o777) == "0o600" and oct(folder.stat().st_mode & 0o777) == "0o700"
assert not web.session.valid and web.sid is None, "logged out afterwards"
print("support data:", size, "bytes ->", path.stat().st_size, "bytes gzipped")

web2 = W(cfg); web2.session = FakeSession(support=b"<!DOCTYPE html><html><body>Anmeldung</body></html>")
try:
    web2.support_data(folder / "support-2.txt.gz"); raise SystemExit("expected WebError")
except om.WebError as error:
    print("html instead of data:", error)
assert not (folder / "support-2.txt.gz").exists() and not list(folder.glob("*.part"))

for i in range(5):
    (folder / f"support-2026121{i}-000000.txt.gz").write_bytes(b"")
om.prune_support_data(folder, 3)
assert len(list(folder.glob("support-*.txt.gz"))) == 3

os.environ["FRITZ_PASSWORD"] = "wrong"; bad = W(om.Config()); bad.session = FakeSession()
for attempt in (1, 2):
    try:
        bad.docsis(); raise SystemExit("expected WebError")
    except om.WebError as error:
        print(f"wrong password, try {attempt}:", error)
assert bad.session.logins == 1, "no second login attempt right after a rejected one"
print("WEB TESTS PASSED")

# commands against the fake router
os.environ["FRITZ_PASSWORD"] = "p"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["SUPPORT_DATA_AFTER"] = "5"; os.environ["AUTO_REBOOT_AFTER"] = "8"
cfg = om.Config()
shared = FakeSession()
W._session = lambda self: shared
log = Path(cfg.data_dir) / "docsis.jsonl"
for minute, unc in ((0, 3), (5, 3), (10, 9)):
    s2 = json.loads(json.dumps(sample)); s2["ds30"][1]["unc"] = unc
    with log.open("a") as h:
        h.write(json.dumps({"time": f"2026-12-20T10:{minute:02d}:00+01:00", "why": "periodic", "sample": s2}) + "\n")
print("\n$ outage-monitor docsis 2"); assert om.run_docsis(cfg, 2) == 0
print("\n$ outage-monitor check (web part)"); om.check_web(cfg)
print("\n$ outage-monitor supportdata"); assert om.run_supportdata(cfg) == 0
print("COMMAND TESTS PASSED")
