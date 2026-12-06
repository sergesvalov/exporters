import base64
import copy
import hashlib
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

# The module reads its settings at import: start from a clean environment.
for _name in ("CONFIG_FILE", "DECO_HOSTS", "HOST_NAMES", "CREDENTIALS_FILE", "DECO_PASSWORD"):
    os.environ.pop(_name, None)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tplink_deco_exporter as dx  # noqa: E402

with open(os.path.join(os.path.dirname(__file__), "sample_deco.json"), encoding="utf-8") as fh:
    SAMPLE = json.load(fh)

# A small RSA key for the tests: two Mersenne primes (2^89-1, 2^107-1), 196-bit modulus.
P, Q, E = 2 ** 89 - 1, 2 ** 107 - 1, 65537
N = P * Q
D = pow(E, -1, (P - 1) * (Q - 1))
K = (N.bit_length() + 7) // 8


def rsa_decrypt_hex(hex_text):
    out = b""
    for i in range(0, len(hex_text), K * 2):
        block = pow(int(hex_text[i:i + K * 2], 16), D, N).to_bytes(K, "big")
        assert block[:2] == b"\x00\x02", "PKCS#1 v1.5 type 2 padding"
        out += block[block.index(0, 2) + 1:]
    return out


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


class FakeSession:
    """Answers the reads of DecoClient._collect from the sample."""

    def read(self, path, params=None):
        if "device_list" in path:
            return {"device_list": copy.deepcopy(SAMPLE["device_list"])}
        if "performance" in path:
            return SAMPLE["performance"]
        if "wlan" in path:
            return copy.deepcopy(SAMPLE["wlan"])
        if "client_list" in path:
            return {"client_list": copy.deepcopy(SAMPLE["clients"].get(params["device_mac"], []))}
        raise AssertionError(path)


def sample_metrics():
    client = dx.DecoClient(["192.168.1.2"], "pw")
    client.session = FakeSession()
    return dx.build(client._collect()).render()


class CryptoTest(unittest.TestCase):
    def test_aes_fips197_vector(self):
        key = bytes(range(16))
        plain = bytes.fromhex("00112233445566778899aabbccddeeff")
        # CBC with a zero IV on the first block is plain AES (FIPS-197, appendix C.1).
        self.assertEqual(dx.aes_cbc_encrypt(key, bytes(16), plain)[:16].hex(), "69c4e0d86a7b0430d8cdb78070b4c55a")

    def test_aes_round_trip(self):
        key, iv = b"1234567890123456", b"6543210987654321"
        for size in (0, 1, 15, 16, 17, 100):
            data = os.urandom(size)
            encrypted = dx.aes_cbc_encrypt(key, iv, data)
            self.assertEqual(len(encrypted) % 16, 0)
            self.assertEqual(dx.aes_cbc_decrypt(key, iv, encrypted), data)

    def test_rsa_chunks(self):
        data = b"k=1234567890123456&i=6543210987654321&h=" + b"0" * 32 + b"&s=100"
        self.assertEqual(rsa_decrypt_hex(dx.rsa_pkcs1_hex(format(N, "x"), format(E, "x"), data)), data)


class SessionTest(unittest.TestCase):
    def make_session(self, reply_result=None, error_code=0):
        session = dx.DecoSession("192.168.1.2", "secret", scheme="http")
        session.sign_n, session.sign_e, session.seq = format(N, "x"), format(E, "x"), 100
        session.sent = []
        key, iv = session.key.encode(), session.iv.encode()

        def post(url, body):
            form = urllib.parse.parse_qs(body)
            payload = json.loads(dx.aes_cbc_decrypt(key, iv, base64.b64decode(form["data"][0])))
            session.sent.append((url, rsa_decrypt_hex(form["sign"][0]).decode(), form["data"][0], payload))
            reply = {"error_code": error_code, "result": reply_result or {}}
            return {"data": base64.b64encode(dx.aes_cbc_encrypt(key, iv, json.dumps(reply).encode())).decode()}

        session._post = post
        return session

    def test_request_is_encrypted_and_signed(self):
        session = self.make_session({"stok": "abc"})
        result = session.request("/login?form=login", {"operation": "login", "params": {"password": "x"}})
        self.assertEqual(result, {"stok": "abc"})
        url, sign, data, payload = session.sent[0]
        self.assertEqual(url, "http://192.168.1.2/cgi-bin/luci/;stok=/login?form=login")
        self.assertEqual(payload["operation"], "login")
        md5 = hashlib.md5(b"adminsecret").hexdigest()
        self.assertEqual(sign, f"k={session.key}&i={session.iv}&h={md5}&s={100 + len(data)}")

        session.stok = "abc"  # after login the signature drops the AES key and IV
        session.read("/admin/device?form=device_list")
        url, sign, data, _ = session.sent[1]
        self.assertTrue(url.startswith("http://192.168.1.2/cgi-bin/luci/;stok=abc/admin/device"))
        self.assertEqual(sign, f"h={md5}&s={100 + len(data)}")

    def test_login_follows_api_to_other_scheme(self):
        cases = [
            ("http", urllib.error.HTTPError("http://192.168.1.2/x", 307, "Temporary Redirect",
                                            {"Location": "https://192.168.1.2/x"}, None), "https"),
            ("https", urllib.error.URLError(ConnectionRefusedError(111, "refused")), "http"),
        ]
        for scheme, error, expected in cases:
            session = dx.DecoSession("192.168.1.2", "secret", scheme=scheme)
            urls = []

            def post(url, body, error=error):
                urls.append(url)
                if len(urls) == 1:
                    raise error
                raise RuntimeError("stop after the retried keys request")

            session._post = post
            with mock.patch.object(dx, "log"), self.assertRaisesRegex(RuntimeError, "stop after"):
                session.login()
            self.assertEqual(session.scheme, expected)
            self.assertTrue(urls[1].startswith(expected + "://192.168.1.2/"), urls)

    def test_login_other_http_errors_are_not_a_move(self):
        session = dx.DecoSession("192.168.1.2", "secret", scheme="http")

        def post(url, body):
            raise urllib.error.HTTPError(url, 307, "Temporary Redirect", {"Location": "http://192.168.1.2/y"}, None)

        session._post = post
        with self.assertRaises(urllib.error.HTTPError):
            session.login()
        self.assertEqual(session.scheme, "http")

    def test_api_error_raises(self):
        session = self.make_session(error_code=-5002)
        with self.assertRaisesRegex(dx.DecoError, "-5002"):
            session.read("/admin/device?form=device_list")

    def test_read_retried_once_on_timeout(self):
        session = self.make_session({"ok": 1})
        real_post, calls = session._post, []

        def flaky(url, body):
            calls.append(url)
            if len(calls) == 1:
                raise TimeoutError("timed out")
            return real_post(url, body)

        session._post = flaky
        with mock.patch.object(dx, "log"):
            self.assertEqual(session.read("/admin/device?form=device_list"), {"ok": 1})
        self.assertEqual(len(calls), 2)

        session._post = mock.Mock(side_effect=TimeoutError("timed out"))
        with mock.patch.object(dx, "log"), self.assertRaisesRegex(dx.DecoError, "twice"):
            session.read("/admin/device?form=device_list")


class ClientTest(unittest.TestCase):
    def test_master_is_found_among_hosts(self):
        logged_out = []

        class FakeDecoSession(FakeSession):
            def __init__(self, host, password, scheme):
                self.host, self.scheme = host, scheme

            def login(self):
                pass

            def logout(self):
                logged_out.append(self.host)

        with mock.patch.object(dx, "DecoSession", FakeDecoSession):
            client = dx.DecoClient(["192.168.1.3", "192.168.1.2"], "pw")
            client._connect()
            self.assertEqual(client.master, "192.168.1.2")
            self.assertEqual(logged_out, ["192.168.1.3"], "the satellite's session is closed")
            with self.assertRaisesRegex(dx.DecoError, "no master"):
                dx.DecoClient(["192.168.1.9"], "pw")._connect()


class BuildTest(unittest.TestCase):
    def test_metrics_from_sample(self):
        with mock.patch.object(dx, "HOST_NAMES", {}):
            text = sample_metrics()
        self.assertEqual(value(text, "deco_info", deco="main", role="master", mac="02:00:00:00:01:01"), 1)
        self.assertEqual(value(text, "deco_info", deco="Office", role="slave"), 1)  # custom nickname is base64
        self.assertEqual(value(text, "deco_backhaul_signal_level", deco="Office", band="5GHz"), 3)
        self.assertEqual(value(text, "deco_backhaul_info", deco="Office", connection="2.4GHz,5GHz"), 1)
        self.assertEqual(value(text, "deco_cpu_usage_ratio", deco="main"), 0.25)
        self.assertEqual(value(text, "deco_wifi_channel", band="5GHz"), 48)
        self.assertEqual(value(text, "deco_wifi_bandwidth_mhz", band="2.4GHz"), 40)
        laptop = {"mac": "02:00:00:00:00:10", "name": "laptop", "deco": "main", "band": "5GHz"}
        self.assertEqual(value(text, "deco_client_online", **laptop), 1)
        self.assertEqual(value(text, "deco_client_down_bits_per_second", **laptop), 120000)  # kbit/s -> bit/s
        self.assertEqual(value(text, "deco_client_online", mac="02:00:00:00:00:11", name="phone", deco="Office"), 1)
        # A client only in the "default" list: no Deco, named by its MAC.
        self.assertEqual(value(text, "deco_client_online", mac="02:00:00:00:00:12", name="02:00:00:00:00:12", deco=""), 0)
        self.assertEqual(value(text, "deco_clients", deco="main", band="5GHz"), 1)
        self.assertEqual(value(text, "deco_clients", deco="Office", band="2.4GHz"), 1)
        self.assertEqual(text.count('deco_client_online{mac="02:00:00:00:00:10"'), 1, "no duplicate series")
        self.assertNotIn("synthetic-wifi-password", text, "Wi-Fi passwords from the wlan reply never reach /metrics")

    def test_host_names_override(self):
        with mock.patch.object(dx, "HOST_NAMES", {"192.168.1.20": "workstation"}):
            text = sample_metrics()
        self.assertEqual(value(text, "deco_client_online", mac="02:00:00:00:00:10", name="workstation"), 1)


class SettingsTest(unittest.TestCase):
    def test_password_file_is_literal(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False, encoding="utf-8") as f:
            f.write("DECO_PASSWORD=p$a=ss \n")
        self.addCleanup(os.remove, f.name)
        self.assertEqual(dx.read_password(f.name), "p$a=ss ")

    def test_password_from_environment(self):
        with mock.patch.dict(os.environ, {"DECO_PASSWORD": "pw"}):
            self.assertEqual(dx.read_password(), "pw")
        with mock.patch.dict(os.environ, {"DECO_PASSWORD": ""}), self.assertRaises(RuntimeError):
            dx.read_password()

    def test_list_and_name_parsing(self):
        self.assertEqual(dx.as_list("192.168.1.2, 192.168.1.3"), ["192.168.1.2", "192.168.1.3"])
        self.assertEqual(dx.as_names("192.168.1.20=laptop"), {"192.168.1.20": "laptop"})


if __name__ == "__main__":
    unittest.main()
