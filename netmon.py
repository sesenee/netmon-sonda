#!/usr/bin/env python3
"""
netmon.py – Sonda stability internetu pro reklamace u poskytovatele (ISP).

Měří odezvu a ztrátovost paketů na domácí bránu (router) i externí servery,
testuje funkčnost DNS, při výpadku automaticky spouští traceroute a vše ukládá
do lokální SQLite databáze. Z naměřených dat pak umí report.py vygenerovat
přehledný PDF protokol pro reklamační oddělení operátora.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import dns.resolver  # type: ignore

    HAS_DNSPYTHON = True
except ImportError:
    HAS_DNSPYTHON = False

DEFAULT_CONFIG: dict[str, Any] = {
    "db_path": "data/netmon.db",
    "interval_seconds": 30,
    "gateway": "auto",
    "ping_count": 3,
    "ping_timeout_seconds": 2,
    "packet_loss_degraded_pct": 25.0,
    "targets": [
        {"name": "Cloudflare", "host": "1.1.1.1"},
        {"name": "Google DNS", "host": "8.8.8.8"},
        {"name": "Seznam.cz", "host": "seznam.cz"},
    ],
    "dns_checks": [
        {"name": "Seznam.cz (systémový DNS)", "domain": "seznam.cz", "server": None},
        {"name": "Cloudflare (1.1.1.1)", "domain": "seznam.cz", "server": "1.1.1.1"},
    ],
    "dns_timeout_seconds": 3,
    "traceroute_on_outage": True,
    "traceroute_target": "1.1.1.1",
    "traceroute_cooldown_seconds": 300,
    "traceroute_max_hops": 20,
    "speedtest_enabled": False,
    "speedtest_interval_seconds": 3600,
    "speedtest_url": "https://speed.cloudflare.com/__down?bytes=10000000",
    "speedtest_timeout_seconds": 20,
    "retention_days": 90,
}

STATUS_LABELS_CS = {
    "ok": "V pořádku",
    "local_network": "Chyba lokální sítě (router / kabel)",
    "isp_outage": "Výpadek internetu (ISP)",
    "dns_failure": "Výpadek DNS",
    "degraded": "Degradované spojení / packet loss",
}

PING_LOSS_RE = re.compile(r"(\d+(?:\.\d+)?)%\s+packet loss", re.IGNORECASE)
PING_RTT_RE = re.compile(
    r"(?:rtt|round-trip)\s+min/avg/max(?:/(?:mdev|stddev))?\s*=\s*"
    r"([0-9.]+)/([0-9.]+)/([0-9.]+)",
    re.IGNORECASE,
)
PING_SENT_RECV_RE = re.compile(
    r"(\d+)\s+packets transmitted,\s*(\d+)\s+(?:packets )?received",
    re.IGNORECASE,
)


@dataclass
class PingResult:
    host: str
    name: str
    is_gateway: bool
    sent: int
    received: int
    loss_pct: float
    min_ms: float | None
    avg_ms: float | None
    max_ms: float | None
    error: str | None = None

    @property
    def reachable(self) -> bool:
        return self.received > 0 and self.loss_pct < 100.0


@dataclass
class DnsResult:
    name: str
    domain: str
    server: str | None
    ok: bool
    latency_ms: float | None
    error: str | None = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_config(path: Path | None) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path and path.exists():
        with path.open("r", encoding="utf-8") as fh:
            user_cfg = json.load(fh)
        cfg.update(user_cfg)
    return cfg


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            status TEXT NOT NULL,
            gateway_host TEXT,
            gateway_avg_ms REAL,
            gateway_loss_pct REAL,
            external_avg_ms REAL,
            external_loss_pct REAL,
            dns_ok INTEGER NOT NULL,
            note TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_checks_ts ON checks(ts);
        CREATE INDEX IF NOT EXISTS idx_checks_status ON checks(status);

        CREATE TABLE IF NOT EXISTS ping_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            check_id INTEGER NOT NULL,
            ts TEXT NOT NULL,
            name TEXT NOT NULL,
            host TEXT NOT NULL,
            is_gateway INTEGER NOT NULL DEFAULT 0,
            sent INTEGER NOT NULL,
            received INTEGER NOT NULL,
            loss_pct REAL NOT NULL,
            min_ms REAL,
            avg_ms REAL,
            max_ms REAL,
            error TEXT,
            FOREIGN KEY (check_id) REFERENCES checks(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_ping_check_id ON ping_samples(check_id);

        CREATE TABLE IF NOT EXISTS dns_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            check_id INTEGER NOT NULL,
            ts TEXT NOT NULL,
            name TEXT NOT NULL,
            domain TEXT NOT NULL,
            server TEXT,
            ok INTEGER NOT NULL,
            latency_ms REAL,
            error TEXT,
            FOREIGN KEY (check_id) REFERENCES checks(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS traceroutes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            check_id INTEGER,
            ts TEXT NOT NULL,
            target TEXT NOT NULL,
            trigger_status TEXT NOT NULL,
            output TEXT NOT NULL,
            FOREIGN KEY (check_id) REFERENCES checks(id) ON DELETE SET NULL
        );

        CREATE INDEX IF NOT EXISTS idx_traceroutes_ts ON traceroutes(ts);

        CREATE TABLE IF NOT EXISTS speed_tests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            download_mbps REAL,
            bytes_downloaded INTEGER,
            duration_s REAL,
            error TEXT
        );
        """
    )
    conn.commit()
    return conn


def _c_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


def detect_default_gateway() -> str | None:
    """Zjistí IP adresu výchozí brány (routeru) na Linuxu."""
    try:
        proc = subprocess.run(
            ["ip", "route", "show", "default"],
            capture_output=True,
            text=True,
            timeout=5,
            env=_c_env(),
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = line.split()
                if "via" in parts:
                    idx = parts.index("via")
                    if idx + 1 < len(parts):
                        return parts[idx + 1]
    except (FileNotFoundError, subprocess.SubprocessError):
        pass

    # Záložní čtení z /proc/net/route (funguje i bez balíčku iproute2)
    route_file = Path("/proc/net/route")
    if route_file.exists():
        try:
            lines = route_file.read_text(encoding="ascii").splitlines()[1:]
            for line in lines:
                fields = line.split()
                if len(fields) >= 3 and fields[1] == "00000000":
                    gw_hex = fields[2]
                    octets = [str(int(gw_hex[i : i + 2], 16)) for i in (6, 4, 2, 0)]
                    return ".".join(octets)
        except (OSError, ValueError):
            pass

    return None


def parse_ping_output(
    stdout: str, stderr: str, host: str, name: str, is_gateway: bool, count: int
) -> PingResult:
    """Zpracuje textový výstup příkazu ping do strukturovaného výsledku."""
    sent = count
    received = 0
    loss_pct = 100.0
    min_ms = avg_ms = max_ms = None
    error: str | None = None

    m_counts = PING_SENT_RECV_RE.search(stdout)
    if m_counts:
        sent = int(m_counts.group(1))
        received = int(m_counts.group(2))
        loss_pct = 0.0 if sent == 0 else max(0.0, min(100.0, (sent - received) * 100.0 / sent))

    m_loss = PING_LOSS_RE.search(stdout)
    if m_loss:
        loss_pct = float(m_loss.group(1))

    m_rtt = PING_RTT_RE.search(stdout)
    if m_rtt:
        min_ms = float(m_rtt.group(1))
        avg_ms = float(m_rtt.group(2))
        max_ms = float(m_rtt.group(3))

    if received == 0:
        err_text = (stderr or "").strip()
        if err_text:
            error = err_text.splitlines()[0][:240]
        elif "Name or service not known" in stdout or "Temporary failure in name resolution" in stdout:
            error = "DNS překlad selhal"
        elif "Network is unreachable" in stdout:
            error = "Síť je nedostupná"
        else:
            error = "Bez odpovědi (timeout)"

    return PingResult(
        host=host,
        name=name,
        is_gateway=is_gateway,
        sent=sent,
        received=received,
        loss_pct=round(loss_pct, 1),
        min_ms=min_ms,
        avg_ms=avg_ms,
        max_ms=max_ms,
        error=error,
    )


def run_ping(
    host: str, name: str, count: int = 3, timeout_s: int = 2, is_gateway: bool = False
) -> PingResult:
    """Spustí ping na cílovou adresu."""
    cmd = ["ping", "-n", "-c", str(count), "-W", str(timeout_s), host]
    if platform.system().lower() == "darwin":
        cmd = ["ping", "-n", "-c", str(count), "-W", str(timeout_s * 1000), host]

    overall_timeout = max(5, count * timeout_s + 4)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=overall_timeout,
            env=_c_env(),
            check=False,
        )
        return parse_ping_output(proc.stdout, proc.stderr, host, name, is_gateway, count)
    except subprocess.TimeoutExpired:
        return PingResult(
            host=host,
            name=name,
            is_gateway=is_gateway,
            sent=count,
            received=0,
            loss_pct=100.0,
            min_ms=None,
            avg_ms=None,
            max_ms=None,
            error="Časový limit příkazu ping vypršel",
        )
    except FileNotFoundError:
        return PingResult(
            host=host,
            name=name,
            is_gateway=is_gateway,
            sent=count,
            received=0,
            loss_pct=100.0,
            min_ms=None,
            avg_ms=None,
            max_ms=None,
            error="Příkaz 'ping' není nainstalován",
        )


def run_dns_check(
    name: str, domain: str, server: str | None = None, timeout_s: int = 3
) -> DnsResult:
    """Otestuje překlad domény přes konkrétní nebo systémový DNS server."""
    start = time.monotonic()
    try:
        if HAS_DNSPYTHON:
            resolver = dns.resolver.Resolver(configure=(server is None))
            if server:
                resolver.nameservers = [server]
            resolver.lifetime = timeout_s
            resolver.timeout = timeout_s
            resolver.resolve(domain, "A")
        else:
            if server:
                return DnsResult(
                    name=name,
                    domain=domain,
                    server=server,
                    ok=False,
                    latency_ms=None,
                    error="Pro dotaz na konkrétní DNS server nainstalujte balíček dnspython",
                )
            socket.setdefaulttimeout(timeout_s)
            socket.getaddrinfo(domain, 80, proto=socket.IPPROTO_TCP)
        elapsed_ms = (time.monotonic() - start) * 1000.0
        return DnsResult(
            name=name, domain=domain, server=server, ok=True, latency_ms=round(elapsed_ms, 2)
        )
    except Exception as exc:
        elapsed_ms = (time.monotonic() - start) * 1000.0
        return DnsResult(
            name=name,
            domain=domain,
            server=server,
            ok=False,
            latency_ms=round(elapsed_ms, 2),
            error=str(exc)[:240],
        )


def run_traceroute(target: str, max_hops: int = 20) -> str:
    """Spustí traceroute a vrátí surový výstup pro technickou přílohu reklamace."""
    cmd = ["traceroute", "-n", "-m", str(max_hops), "-w", "2", "-q", "1", target]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max_hops * 3 + 10,
            env=_c_env(),
            check=False,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if out and err:
            return f"{out}\n{err}"
        return out or err or "Prázdný výstup traceroute."
    except FileNotFoundError:
        return "Příkaz 'traceroute' není nainstalován (sudo apt install traceroute)."
    except subprocess.TimeoutExpired:
        return f"Traceroute na {target} vypršel (timeout)."


def run_speedtest(url: str, timeout_s: int = 20) -> tuple[float | None, int, float, str | None]:
    """Volitelný rychlý download test přes HTTP (bez externího speedtest-cli)."""
    start = time.monotonic()
    total_bytes = 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "netmon-sonda/1.0"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
        duration = max(0.001, time.monotonic() - start)
        mbps = (total_bytes * 8.0) / duration / 1_000_000.0
        return round(mbps, 2), total_bytes, round(duration, 2), None
    except Exception as exc:
        duration = max(0.001, time.monotonic() - start)
        return None, total_bytes, round(duration, 2), str(exc)[:240]


def classify_check(
    gateway_result: PingResult | None,
    external_results: list[PingResult],
    dns_results: list[DnsResult],
    degraded_loss_pct: float = 25.0,
) -> tuple[str, str]:
    """
    Rozhodne, kde je problém:
    - ok: vše funguje bez výrazné ztrátovosti
    - local_network: neodpovídá ani domácí brána (router / kabel / Wi-Fi)
    - isp_outage: brána odpovídá, ale žádný externí cíl neodpovídá
    - dns_failure: IP ping funguje, ale selhávají DNS dotazy
    - degraded: vysoká ztrátovost paketů nebo částečná nedostupnost cílů
    """
    if gateway_result is not None and not gateway_result.reachable:
        return (
            "local_network",
            f"Nedostupná domácí brána {gateway_result.host} (100% ztráta)",
        )

    reachable_ext = [r for r in external_results if r.reachable]
    if external_results and not reachable_ext:
        return (
            "isp_outage",
            "Router odpovídá, ale všechny externí cíle jsou nedostupné",
        )

    # Rozlišíme skutečný výpadek IP konektivity vs. výpadek DNS (např. seznam.cz spadne kvůli DNS)
    failed_dns = [d for d in dns_results if not d.ok]
    if dns_results and len(failed_dns) == len(dns_results):
        return (
            "dns_failure",
            "Všechny DNS testy selhaly: " + ", ".join(d.name for d in failed_dns),
        )

    issues: list[str] = []
    if gateway_result is not None and gateway_result.loss_pct >= degraded_loss_pct:
        issues.append(f"ztráta na bráně {gateway_result.loss_pct:.0f}%")

    for r in external_results:
        if r.loss_pct >= degraded_loss_pct:
            issues.append(f"{r.name} ({r.loss_pct:.0f}% ztráta)")

    if failed_dns:
        issues.append("částečná chyba DNS: " + ", ".join(d.name for d in failed_dns))

    if issues:
        return ("degraded", "; ".join(issues))

    return ("ok", "Všechny testy proběhly bez závad")


def prune_old_records(conn: sqlite3.Connection, retention_days: int) -> None:
    if retention_days <= 0:
        return
    cutoff = (datetime.now(timezone.utc).astimezone() - timedelta(days=retention_days)).isoformat(
        timespec="seconds"
    )
    conn.execute("DELETE FROM checks WHERE ts < ?", (cutoff,))
    conn.execute("DELETE FROM traceroutes WHERE ts < ?", (cutoff,))
    conn.execute("DELETE FROM speed_tests WHERE ts < ?", (cutoff,))
    conn.commit()


def perform_check(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    last_traceroute_ts: float,
    force_traceroute: bool = False,
) -> tuple[str, str, float]:
    """Provede jeden kompletní měřicí cyklus a uloží výsledek do SQLite."""
    ts = utc_now_iso()
    count = int(cfg.get("ping_count", 3))
    timeout_s = int(cfg.get("ping_timeout_seconds", 2))
    degraded_pct = float(cfg.get("packet_loss_degraded_pct", 25.0))

    gw_setting = cfg.get("gateway", "auto")
    gw_host: str | None = detect_default_gateway() if gw_setting == "auto" else gw_setting

    gw_result: PingResult | None = None
    if gw_host:
        gw_result = run_ping(gw_host, "Domácí brána (router)", count, timeout_s, is_gateway=True)

    ext_results: list[PingResult] = []
    for target in cfg.get("targets", []):
        ext_results.append(
            run_ping(
                str(target["host"]),
                str(target.get("name", target["host"])),
                count,
                timeout_s,
                is_gateway=False,
            )
        )

    dns_results: list[DnsResult] = []
    dns_timeout = int(cfg.get("dns_timeout_seconds", 3))
    for check in cfg.get("dns_checks", []):
        dns_results.append(
            run_dns_check(
                str(check.get("name", check["domain"])),
                str(check["domain"]),
                check.get("server"),
                dns_timeout,
            )
        )

    status, note = classify_check(gw_result, ext_results, dns_results, degraded_pct)

    ext_avgs = [r.avg_ms for r in ext_results if r.avg_ms is not None]
    ext_avg_ms = round(sum(ext_avgs) / len(ext_avgs), 2) if ext_avgs else None
    ext_loss_pct = (
        round(sum(r.loss_pct for r in ext_results) / len(ext_results), 1)
        if ext_results
        else None
    )
    dns_all_ok = 1 if all(d.ok for d in dns_results) else 0

    cur = conn.execute(
        """
        INSERT INTO checks (
            ts, status, gateway_host, gateway_avg_ms, gateway_loss_pct,
            external_avg_ms, external_loss_pct, dns_ok, note
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts,
            status,
            gw_host,
            gw_result.avg_ms if gw_result else None,
            gw_result.loss_pct if gw_result else None,
            ext_avg_ms,
            ext_loss_pct,
            dns_all_ok,
            note,
        ),
    )
    check_id = cur.lastrowid

    all_pings = ([gw_result] if gw_result else []) + ext_results
    conn.executemany(
        """
        INSERT INTO ping_samples (
            check_id, ts, name, host, is_gateway, sent, received,
            loss_pct, min_ms, avg_ms, max_ms, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                check_id,
                ts,
                p.name,
                p.host,
                1 if p.is_gateway else 0,
                p.sent,
                p.received,
                p.loss_pct,
                p.min_ms,
                p.avg_ms,
                p.max_ms,
                p.error,
            )
            for p in all_pings
        ],
    )

    conn.executemany(
        """
        INSERT INTO dns_samples (
            check_id, ts, name, domain, server, ok, latency_ms, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                check_id,
                ts,
                d.name,
                d.domain,
                d.server,
                1 if d.ok else 0,
                d.latency_ms,
                d.error,
            )
            for d in dns_results
        ],
    )
    conn.commit()

    now_mono = time.monotonic()
    cooldown = int(cfg.get("traceroute_cooldown_seconds", 300))
    should_trace = force_traceroute or (
        bool(cfg.get("traceroute_on_outage", True))
        and status in ("isp_outage", "degraded")
        and (now_mono - last_traceroute_ts >= cooldown)
    )
    if should_trace:
        tr_target = str(cfg.get("traceroute_target", "1.1.1.1"))
        max_hops = int(cfg.get("traceroute_max_hops", 20))
        tr_output = run_traceroute(tr_target, max_hops=max_hops)
        conn.execute(
            """
            INSERT INTO traceroutes (check_id, ts, target, trigger_status, output)
            VALUES (?, ?, ?, ?, ?)
            """,
            (check_id, ts, tr_target, status, tr_output),
        )
        conn.commit()
        last_traceroute_ts = now_mono

    gw_str = f"{gw_result.avg_ms:.1f}ms/{gw_result.loss_pct:.0f}%" if gw_result and gw_result.avg_ms is not None else "n/a"
    ext_str = f"{ext_avg_ms:.1f}ms/{ext_loss_pct:.0f}%" if ext_avg_ms is not None else f"loss={ext_loss_pct}%"
    summary = f"[{ts}] {status.upper():13s} | brána={gw_str} | ext={ext_str} | dns={'OK' if dns_all_ok else 'FAIL'} | {note}"
    return status, summary, last_traceroute_ts


def print_status(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT COUNT(*) AS cnt, MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM checks"
    ).fetchone()
    if not row or row["cnt"] == 0:
        print("Databáze zatím neobsahuje žádná měření.")
        return

    print(f"Celkem měření: {row['cnt']}")
    print(f"Rozsah dat:    {row['first_ts']} -> {row['last_ts']}")
    print("Rozložení stavů:")
    for r in conn.execute(
        "SELECT status, COUNT(*) AS c FROM checks GROUP BY status ORDER BY c DESC"
    ):
        label = STATUS_LABELS_CS.get(r["status"], r["status"])
        print(f"  - {r['status']:13s} ({label}): {r['c']}x")

    tr_count = conn.execute("SELECT COUNT(*) FROM traceroutes").fetchone()[0]
    print(f"Uložené traceroute výpisy: {tr_count}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sonda stability internetu (ping brány + externích cílů + DNS + traceroute)."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config.json"),
        help="Cesta ke konfiguračnímu JSON souboru (výchozí: config.json).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Přepsat cestu k SQLite databázi z konfigurace.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Provést pouze jedno měření a ukončit (vhodné pro rychlý test).",
    )
    parser.add_argument(
        "--trace-now",
        action="store_true",
        help="Spolu s --once vynutí spuštění traceroute.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Vypsat rychlý přehled nasbíraných dat z databáze.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cfg = load_config(args.config)
    db_path = args.db if args.db else Path(cfg["db_path"])
    conn = init_db(db_path)

    if args.status:
        print_status(conn)
        conn.close()
        return 0

    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: Any) -> None:
        print(f"\nPřijat signál {signum}, ukončuji sondu...", flush=True)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    interval = max(5, int(cfg.get("interval_seconds", 30)))
    retention_days = int(cfg.get("retention_days", 90))
    speedtest_enabled = bool(cfg.get("speedtest_enabled", False))
    speedtest_interval = max(300, int(cfg.get("speedtest_interval_seconds", 3600)))

    last_traceroute_ts = -1e9
    last_speedtest_ts = -1e9
    last_prune_day = ""

    if args.once:
        _, summary, _ = perform_check(conn, cfg, last_traceroute_ts, force_traceroute=args.trace_now)
        print(summary, flush=True)
        conn.close()
        return 0

    print(
        f"Spouštím netmon-sondu (interval={interval}s, db={db_path}, "
        f"dnspython={'ano' if HAS_DNSPYTHON else 'ne'})...",
        flush=True,
    )
    while not stop_event.is_set():
        cycle_start = time.monotonic()
        try:
            _, summary, last_traceroute_ts = perform_check(conn, cfg, last_traceroute_ts)
            print(summary, flush=True)

            if speedtest_enabled and (time.monotonic() - last_speedtest_ts >= speedtest_interval):
                mbps, nbytes, dur, err = run_speedtest(
                    str(cfg["speedtest_url"]),
                    int(cfg.get("speedtest_timeout_seconds", 20)),
                )
                conn.execute(
                    """
                    INSERT INTO speed_tests (ts, download_mbps, bytes_downloaded, duration_s, error)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (utc_now_iso(), mbps, nbytes, dur, err),
                )
                conn.commit()
                last_speedtest_ts = time.monotonic()
                print(
                    f"  [SPEEDTEST] {mbps:.1f} Mbit/s ({dur:.1f}s)" if mbps is not None else f"  [SPEEDTEST] chyba: {err}",
                    flush=True,
                )

            today = datetime.now().strftime("%Y-%m-%d")
            if today != last_prune_day:
                prune_old_records(conn, retention_days)
                last_prune_day = today
        except Exception as exc:
            print(f"[{utc_now_iso()}] CHYBA cyklu: {exc}", file=sys.stderr, flush=True)

        elapsed = time.monotonic() - cycle_start
        wait_s = max(0.5, interval - elapsed)
        stop_event.wait(wait_s)

    conn.close()
    print("Sonda korektně ukončena.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
