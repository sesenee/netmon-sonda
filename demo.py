#!/usr/bin/env python3
"""
demo.py – Vygeneruje realistická ukázková data (7 dní) pro rychlé vyzkoušení report.py.

Vytvoří testovací SQLite databázi obsahující běžný provoz, večerní přetížení linky
(19:00–22:00), několik úplných výpadků ISP, krátký výpadek DNS, jeden drobný výpadek
lokální brány a ukázkové výpisy traceroute.
"""

from __future__ import annotations

import argparse
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

from netmon import init_db


def generate_demo_db(db_path: Path, days: int = 7, seed: int = 42) -> int:
    rng = random.Random(seed)
    if db_path.exists():
        db_path.unlink()

    conn = init_db(db_path)
    now = datetime.now(timezone.utc).astimezone()
    start = now - timedelta(days=days)
    step = timedelta(minutes=2)

    cur_ts = start.replace(second=0, microsecond=0)
    if cur_ts.minute % 2 != 0:
        cur_ts += timedelta(minutes=1)
    inserted = 0
    prev_status = "ok"
    last_speedtest_day = -1

    sample_traceroute = """traceroute to 1.1.1.1 (1.1.1.1), 20 hops max, 60 byte packets
 1  192.168.1.1  0.642 ms
 2  10.140.0.1  8.412 ms
 3  195.113.235.129  14.883 ms
 4  *
 5  *
 6  *"""

    dns_traceroute = """traceroute to 1.1.1.1 (1.1.1.1), 20 hops max, 60 byte packets
 1  192.168.1.1  0.580 ms
 2  10.140.0.1  9.104 ms
 3  195.113.235.129  13.220 ms
 4  212.71.158.14  16.440 ms
 5  1.1.1.1  14.910 ms"""

    while cur_ts <= now:
        ts_str = cur_ts.isoformat(timespec="seconds")
        hour = cur_ts.hour
        day_offset = (cur_ts - start).days

        gw_ms = round(0.45 + rng.uniform(0.05, 0.45), 2)
        gw_loss = 0.0
        ext_ms = round(12.5 + rng.uniform(0.5, 4.5), 2)
        ext_loss = 0.0
        dns_ok = 1
        status = "ok"
        note = "Všechny testy proběhly bez závad"
        trigger_trace = False

        # Večerní přetížení ISP (19:00–22:00) – packet loss a vyšší ping
        if 19 <= hour < 22:
            ext_ms = round(26.0 + rng.uniform(6.0, 28.0), 2)
            if rng.random() < 0.08:
                status = "degraded"
                ext_loss = round(rng.choice([33.3, 33.3, 66.7]), 1)
                note = f"Cloudflare ({ext_loss:.0f}% ztráta)"

        # Nasimulujeme 3 výraznější výpadky ISP ve večerní špičce
        if (day_offset == 1 and hour == 20 and 10 <= cur_ts.minute < 24) or (
            day_offset == 3 and hour == 21 and 4 <= cur_ts.minute < 16
        ) or (day_offset == 5 and hour == 19 and 30 <= cur_ts.minute < 40):
            status = "isp_outage"
            ext_ms = None
            ext_loss = 100.0
            dns_ok = 0
            note = "Router odpovídá, ale všechny externí cíle jsou nedostupné"
            trigger_trace = prev_status != "isp_outage"

        # Jeden krátký výpadek DNS (4. den ráno)
        elif day_offset == 4 and hour == 9 and 12 <= cur_ts.minute < 18:
            status = "dns_failure"
            dns_ok = 0
            note = "Všechny DNS testy selhaly: Seznam.cz (systémový DNS)"
            trigger_trace = prev_status != "dns_failure"

        # Jeden krátký restart domácího routeru (2. den v noci)
        elif day_offset == 2 and hour == 3 and 2 <= cur_ts.minute < 6:
            status = "local_network"
            gw_ms = None
            gw_loss = 100.0
            ext_ms = None
            ext_loss = 100.0
            dns_ok = 0
            note = "Nedostupná domácí brána 192.168.1.1 (100% ztráta)"

        cur = conn.execute(
            """
            INSERT INTO checks (
                ts, status, gateway_host, gateway_avg_ms, gateway_loss_pct,
                external_avg_ms, external_loss_pct, dns_ok, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ts_str, status, "192.168.1.1", gw_ms, gw_loss, ext_ms, ext_loss, dns_ok, note),
        )
        check_id = cur.lastrowid

        if trigger_trace:
            conn.execute(
                """
                INSERT INTO traceroutes (check_id, ts, target, trigger_status, output)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    check_id,
                    ts_str,
                    "1.1.1.1",
                    status,
                    sample_traceroute if status == "isp_outage" else dns_traceroute,
                ),
            )

        # Jednou denně ukázkový speedtest
        if cur_ts.hour == 20 and day_offset != last_speedtest_day:
            last_speedtest_day = day_offset
            mbps = round(rng.uniform(42.0, 78.0), 2)
            conn.execute(
                """
                INSERT INTO speed_tests (ts, download_mbps, bytes_downloaded, duration_s, error)
                VALUES (?, ?, ?, ?, NULL)
                """,
                (ts_str, mbps, 10_000_000, round(80.0 / mbps, 2)),
            )

        prev_status = status
        inserted += 1
        cur_ts += step

    conn.commit()
    conn.close()
    return inserted


def main() -> int:
    parser = argparse.ArgumentParser(description="Vygeneruje ukázková data pro test PDF reportu.")
    parser.add_argument("--db", type=Path, default=Path("data/demo.db"), help="Cesta k demo databázi.")
    parser.add_argument("--days", type=int, default=7, help="Počet dní simulovaných dat.")
    args = parser.parse_args()

    count = generate_demo_db(args.db, days=args.days)
    print(f"Ukázková databáze vytvořena: {args.db} ({count} záznamů za {args.days} dní)")
    print(f"Vygeneruj report příkazem:\n  python3 report.py --db {args.db} --out reports/demo-reklamace.pdf --isp 'Ukázkový ISP s.r.o.'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
