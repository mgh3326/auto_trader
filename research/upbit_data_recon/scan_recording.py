"""Read-only scan of one fillwire upbit recording file -> per-minute aggregates (JSON on stdout).

Days inside the hk 6024 sealed window are counted only: no price or size is read.
Run on the host that holds the files, one (day, market) per call:
``sudo nice -n 19 python3 -I - 2026-11-16 KRW-BTC < scan_recording.py > raw/2026-11-16.KRW-BTC.json``.
It only reads; the output keeps counts and per-minute aggregates, not raw records.
"""

import gzip
import json
import os
import re
import sys

day, market = sys.argv[1], sys.argv[2]
base = f"/var/lib/fillwire-rec/recordings/upbit/{day}/{market}.jsonl"
path = base + ".gz" if os.path.exists(base + ".gz") else base
op = gzip.open if path.endswith(".gz") else open
# hk 6024 sealed replay window (11-30..12-13): record counts only, no prices or sizes read.
SEALED = "2026-11-30" <= day <= "2026-12-13"
sid_rx = re.compile(r'"sequential_id":(\d+)')
ts_rx = re.compile(r'"trade_timestamp":(\d+)')
rx = re.compile(r'"received_at":"(\d{4}-\d\d-\d\d)T(\d\d):(\d\d):(\d\d)(\.\d+)?Z')


def sec(m):  # seconds since midnight UTC of the stated date + date
    return m.group(1), int(m.group(2)) * 3600 + int(m.group(3)) * 60 + int(m.group(4))


kinds = {}
ob_min = {}  # received minute-of-day -> orderbook count (key "date|min")
tr = {}  # trade minute (from trade_timestamp ms) -> [n, vol, o, h, l, c, firstkey, lastkey]
seen = set()
dups = 0
gaps = []
conns = []
hb = 0
last_ob = None
ob_gaps = []
first_rx = last_rx = None
bad = 0
with op(path, "rt", errors="replace") as f:
    for line in f:
        if line[:9] != '{"kind":"':
            bad += 1
            continue
        k = line[9 : line.index('"', 9)]
        kinds[k] = kinds.get(k, 0) + 1
        m = rx.search(line, 0, 400)
        if not m:
            bad += 1
            continue
        d, s = sec(m)
        key = (d, s)
        if first_rx is None or key < first_rx:
            first_rx = key
        if last_rx is None or key > last_rx:
            last_rx = key
        if k == "orderbook":
            mk = d + "|" + str(s // 60)
            ob_min[mk] = ob_min.get(mk, 0) + 1
            if last_ob is not None and (d, s) != last_ob:
                if d == last_ob[0] and s - last_ob[1] >= 30:
                    ob_gaps.append([d, last_ob[1], s])
            last_ob = (d, s)
        elif k == "trade" and SEALED:
            ms, ts_m = sid_rx.search(line), ts_rx.search(line)
            if not ms or not ts_m:
                bad += 1
                continue
            if ms.group(1) in seen:
                dups += 1
                continue
            seen.add(ms.group(1))
            mk = int(ts_m.group(1)) // 1000 // 60
            e = tr.setdefault(mk, [0, None, None, None, None, None, None, None])
            e[0] += 1
        elif k == "trade":
            try:
                j = json.loads(line)
            except Exception:
                bad += 1
                continue
            sid = j.get("sequential_id")
            if sid in seen:
                dups += 1
                continue
            seen.add(sid)
            r = j["raw"]
            ts = r["trade_timestamp"] // 1000
            mk = ts // 60
            p = float(r["trade_price"])
            v = float(r["trade_volume"])
            e = tr.get(mk)
            if e is None:
                tr[mk] = [1, v, p, p, p, p, sid, sid]
            else:
                e[0] += 1
                e[1] += v
                if p > e[3]:
                    e[3] = p
                if p < e[4]:
                    e[4] = p
                if sid < e[6]:
                    e[6] = sid
                    e[2] = p
                if sid > e[7]:
                    e[7] = sid
                    e[5] = p
        elif k == "gap":
            gaps.append(line[:300].strip())
        elif k == "connected":
            conns.append(m.group(0)[15:42])
        elif k == "heartbeat":
            hb += 1
out = {
    "day": day,
    "market": market,
    "path": os.path.basename(path),
    "size": os.path.getsize(path),
    "kinds": kinds,
    "bad": bad,
    "dups": dups,
    "first_rx": first_rx,
    "last_rx": last_rx,
    "heartbeats": hb,
    "connected": conns,
    "gap_records": gaps,
    "ob_min": ob_min,
    "ob_gaps": ob_gaps,
    "trade_min": {str(k): v[:6] for k, v in tr.items()},
}
print(json.dumps(out, separators=(",", ":")))
