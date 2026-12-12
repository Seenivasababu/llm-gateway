"""Integration test: real HTTP gateway in front of two real mock providers (subprocesses)."""
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from gateway.server import build_gateway, make_server

from tests.helpers import KEYS, temp_settings

ROOT = Path(__file__).resolve().parents[1]
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def post(url, body, headers=None, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


class MockProvidersIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ports = {"alpha": free_port(), "beta": free_port()}
        cls.procs = [subprocess.Popen([sys.executable, str(ROOT / "scripts" / "mock_provider.py"),
                                       "--port", str(p), "--name", n],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                     for n, p in cls.ports.items()]
        config = json.loads((ROOT / "data" / "gateway_config.sample.json").read_text(encoding="utf-8"))
        for provider in config["providers"]:
            provider["base_url"] = f"http://127.0.0.1:{cls.ports[provider['name']]}/v1"
        cfg = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(config, cfg)
        cfg.close()
        settings = temp_settings(config_path=cfg.name, port=free_port(), upstream_timeout_s=1.0)
        cls.server = make_server(settings, build_gateway(settings), quiet=True)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{settings.port}"
        deadline = time.time() + 10
        for port in cls.ports.values():
            while time.time() < deadline:
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                    break
                except OSError:
                    time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        for p in cls.procs:
            p.terminate()
            p.wait(5)

    def mock(self, name, cfg):
        post(f"http://127.0.0.1:{self.ports[name]}/admin/config", cfg)

    def chat(self, model="fast", prompt="hello", stream=False, key=KEYS["research"]):
        body = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": stream}
        return post(self.url + "/v1/chat/completions", body, {"Authorization": f"Bearer {key}"})

    def test_live_failover_slow_provider_and_recovery(self):
        try:
            self.mock("alpha", {"mode": "down"})
            status, h, _ = self.chat(prompt="failover")
            self.assertEqual((status, h["x-prism-provider"], h["x-prism-fallback"]), (200, "beta/beta-small", "true"))

            self.mock("alpha", {"mode": "ok", "latency_ms": 2500})
            t0 = time.monotonic()
            status, h, _ = self.chat(prompt="slow")
            self.assertLess(time.monotonic() - t0, 2.0, "upstream timeout (1s here) keeps the client from hanging")
            self.assertEqual(h["x-prism-provider"], "beta/beta-small")
        finally:
            self.mock("alpha", {"mode": "ok", "latency_ms": 0, "fail_rate": 0})
        status, h, _ = self.chat(prompt="restored")
        self.assertEqual((h["x-prism-provider"], h["x-prism-fallback"]), ("alpha/alpha-small", "false"))

    def test_stream_arrives_progressively(self):
        body = {"model": "fast", "stream": True, "messages": [{"role": "user", "content": "Explain SSE"}]}
        req = urllib.request.Request(self.url + "/v1/chat/completions", data=json.dumps(body).encode(),
                                     method="POST", headers={"Content-Type": "application/json",
                                                             "Authorization": f"Bearer {KEYS['research']}"})
        arrivals, last = [], b""
        t0 = time.monotonic()
        with OPENER.open(req, timeout=30) as r:
            self.assertIn("text/event-stream", r.headers["Content-Type"])
            for line in r:
                if line.startswith(b"data: "):
                    arrivals.append(time.monotonic() - t0)
                    last = line.strip()
        self.assertEqual(last, b"data: [DONE]")
        self.assertGreater(arrivals[-1] - arrivals[0], 0.15, "chunks were not buffered into one burst")


if __name__ == "__main__":
    unittest.main()
