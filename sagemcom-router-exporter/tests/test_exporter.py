import hashlib
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

# The module reads its settings at import: start from a clean environment.
for _name in ("CONFIG_FILE", "ROUTER_URL", "COLLECT", "HOST_NAMES", "CREDENTIALS_FILE", "DATA_DIR",
              "ROUTER_USER", "ROUTER_PASSWORD"):
    os.environ.pop(_name, None)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sagemcom_router_exporter as rx  # noqa: E402

with open(os.path.join(os.path.dirname(__file__), "sample_router.json"), encoding="utf-8") as fh:
    SAMPLE = json.load(fh)


def value(text, metric, **labels):
    """Value of the series `metric` that has all `labels` (other labels are ignored)."""
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        series, _, number = line.rpartition(" ")
        name, _, lab = series.partition("{")
        if name == metric and all(f'{k}="{v}"' in lab for k, v in labels.items()):
            return float(number)
    raise AssertionError(f"{metric} {labels} not found in:\n{text}")


def h(s):
    return hashlib.sha512(s.encode()).hexdigest()


class FakeResponse:
    def __init__(self, body):
        self.body = body.encode() if isinstance(body, str) else body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class BuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, new in (("DATA_DIR", tmp.name), ("HOST_NAMES", {}), ("COLLECT", list(rx.SECTIONS))):
            p = mock.patch.object(rx, name, new)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(rx, "HOSTS_SEEN", rx.HostRegistry())  # state in the empty DATA_DIR
        p.start()
        self.addCleanup(p.stop)

    def test_metrics_from_sample(self):
        text = rx.build(SAMPLE).render()
        self.assertEqual(value(text, "router_info", model="TestBox", firmware="1.0.0"), 1)
        self.assertEqual(value(text, "router_memory_total_bytes"), 1024 * 1024)
        self.assertEqual(value(text, "router_load_average", period="5m"), 2.0)
        # Wi-Fi client: band and SSID come from the radio and SSID tables; only active entries count.
        lab = {"mac": "02:00:00:00:00:02", "name": "laptop", "band": "5GHz", "ssid": "HomeWiFi"}
        self.assertEqual(value(text, "router_wifi_client_signal_dbm", **lab), -60)
        self.assertEqual(value(text, "router_wifi_client_downlink_rate_mbps", **lab), 866)
        self.assertEqual(value(text, "router_wifi_clients", band="5GHz", ssid="HomeWiFi"), 1)
        self.assertNotIn("02:00:00:00:00:03", text)
        # A host whose router name is just its MAC is named by IP.
        self.assertEqual(value(text, "router_host_active", mac="02:00:00:00:00:01", name="192.168.1.10"), 1)
        self.assertEqual(value(text, "router_wifi_steering_excluded", mac="02:00:00:00:00:02", name="laptop"), 1)
        # WAN, optical module (thousandths of dBm), LAN ports (PHY6 = unused WAN port is skipped).
        self.assertEqual(value(text, "router_wan_info", ipv4="203.0.113.7", type="PPPoE", status="CONNECTED"), 1)
        self.assertEqual(value(text, "router_wan_ppp_connected"), 1)
        self.assertEqual(value(text, "router_pon_operational"), 1)
        self.assertEqual(value(text, "router_optical_rx_power_dbm", interface="OPTICAL0"), -18.5)
        self.assertEqual(value(text, "router_optical_voltage_volts", interface="OPTICAL0"), 3.3)
        self.assertEqual(value(text, "router_lan_port_hosts", port="PHY1"), 1)
        self.assertEqual(value(text, "router_lan_port_speed_mbps", port="PHY2"), 0)
        self.assertNotIn('port="PHY6"', text)
        # Neighbors: duplicate BSSID keeps the strongest; 5 GHz channel 40 is inside our 36-48.
        self.assertEqual(value(text, "router_wifi_neighbor_signal_dbm", bssid="02:aa:00:00:00:01", overlaps="yes"), -62)
        self.assertEqual(value(text, "router_wifi_neighbors_overlapping", band="5GHz"), 1)
        self.assertEqual(value(text, "router_wifi_neighbors_overlapping", band="2.4GHz"), 0)
        self.assertEqual(value(text, "router_wifi_neighbors", band="5GHz", channel="40"), 1)

    def test_host_names_override(self):
        with mock.patch.object(rx, "HOST_NAMES", {"192.168.1.10": "nas"}):
            text = rx.build(SAMPLE).render()
        self.assertEqual(value(text, "router_host_active", mac="02:00:00:00:00:01", name="nas"), 1)

    def test_disabled_sections_are_not_exported(self):
        with mock.patch.object(rx, "COLLECT", ["wifi_clients"]):
            text = rx.build({k: SAMPLE[k] for k in rx.SECTIONS["wifi_clients"]}).render()
        self.assertIn("router_wifi_client_signal_dbm", text)
        self.assertNotIn("router_wifi_radio_channel", text)
        self.assertNotIn("router_wifi_neighbor", text)
        self.assertEqual(value(text, "router_poll_section_enabled", section="wifi_clients"), 1)

    def test_first_seen_after_baseline(self):
        rx.build(SAMPLE)  # first run: everything present is the baseline
        later = json.loads(json.dumps(SAMPLE))
        later["Device/Hosts/Hosts"].append({"PhysAddress": "02:00:00:00:00:09", "IPAddress": "192.168.1.99",
                                            "Active": True, "InterfaceType": "Ethernet"})
        text = rx.build(later).render()
        self.assertGreater(value(text, "router_host_first_seen_timestamp_seconds", mac="02:00:00:00:00:09"), 0)
        self.assertNotIn('router_host_first_seen_timestamp_seconds{mac="02:00:00:00:00:01"', text)


class ProtocolTest(unittest.TestCase):
    def test_strip_trailing_commas(self):
        self.assertEqual(rx.parse_json(b'{"a": [1, 2,], "b": "x,}",}'), {"a": [1, 2], "b": "x,}"})

    def test_login_and_digest(self):
        sent = []
        replies = [
            '{"reply": {"error": {"description": "XMO_REQUEST_NO_ERR"}, "actions": [{"callbacks": '
            '[{"parameters": {"id": 7, "nonce": "1234"}}]}]}}',
            # the router's JSON sometimes has trailing commas
            '{"reply": {"error": {"description": "XMO_REQUEST_NO_ERR"}, "actions": [{"error": '
            '{"description": "XMO_NO_ERR"}, "callbacks": [{"parameters": {"value": "OPERATIONAL"}},]}]}}',
        ]

        def urlopen(request, timeout):
            self.assertEqual(request.full_url, "http://router.test/cgi/json-req")
            sent.append(json.loads(urllib.parse.parse_qs(request.data.decode())["req"][0])["request"])
            return FakeResponse(replies[len(sent) - 1])

        session = rx.RouterSession("http://router.test", "admin", "secret")
        with mock.patch("urllib.request.urlopen", urlopen):
            session.login()
            value_ = session.get_many(["Device/Optical/G988/GponState"])
        self.assertEqual(value_, {"Device/Optical/G988/GponState": "OPERATIONAL"})
        self.assertEqual(sent[0]["actions"][0]["method"], "logIn")
        self.assertEqual(sent[1]["session-id"], 7)
        cred = h("admin:1234:" + h("secret"))
        self.assertEqual(sent[1]["auth-key"], h(f"{cred}:1:{sent[1]['cnonce']}:JSON:/cgi/json-req"))
        self.assertNotIn("secret", json.dumps(sent), "the password is never sent")

    def test_router_error_raises(self):
        reply = '{"reply": {"error": {"description": "XMO_AUTHENTICATION_ERR"}, "actions": []}}'
        with mock.patch("urllib.request.urlopen", lambda *a, **k: FakeResponse(reply)):
            with self.assertRaisesRegex(RuntimeError, "XMO_AUTHENTICATION_ERR"):
                rx.RouterSession("http://router.test", "admin", "secret").login()


class SettingsTest(unittest.TestCase):
    def test_credentials_file_is_literal(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False, encoding="utf-8") as f:
            f.write("# comment\nROUTER_USER=admin\nROUTER_PASSWORD=p$a=ss \n")
        self.addCleanup(os.remove, f.name)
        self.assertEqual(rx.read_credentials(f.name), ("admin", "p$a=ss "))

    def test_credentials_from_environment(self):
        with mock.patch.dict(os.environ, {"ROUTER_USER": "admin", "ROUTER_PASSWORD": "pw"}):
            self.assertEqual(rx.read_credentials(), ("admin", "pw"))
        with mock.patch.dict(os.environ, {"ROUTER_USER": "admin", "ROUTER_PASSWORD": ""}):
            with self.assertRaises(RuntimeError):
                rx.read_credentials()

    def test_list_and_name_parsing(self):
        self.assertEqual(rx.as_list("wan, optical,,"), ["wan", "optical"])
        self.assertEqual(rx.as_list(["wan"]), ["wan"])
        self.assertEqual(rx.as_names("192.168.1.10=nas, 192.168.1.20 = laptop"),
                         {"192.168.1.10": "nas", "192.168.1.20": "laptop"})
        self.assertEqual(rx.as_names({"192.168.1.10": "nas"}), {"192.168.1.10": "nas"})


if __name__ == "__main__":
    unittest.main()
