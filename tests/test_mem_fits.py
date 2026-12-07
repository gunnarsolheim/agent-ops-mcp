"""scripts/mem_fits.py against a fake Prometheus."""
import json
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "mem_fits.py"
MB = 1024 * 1024


@pytest.fixture
def prom():
    """A Prometheus that answers from `state`: metric name → value (None = no series)."""
    state = {"up": 1, "age": 5, "MemAvailable": 800 * MB, "MemTotal": 1000 * MB,
             "SwapFree": 1000 * MB, "SwapTotal": 1000 * MB}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)["query"][0]
            assert '{name="HOST1"}' in q, q
            key = ("age" if q.startswith("time()") else "up" if q.startswith("up") else
                   q.split("node_memory_")[1].split("_bytes")[0])
            v = state[key]
            res = [] if v is None else [{"metric": {"name": "HOST1"}, "value": [0, str(v)]}]
            body = json.dumps({"status": "success", "data": {"resultType": "vector", "result": res}}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", state
    srv.shutdown()


def run(url, need, host="HOST1"):
    p = subprocess.run([sys.executable, str(SCRIPT), "--prom", url, "--host", host, "--need", need],
                       capture_output=True, text=True)
    return p.returncode, p.stdout


# RAM floor 120 MB, swap floor 120 MB: 680 MB fits in RAM, 680 + 880 = 1560 MB with swap.

def test_fits_in_ram_is_ok(prom):
    code, out = run(prom[0], "680M")
    assert code == 0 and "OK: fits in RAM" in out, out


def test_fits_only_with_swap_is_unknown(prom):
    """The 08-02 shape: ~800 MB available and a 1.2 GB job."""
    code, out = run(prom[0], "1200M")
    assert code == 3 and "fits only by swapping 520 MB" in out, out


def test_does_not_fit_is_fail(prom):
    code, out = run(prom[0], "2G")
    assert code == 1 and "488 MB short" in out, out


def test_ram_already_under_the_floor_counts_no_ram(prom):
    prom[1]["MemAvailable"] = 50 * MB
    code, out = run(prom[0], "100M")
    assert code == 3 and "swapping 100 MB" in out, out


def test_a_stale_sample_is_unknown(prom):
    prom[1]["age"] = 600
    assert run(prom[0], "1M")[0] == 3


def test_a_host_that_is_down_is_unknown(prom):
    prom[1]["up"] = 0
    code, out = run(prom[0], "1M")
    assert code == 3 and "not being scraped" in out, out


def test_a_missing_series_is_unknown(prom):
    prom[1]["SwapTotal"] = None
    assert run(prom[0], "1M")[0] == 3


def test_no_prometheus_is_unknown():
    code, out = run("http://127.0.0.1:9", "1M")
    assert code == 3 and "no usable answer" in out, out


@pytest.mark.parametrize("need", ["1.5G", "300", "12345678M", "-1M"])
def test_bad_sizes_are_unknown(prom, need):
    assert run(prom[0], need)[0] == 3


def test_a_bad_host_label_is_refused(prom):
    assert run(prom[0], "1M", host='HOST1"}or{x="')[0] == 3
