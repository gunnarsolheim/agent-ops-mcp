#!/usr/bin/env python3
"""Does a job that needs <need> of memory fit on a host right now?

    mem_fits.py --prom http://192.0.2.10:9091 --host HOST1 --need 1200M

Reads node_exporter's MemAvailable, SwapFree, MemTotal and SwapTotal for the
host (label name="<host>") from Prometheus, not over ssh: logins hang under
memory pressure (infra verdict, DOGFOOD 2026-09-30). `free` is never
used, since its "free" column is not what a job can get (84 MB free vs 773 MB
MemAvailable on the server).

Why an argument, not a threshold: on 2026-08-02 the server started with ~800 MB
available, which a fixed limit reads as fine, and a 1.2 GB git process wedged
it. The alerts (SwapAlmostFull, MemoryHeadroomExhausted) are sustained
windows; this answers "does THIS job fit NOW".

The floor is earlyoom's: on the server it acts when available RAM and free swap are
both under 12 % (`-m 12,5 -s 12,3`, /etc/default/earlyoom).
  OK       need ≤ MemAvailable − 12 % of RAM: fits in RAM
  FAIL     need > that plus SwapFree − 12 % of swap: earlyoom would kill something
  UNKNOWN  in between: fits only by pushing pages to swap. Cold pages going to
           swap is often harmless, but it is also how 08-02 began. Look at what
           else is running, then decide.
A stale sample (> 120 s), a host that is down, or no answer is UNKNOWN too.

<need> is a whole number of MiB or GiB: 300M, 2G (not 1.5G: write 1536M).
Exit codes: 0 OK, 1 FAIL, 3 UNKNOWN (register with unknown_exit_codes = [3]).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
import urllib.request

FLOOR = 0.12
MAX_AGE = 120
MIB = 1024 * 1024


def parse_size(s: str) -> int:
    m = re.fullmatch(r"([0-9]{1,5})([MG])", s)
    if not m:
        raise ValueError(f"size must look like 300M or 2G, not {s!r}")
    return int(m.group(1)) * MIB * (1024 if m.group(2) == "G" else 1)


def query(prom: str, expr: str) -> float | None:
    url = prom.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(url, timeout=8) as r:
        d = json.load(r)
    res = d.get("data", {}).get("result") or []
    return float(res[0]["value"][1]) if len(res) == 1 else None


def mb(b: float) -> str:
    return f"{b / MIB:,.0f} MB"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--prom", required=True)
    ap.add_argument("--host", required=True, help='node_exporter label name="<host>"')
    ap.add_argument("--need", required=True)
    try:
        a = ap.parse_args(argv)
    except SystemExit:          # a usage error must read UNKNOWN (3), not FAIL (argparse exits 2)
        return 3
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", a.host):
        print(f"bad host label {a.host!r}")
        return 3
    try:
        need = parse_size(a.need)
    except ValueError as exc:
        print(exc)
        return 3
    sel = f'{{name="{a.host}"}}'
    try:
        up = query(a.prom, f'up{sel}')
        age = query(a.prom, f'time() - timestamp(node_memory_MemAvailable_bytes{sel})')
        vals = {k: query(a.prom, f"node_memory_{k}_bytes{sel}")
                for k in ("MemAvailable", "MemTotal", "SwapFree", "SwapTotal")}
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        print(f"UNKNOWN: Prometheus at {a.prom} gave no usable answer ({exc})")
        return 3
    if up != 1.0:
        print(f"UNKNOWN: {a.host} is not being scraped (up={up})")
        return 3
    if age is None or age > MAX_AGE or None in vals.values():
        print(f"UNKNOWN: no fresh sample for {a.host} (age {age} s, values {vals})")
        return 3

    ram = vals["MemAvailable"] - FLOOR * vals["MemTotal"]
    swap = max(0.0, vals["SwapFree"] - FLOOR * vals["SwapTotal"])
    facts = (f"{a.host}: {mb(vals['MemAvailable'])} RAM available, {mb(vals['SwapFree'])} swap free "
             f"(floor 12 %: {mb(FLOOR * vals['MemTotal'])} RAM, {mb(FLOOR * vals['SwapTotal'])} swap); "
             f"job needs {mb(need)}")
    if need <= ram:
        print(f"OK: fits in RAM with {mb(ram - need)} to spare. {facts}")
        return 0
    if need > ram + swap:
        print(f"FAIL: does not fit, {mb(need - ram - swap)} short even with swap; earlyoom would kill "
              f"something. {facts}")
        return 1
    print(f"UNKNOWN: fits only by swapping {mb(need - max(ram, 0.0))}, the way 2026-08-02 began. "
          f"Check what else runs, or wait. {facts}")
    return 3


if __name__ == "__main__":
    try:
        code = main(sys.argv[1:])
    except Exception as exc:  # noqa: BLE001 — a crash must read UNKNOWN (3), never FAIL (1)
        print(f"UNKNOWN: mem_fits crashed ({type(exc).__name__}: {exc})")
        code = 3
    raise SystemExit(code)
