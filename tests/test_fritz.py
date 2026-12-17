"""FRITZ!Box parsing with a fake router (needs: pip install fritzconnection).

Run:  python3 tests/test_fritz.py
"""
import importlib.util, os, sys
from pathlib import Path
from zoneinfo import ZoneInfo
os.environ.update(OUTAGE_MONITOR_CONFIG="/nonexistent", FRITZ_USER="u", FRITZ_PASSWORD="p", DATA_DIR="/tmp/omtest")
MODULE = sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parent.parent / "outage_monitor.py")
spec = importlib.util.spec_from_file_location("om", MODULE); om = importlib.util.module_from_spec(spec); spec.loader.exec_module(om)
from fritzconnection.core.exceptions import FritzServiceError
from fritzconnection.core.utils import get_xml_root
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
