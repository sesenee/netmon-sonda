#!/usr/bin/env python3
"""
web.py – Lehký live webový dashboard pro netmon-sondu (offline-safe Flask + HTML5 Canvas).

Čte data přímo z SQLite databáze vytvořené pomocí netmon.py, zobrazuje živý stav
linky, cestu paketu, interaktivní grafy odezvy a ztrátovosti, historii incidentů,
interaktivní síťové testy a jedním kliknutím vygeneruje PDF/CSV report pro reklamaci.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import re
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, render_template, request, send_file

from netmon import (
    STATUS_LABELS_CS,
    detect_default_gateway,
    init_db,
    load_config,
    perform_check,
    run_dns_check,
    run_ping,
    run_speedtest,
    run_traceroute,
)
from report import (
    build_pdf_report,
    build_summary,
    format_duration,
    group_incidents,
    parse_iso,
)

HOST_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9.\-:]{0,252}$")

PERIOD_HOURS: dict[str, int | None] = {
    "1h": 1,
    "6h": 6,
    "24h": 24,
    "7d": 24 * 7,
    "30d": 24 * 30,
    "all": None,
}

PERIOD_DAYS_FOR_PDF: dict[str, int] = {
    "1h": 1,
    "6h": 1,
    "24h": 1,
    "7d": 7,
    "30d": 30,
    "all": 0,
}

PERIOD_LABELS_CS: dict[str, str] = {
    "1h": "poslední 1 hodina",
    "6h": "posledních 6 hodin",
    "24h": "posledních 24 hodin",
    "7d": "posledních 7 dní",
    "30d": "posledních 30 dní",
    "all": "celá historie měření",
}


def validate_host(value: str) -> str | None:
    cleaned = (value or "").strip()
    if not cleaned or cleaned.startswith("-") or not HOST_RE.match(cleaned):
        return None
    return cleaned


def _cutoff_iso(period: str) -> str | None:
    hours = PERIOD_HOURS.get(period)
    if hours is None:
        return None
    return (datetime.now(timezone.utc).astimezone() - timedelta(hours=hours)).isoformat(
        timespec="seconds"
    )


def _fetch_checks(conn: sqlite3.Connection, period: str) -> list[sqlite3.Row]:
    cutoff = _cutoff_iso(period)
    if cutoff:
        return conn.execute(
            "SELECT * FROM checks WHERE ts >= ? ORDER BY ts ASC", (cutoff,)
        ).fetchall()
    return conn.execute("SELECT * FROM checks ORDER BY ts ASC").fetchall()


def _fetch_traceroutes(
    conn: sqlite3.Connection, period: str, limit: int = 20
) -> list[sqlite3.Row]:
    cutoff = _cutoff_iso(period)
    if cutoff:
        return conn.execute(
            "SELECT * FROM traceroutes WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
            (cutoff, limit),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM traceroutes ORDER BY ts DESC LIMIT ?", (limit,)
    ).fetchall()


def _fetch_speedtests(conn: sqlite3.Connection, period: str) -> list[sqlite3.Row]:
    cutoff = _cutoff_iso(period)
    if cutoff:
        return conn.execute(
            "SELECT * FROM speed_tests WHERE ts >= ? AND download_mbps IS NOT NULL ORDER BY ts ASC",
            (cutoff,),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM speed_tests WHERE download_mbps IS NOT NULL ORDER BY ts ASC"
    ).fetchall()


def _downsample_rows(rows: list[sqlite3.Row], max_points: int = 360) -> list[dict[str, Any]]:
    if not rows:
        return []
    step = max(1, (len(rows) + max_points - 1) // max_points)
    out: list[dict[str, Any]] = []
    for i in range(0, len(rows), step):
        chunk = rows[i : i + step]
        # Při vzorkování zachováme nejhorší stav v daném okně, aby nezmizel žádný výpadek
        worst = chunk[0]
        severity = {"ok": 0, "degraded": 1, "dns_failure": 2, "local_network": 3, "isp_outage": 4}
        for r in chunk[1:]:
            if severity.get(r["status"], 0) >= severity.get(worst["status"], 0):
                worst = r
        dt = parse_iso(worst["ts"])
        out.append(
            {
                "ts_iso": worst["ts"],
                "ts": dt.timestamp(),
                "status": worst["status"],
                "gateway_avg_ms": worst["gateway_avg_ms"],
                "gateway_loss_pct": worst["gateway_loss_pct"] or 0.0,
                "external_avg_ms": worst["external_avg_ms"],
                "external_loss_pct": worst["external_loss_pct"] or 0.0,
                "dns_ok": bool(worst["dns_ok"]),
                "note": worst["note"] or "",
            }
        )
    return out


def _build_claim_texts(
    summary: dict[str, Any],
    period: str,
    customer: str,
    isp: str,
    address: str,
    gw_host: str,
    first_ts: str | None,
    last_ts: str | None,
    tr_count: int,
) -> tuple[str, str]:
    period_label = PERIOD_LABELS_CS.get(period, period)
    range_str = (
        f"{parse_iso(first_ts).strftime('%d.%m.%Y %H:%M')} – {parse_iso(last_ts).strftime('%d.%m.%Y %H:%M')}"
        if first_ts and last_ts
        else period_label
    )
    gw_avg = f"{summary['gw_avg_ms']:.1f} ms" if summary["gw_avg_ms"] is not None else "n/a"
    ext_avg = f"{summary['ext_avg_ms']:.1f} ms" if summary["ext_avg_ms"] is not None else "n/a"
    isp_cnt = len(summary["isp_incidents"])
    outage_cnt = len(summary["isp_outage_only"])
    local_cnt = len(summary["local_incidents"])
    downtime = format_duration(summary["total_downtime_s"])
    peak = (
        f"{summary['peak_hour']:02d}:00–{(summary['peak_hour'] + 1) % 24:02d}:00"
        if summary["peak_hour"] is not None
        else "nezjištěna"
    )

    lines = [
        f"Předmět: Reklamace nestabilního internetového připojení ({range_str})",
        "",
        "Dobrý den,",
        "",
        f"rád bych nahlásil opakované výpadky a degradaci internetového připojení"
        + (f" u poskytovatele {isp}" if isp else "")
        + ".",
        "",
    ]
    if customer or address:
        lines.append("Údaje přípojky:")
        if customer:
            lines.append(f"  - Zákazník: {customer}")
        if address:
            lines.append(f"  - Adresa / smlouva: {address}")
        lines.append("")

    lines.extend(
        [
            f"Shrnutí měření ({range_str}, celkem {summary['total_checks']} kontrol):",
            f"  - Dostupnost linky: {summary['availability_pct']:.2f} %",
            f"  - Incidenty mimo domácí síť (ISP / DNS / packet loss): {isp_cnt}× (z toho úplných výpadků ISP: {outage_cnt}×)",
            f"  - Celková doba problémů mimo LAN: {downtime}",
            f"  - Problémy domácí brány ({gw_host}): {local_cnt}× ({format_duration(summary['local_downtime_s'])})",
            f"  - Průměrná odezva: domácí brána {gw_avg} vs. externí cíle {ext_avg}",
            f"  - Nejčastější hodina výpadků: {peak}",
            f"  - Počet přiložených traceroute záznamů: {tr_count}",
            "",
            "Měření probíhalo sondou připojenou kabelem přímo k routeru (bez Wi-Fi). "
            "Domácí brána v době výpadků běžně odpovídala, problém tedy nevzniká v lokální síti.",
            "",
            "V příloze přikládám vygenerovaný PDF protokol s grafy, seznamem výpadků a výpisy traceroute. "
            "Prosím o prověření trasy a vyjádření k reklamaci.",
            "",
            "S pozdravem,",
            customer or "(jméno zákazníka)",
        ]
    )
    full_text = "\n".join(lines)

    short_text = (
        f"Dobrý den, reklamuji výpadky internetu ({range_str}). "
        f"Sonda připojená kabelem k routeru zaznamenala {isp_cnt}× problém mimo LAN "
        f"({outage_cnt}× úplný výpadek ISP, celkem {downtime}, dostupnost {summary['availability_pct']:.2f} %). "
        f"Router odpovídal (průměr {gw_avg}), nejčastěji kolem {peak}. "
        f"PDF protokol a traceroute mám připravené k odeslání. Prosím o prověření linky."
    )
    return full_text, short_text[:500]


def create_app(config_path: Path | None = None, db_override: Path | None = None) -> Flask:
    base_dir = Path(__file__).resolve().parent
    app = Flask(
        __name__,
        template_folder=str(base_dir / "templates"),
        static_folder=str(base_dir / "static"),
    )

    cfg = load_config(config_path)
    db_path = db_override if db_override else Path(cfg["db_path"])
    if not db_path.is_absolute():
        db_path = (base_dir / db_path).resolve()

    app.config["NETMON_CFG"] = cfg
    app.config["NETMON_DB"] = db_path
    probe_lock = threading.Lock()
    last_trace_holder = {"ts": -1e9}

    def get_conn() -> sqlite3.Connection:
        return init_db(app.config["NETMON_DB"])

    @app.route("/")
    def index() -> str:
        cur_cfg = app.config["NETMON_CFG"]
        gw_setting = cur_cfg.get("gateway", "auto")
        gw_ip = detect_default_gateway() if gw_setting == "auto" else gw_setting
        targets = cur_cfg.get("targets", [])
        wan_ip = targets[0]["host"] if targets else "1.1.1.1"
        dns_list = cur_cfg.get("dns_checks", [])
        dns_label = (
            dns_list[0].get("server") or "systémový DNS"
            if dns_list
            else "systémový DNS"
        )
        return render_template(
            "index.html",
            settings={
                "gateway": gw_ip or "auto",
                "wan_ip": wan_ip,
                "dns_label": dns_label,
                "interval_seconds": int(cur_cfg.get("interval_seconds", 30)),
                "db_name": app.config["NETMON_DB"].name,
            },
        )

    @app.route("/api/overview")
    def api_overview() -> Response:
        period = request.args.get("period", "24h")
        if period not in PERIOD_HOURS:
            period = "24h"

        conn = get_conn()
        rows = _fetch_checks(conn, period)
        latest = conn.execute("SELECT * FROM checks ORDER BY ts DESC LIMIT 1").fetchone()
        latest_dns = []
        latest_pings = []
        if latest:
            latest_dns = conn.execute(
                "SELECT * FROM dns_samples WHERE check_id = ? ORDER BY id ASC", (latest["id"],)
            ).fetchall()
            latest_pings = conn.execute(
                "SELECT * FROM ping_samples WHERE check_id = ? ORDER BY is_gateway DESC, id ASC",
                (latest["id"],),
            ).fetchall()
        traceroutes = _fetch_traceroutes(conn, period, limit=10)
        speedtests = _fetch_speedtests(conn, period)
        total_all_time = conn.execute("SELECT COUNT(*) FROM checks").fetchone()[0]
        conn.close()

        incidents = group_incidents(rows)
        summary = build_summary(rows, incidents)

        isp_problem_cnt = sum(1 for r in rows if r["status"] in ("isp_outage", "dns_failure", "degraded"))
        local_problem_cnt = sum(1 for r in rows if r["status"] == "local_network")
        total_problems = isp_problem_cnt + local_problem_cnt
        isp_share_pct = round(isp_problem_cnt * 100.0 / total_problems, 1) if total_problems else 0.0
        local_share_pct = round(100.0 - isp_share_pct, 1) if total_problems else 0.0

        status_counts: dict[str, int] = {}
        for r in rows:
            status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1

        now_ts = datetime.now(timezone.utc).astimezone().timestamp()
        if rows:
            ts_start = parse_iso(rows[0]["ts"]).timestamp()
            ts_end = parse_iso(rows[-1]["ts"]).timestamp()
        else:
            hours = PERIOD_HOURS.get(period) or 24
            ts_end = now_ts
            ts_start = now_ts - hours * 3600

        longest_inc = max(incidents, key=lambda i: i.duration_s) if incidents else None

        gw_setting = app.config["NETMON_CFG"].get("gateway", "auto")
        gw_ip = (
            latest["gateway_host"]
            if latest and latest["gateway_host"]
            else (detect_default_gateway() if gw_setting == "auto" else gw_setting)
        ) or "auto"
        targets = app.config["NETMON_CFG"].get("targets", [])
        wan_ip = targets[0]["host"] if targets else "1.1.1.1"

        dns_ok_now = bool(latest["dns_ok"]) if latest else True
        dns_latency_now = None
        for d in latest_dns:
            if d["latency_ms"] is not None:
                dns_latency_now = d["latency_ms"]
                break

        age_s = None
        if latest:
            age_s = max(0, int(round(now_ts - parse_iso(latest["ts"]).timestamp())))

        return jsonify(
            {
                "ok": True,
                "period": period,
                "period_label": PERIOD_LABELS_CS.get(period, period),
                "latest": {
                    "ts": latest["ts"],
                    "age_s": age_s,
                    "status": latest["status"],
                    "status_label": STATUS_LABELS_CS.get(latest["status"], latest["status"]),
                    "gateway_host": gw_ip,
                    "gateway_avg_ms": latest["gateway_avg_ms"],
                    "gateway_loss_pct": latest["gateway_loss_pct"],
                    "external_avg_ms": latest["external_avg_ms"],
                    "external_loss_pct": latest["external_loss_pct"],
                    "dns_ok": dns_ok_now,
                    "dns_latency_ms": dns_latency_now,
                    "note": latest["note"],
                    "pings": [dict(p) for p in latest_pings],
                    "dns": [dict(d) for d in latest_dns],
                }
                if latest
                else None,
                "packet_path": {
                    "gateway_ip": gw_ip,
                    "wan_ip": wan_ip,
                    "interval_seconds": int(app.config["NETMON_CFG"].get("interval_seconds", 30)),
                },
                "stats": {
                    "total_checks": summary["total_checks"],
                    "total_all_time": total_all_time,
                    "ok_count": summary["ok_count"],
                    "availability_pct": round(summary["availability_pct"], 2),
                    "isp_incidents_count": len(summary["isp_incidents"]),
                    "isp_outage_count": len(summary["isp_outage_only"]),
                    "local_incidents_count": len(summary["local_incidents"]),
                    "total_downtime_s": summary["total_downtime_s"],
                    "total_downtime_human": format_duration(summary["total_downtime_s"]),
                    "local_downtime_s": summary["local_downtime_s"],
                    "local_downtime_human": format_duration(summary["local_downtime_s"]),
                    "gw_avg_ms": round(summary["gw_avg_ms"], 2) if summary["gw_avg_ms"] is not None else None,
                    "ext_avg_ms": round(summary["ext_avg_ms"], 2) if summary["ext_avg_ms"] is not None else None,
                    "max_loss_pct": round(summary["max_loss_pct"], 1),
                    "isp_share_pct": isp_share_pct,
                    "local_share_pct": local_share_pct,
                    "total_problems": total_problems,
                    "verdict_title": summary["verdict_title"],
                    "verdict_text": summary["verdict_text"],
                    "hourly_isp": summary["hourly_isp"],
                    "hourly_local": summary["hourly_local"],
                    "peak_hour": summary["peak_hour"],
                    "status_counts": status_counts,
                    "traceroutes_count": len(traceroutes),
                    "speedtest_count": len(speedtests),
                    "speedtest_avg_mbps": (
                        round(sum(float(s["download_mbps"]) for s in speedtests) / len(speedtests), 1)
                        if speedtests
                        else None
                    ),
                    "ts_start": ts_start,
                    "ts_end": ts_end,
                    "longest_incident": {
                        "start": longest_inc.start.strftime("%d.%m.%Y %H:%M:%S"),
                        "duration": format_duration(longest_inc.duration_s),
                        "label": STATUS_LABELS_CS.get(longest_inc.status, longest_inc.status),
                    }
                    if longest_inc
                    else None,
                },
                "chart_points": _downsample_rows(rows, max_points=360),
                "incidents": [
                    {
                        "start_ts": inc.start.timestamp(),
                        "end_ts": inc.end.timestamp(),
                        "start_str": inc.start.strftime("%d.%m.%Y %H:%M:%S"),
                        "end_str": inc.end.strftime("%d.%m.%Y %H:%M:%S"),
                        "status": inc.status,
                        "status_label": STATUS_LABELS_CS.get(inc.status, inc.status),
                        "duration_s": inc.duration_s,
                        "duration_human": format_duration(inc.duration_s),
                        "samples": inc.samples,
                        "max_loss_pct": inc.max_loss_pct,
                        "note": inc.note,
                    }
                    for inc in reversed(incidents[-80:])
                ],
            }
        )

    @app.route("/api/probe/now", methods=["POST"])
    def api_probe_now() -> Response:
        if not probe_lock.acquire(blocking=False):
            return jsonify({"ok": False, "error": "Měření už právě probíhá."}), 409
        try:
            conn = get_conn()
            status, summary_line, new_tr = perform_check(
                conn, app.config["NETMON_CFG"], last_trace_holder["ts"]
            )
            last_trace_holder["ts"] = new_tr
            conn.close()
            return jsonify(
                {
                    "ok": True,
                    "status": status,
                    "status_label": STATUS_LABELS_CS.get(status, status),
                    "summary": summary_line,
                }
            )
        finally:
            probe_lock.release()

    @app.route("/api/events")
    def api_events() -> Response:
        period = request.args.get("period", "7d")
        if period not in PERIOD_HOURS:
            period = "7d"
        status_filter = request.args.get("status", "all")
        search = (request.args.get("search") or "").strip().lower()

        conn = get_conn()
        rows = _fetch_checks(conn, period)
        traceroutes = _fetch_traceroutes(conn, period, limit=25)
        conn.close()

        incidents = list(reversed(group_incidents(rows)))
        filtered = []
        for inc in incidents:
            if status_filter != "all" and inc.status != status_filter:
                continue
            label = STATUS_LABELS_CS.get(inc.status, inc.status)
            if search and search not in inc.note.lower() and search not in label.lower():
                continue
            filtered.append(
                {
                    "start_str": inc.start.strftime("%d.%m.%Y %H:%M:%S"),
                    "end_str": inc.end.strftime("%d.%m.%Y %H:%M:%S"),
                    "duration_human": format_duration(inc.duration_s),
                    "status": inc.status,
                    "status_label": label,
                    "samples": inc.samples,
                    "max_loss_pct": inc.max_loss_pct,
                    "note": inc.note,
                }
            )

        return jsonify(
            {
                "ok": True,
                "incidents": filtered[:200],
                "total_incidents": len(filtered),
                "traceroutes": [
                    {
                        "ts": parse_iso(t["ts"]).strftime("%d.%m.%Y %H:%M:%S"),
                        "target": t["target"],
                        "trigger_status": t["trigger_status"],
                        "trigger_label": STATUS_LABELS_CS.get(
                            t["trigger_status"], t["trigger_status"]
                        ),
                        "output": t["output"],
                    }
                    for t in traceroutes
                ],
            }
        )

    @app.route("/api/tests/ping", methods=["POST"])
    def api_test_ping() -> Response:
        payload = request.get_json(silent=True) or {}
        raw_target = str(payload.get("target") or "1.1.1.1")
        target = validate_host(raw_target)
        if not target:
            return jsonify({"ok": False, "error": "Neplatná IP adresa nebo doména."}), 400
        try:
            count = max(1, min(20, int(payload.get("count", 5))))
        except (TypeError, ValueError):
            count = 5

        res = run_ping(target, target, count=count, timeout_s=2)
        return jsonify(
            {
                "ok": True,
                "target": res.host,
                "sent": res.sent,
                "received": res.received,
                "loss_pct": res.loss_pct,
                "min_ms": res.min_ms,
                "avg_ms": res.avg_ms,
                "max_ms": res.max_ms,
                "reachable": res.reachable,
                "error": res.error,
            }
        )

    @app.route("/api/tests/traceroute", methods=["POST"])
    def api_test_traceroute() -> Response:
        payload = request.get_json(silent=True) or {}
        raw_target = str(payload.get("target") or "1.1.1.1")
        target = validate_host(raw_target)
        if not target:
            return jsonify({"ok": False, "error": "Neplatná IP adresa nebo doména."}), 400
        try:
            max_hops = max(4, min(20, int(payload.get("max_hops", 12))))
        except (TypeError, ValueError):
            max_hops = 12

        output = run_traceroute(target, max_hops=max_hops)
        return jsonify({"ok": True, "target": target, "max_hops": max_hops, "output": output})

    @app.route("/api/tests/dns", methods=["POST"])
    def api_test_dns() -> Response:
        payload = request.get_json(silent=True) or {}
        domain = validate_host(str(payload.get("domain") or "seznam.cz"))
        if not domain:
            return jsonify({"ok": False, "error": "Neplatná doména."}), 400
        checks = [
            ("Systémový DNS", None),
            ("Cloudflare (1.1.1.1)", "1.1.1.1"),
            ("Google (8.8.8.8)", "8.8.8.8"),
        ]
        results = []
        for name, server in checks:
            r = run_dns_check(name, domain, server=server, timeout_s=3)
            results.append(
                {
                    "name": r.name,
                    "server": r.server or "systémový",
                    "ok": r.ok,
                    "latency_ms": r.latency_ms,
                    "error": r.error,
                }
            )
        return jsonify({"ok": True, "domain": domain, "results": results})

    @app.route("/api/tests/speed", methods=["POST"])
    def api_test_speed() -> Response:
        cur_cfg = app.config["NETMON_CFG"]
        url = str(cur_cfg.get("speedtest_url", "https://speed.cloudflare.com/__down?bytes=10000000"))
        timeout_s = int(cur_cfg.get("speedtest_timeout_seconds", 20))
        mbps, nbytes, dur, err = run_speedtest(url, timeout_s=timeout_s)
        if mbps is not None:
            conn = get_conn()
            conn.execute(
                """
                INSERT INTO speed_tests (ts, download_mbps, bytes_downloaded, duration_s, error)
                VALUES (?, ?, ?, ?, NULL)
                """,
                (datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"), mbps, nbytes, dur),
            )
            conn.commit()
            conn.close()
        return jsonify(
            {
                "ok": err is None,
                "download_mbps": mbps,
                "bytes_downloaded": nbytes,
                "duration_s": dur,
                "error": err,
            }
        )

    @app.route("/api/report/summary")
    def api_report_summary() -> Response:
        period = request.args.get("period", "7d")
        if period not in PERIOD_HOURS:
            period = "7d"
        customer = (request.args.get("customer") or "").strip()
        isp = (request.args.get("isp") or "").strip()
        address = (request.args.get("address") or "").strip()

        conn = get_conn()
        rows = _fetch_checks(conn, period)
        traceroutes = _fetch_traceroutes(conn, period, limit=8)
        conn.close()

        incidents = group_incidents(rows)
        summary = build_summary(rows, incidents)
        gw_setting = app.config["NETMON_CFG"].get("gateway", "auto")
        gw_host = (
            rows[-1]["gateway_host"]
            if rows and rows[-1]["gateway_host"]
            else (detect_default_gateway() if gw_setting == "auto" else gw_setting)
        ) or "auto"

        full_text, short_text = _build_claim_texts(
            summary=summary,
            period=period,
            customer=customer,
            isp=isp,
            address=address,
            gw_host=gw_host,
            first_ts=rows[0]["ts"] if rows else None,
            last_ts=rows[-1]["ts"] if rows else None,
            tr_count=len(traceroutes),
        )
        return jsonify(
            {
                "ok": True,
                "period": period,
                "verdict_title": summary["verdict_title"],
                "verdict_text": summary["verdict_text"],
                "availability_pct": round(summary["availability_pct"], 2),
                "isp_incidents_count": len(summary["isp_incidents"]),
                "isp_outage_count": len(summary["isp_outage_only"]),
                "downtime_human": format_duration(summary["total_downtime_s"]),
                "full_text": full_text,
                "short_text": short_text,
                "traceroutes": [
                    {
                        "ts": parse_iso(t["ts"]).strftime("%d.%m.%Y %H:%M:%S"),
                        "target": t["target"],
                        "trigger_label": STATUS_LABELS_CS.get(
                            t["trigger_status"], t["trigger_status"]
                        ),
                        "output": t["output"],
                    }
                    for t in traceroutes
                ],
            }
        )

    @app.route("/api/report/csv")
    def api_report_csv() -> Response:
        period = request.args.get("period", "7d")
        if period not in PERIOD_HOURS:
            period = "7d"
        conn = get_conn()
        rows = _fetch_checks(conn, period)
        conn.close()

        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";")
        writer.writerow(
            [
                "cas",
                "stav",
                "popis_stavu",
                "brana_ip",
                "brana_ms",
                "brana_loss_pct",
                "externi_ms",
                "externi_loss_pct",
                "dns_ok",
                "poznamka",
            ]
        )
        for r in rows:
            writer.writerow(
                [
                    r["ts"],
                    r["status"],
                    STATUS_LABELS_CS.get(r["status"], r["status"]),
                    r["gateway_host"] or "",
                    r["gateway_avg_ms"] if r["gateway_avg_ms"] is not None else "",
                    r["gateway_loss_pct"] if r["gateway_loss_pct"] is not None else "",
                    r["external_avg_ms"] if r["external_avg_ms"] is not None else "",
                    r["external_loss_pct"] if r["external_loss_pct"] is not None else "",
                    "OK" if r["dns_ok"] else "FAIL",
                    r["note"] or "",
                ]
            )
        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        return Response(
            csv_bytes,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="netmon-{period}.csv"'},
        )

    @app.route("/api/report/pdf")
    def api_report_pdf() -> Response:
        period = request.args.get("period", "7d")
        days = PERIOD_DAYS_FOR_PDF.get(period, 7)
        customer = (request.args.get("customer") or "").strip() or None
        isp = (request.args.get("isp") or "").strip() or None
        address = (request.args.get("address") or "").strip() or None

        tmp_fd, tmp_name = tempfile.mkstemp(prefix="netmon-report-", suffix=".pdf")
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)

        build_pdf_report(
            db_path=app.config["NETMON_DB"],
            out_path=tmp_path,
            days=days,
            customer=customer,
            isp=isp,
            address=address,
        )
        data = tmp_path.read_bytes()
        tmp_path.unlink(missing_ok=True)
        return send_file(
            io.BytesIO(data),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"reklamace-internetu-{period}.pdf",
        )

    return app


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live webový dashboard pro netmon-sondu.")
    parser.add_argument("--config", type=Path, default=Path("config.json"), help="Cesta k config.json.")
    parser.add_argument("--db", type=Path, default=None, help="Přepsat cestu k SQLite databázi.")
    parser.add_argument("--host", type=str, default="0.0.0.0", help="IP rozhraní (výchozí: 0.0.0.0).")
    parser.add_argument("--port", type=int, default=8080, help="Port webového serveru (výchozí: 8080).")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    app = create_app(config_path=args.config, db_override=args.db)
    print(
        f"Spouštím live dashboard netmon-sonda na http://{args.host}:{args.port} "
        f"(db={app.config['NETMON_DB']})",
        flush=True,
    )
    app.run(host=args.host, port=args.port, debug=False, threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
