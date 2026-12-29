#!/usr/bin/env python3
"""
report.py – Generátor přehledného PDF reportu stability internetu pro reklamaci u ISP.

Načte nasbíraná data z SQLite databáze (vytvořené pomocí netmon.py), vyhodnotí
výpadky a oddělí chybu domácí sítě od chyby poskytovatele (ISP). Výsledkem je
čistý PDF protokol s grafy, tabulkou výpadků a technickou přílohou traceroute.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Zabrání chybám při spuštění pod systemd / read-only home adresářem
if "MPLCONFIGDIR" not in os.environ:
    os.environ["MPLCONFIGDIR"] = str(Path(tempfile.gettempdir()) / "netmon-mpl-cache")

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from fpdf import FPDF

STATUS_LABELS_CS = {
    "ok": "V pořádku",
    "local_network": "Lokální síť (router / kabel)",
    "isp_outage": "Výpadek ISP (mimo domácí síť)",
    "dns_failure": "Výpadek DNS",
    "degraded": "Degradace / ztrátovost",
}

FONT_CANDIDATES = [
    (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    ),
    (
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    ),
    (
        "/usr/share/fonts/truetype/lato/Lato-Regular.ttf",
        "/usr/share/fonts/truetype/lato/Lato-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    ),
]


@dataclass
class Incident:
    start: datetime
    end: datetime
    status: str
    samples: int
    duration_s: float
    note: str
    max_loss_pct: float


def find_fonts() -> tuple[str, str, str]:
    """Najde systémové TTF fonty s podporou české diakritiky."""
    for reg, bold, mono in FONT_CANDIDATES:
        if Path(reg).exists() and Path(bold).exists():
            mono_path = mono if Path(mono).exists() else reg
            return reg, bold, mono_path
    raise FileNotFoundError(
        "Nenalezen žádný TTF font s českou diakritikou. "
        "Nainstalujte balíček fonts-dejavu-core (sudo apt install fonts-dejavu-core)."
    )


def parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours} h {minutes} min"
    if minutes > 0:
        return f"{minutes} min {secs} s"
    return f"{secs} s"


def group_incidents(rows: list[sqlite3.Row], default_interval_s: float = 30.0) -> list[Incident]:
    """Sloučí po sobě jdoucí problematická měření do ucelených incidentů."""
    incidents: list[Incident] = []
    if not rows:
        return incidents

    # Odhadneme typický interval mezi vzorky z mediánu rozdílů
    deltas: list[float] = []
    parsed_times = [parse_iso(r["ts"]) for r in rows]
    for i in range(1, min(len(parsed_times), 500)):
        diff = (parsed_times[i] - parsed_times[i - 1]).total_seconds()
        if 1 <= diff <= 600:
            deltas.append(diff)
    interval_s = sorted(deltas)[len(deltas) // 2] if deltas else default_interval_s

    cur_start: datetime | None = None
    cur_end: datetime | None = None
    cur_status: str | None = None
    cur_samples = 0
    cur_note = ""
    cur_max_loss = 0.0

    def _flush() -> None:
        nonlocal cur_start, cur_end, cur_status, cur_samples, cur_note, cur_max_loss
        if cur_start is not None and cur_end is not None and cur_status is not None:
            dur = (cur_end - cur_start).total_seconds() + interval_s
            incidents.append(
                Incident(
                    start=cur_start,
                    end=cur_end + timedelta(seconds=interval_s),
                    status=cur_status,
                    samples=cur_samples,
                    duration_s=dur,
                    note=cur_note,
                    max_loss_pct=cur_max_loss,
                )
            )
        cur_start = cur_end = None
        cur_status = None
        cur_samples = 0
        cur_note = ""
        cur_max_loss = 0.0

    for row, dt in zip(rows, parsed_times):
        status = row["status"]
        loss = max(row["external_loss_pct"] or 0.0, row["gateway_loss_pct"] or 0.0)
        if status == "ok":
            _flush()
            continue

        if (
            cur_status == status
            and cur_end is not None
            and (dt - cur_end).total_seconds() <= max(interval_s * 3.0, 120.0)
        ):
            cur_end = dt
            cur_samples += 1
            cur_max_loss = max(cur_max_loss, loss)
        else:
            _flush()
            cur_start = dt
            cur_end = dt
            cur_status = status
            cur_samples = 1
            cur_note = row["note"] or ""
            cur_max_loss = loss

    _flush()
    return incidents


def build_summary(rows: list[sqlite3.Row], incidents: list[Incident]) -> dict[str, Any]:
    total = len(rows)
    ok_count = sum(1 for r in rows if r["status"] == "ok")
    isp_incidents = [i for i in incidents if i.status in ("isp_outage", "dns_failure", "degraded")]
    local_incidents = [i for i in incidents if i.status == "local_network"]
    isp_outage_only = [i for i in incidents if i.status == "isp_outage"]

    gw_vals = [r["gateway_avg_ms"] for r in rows if r["gateway_avg_ms"] is not None]
    ext_vals = [r["external_avg_ms"] for r in rows if r["external_avg_ms"] is not None]
    ext_losses = [r["external_loss_pct"] for r in rows if r["external_loss_pct"] is not None]

    total_downtime_s = sum(i.duration_s for i in isp_incidents)
    local_downtime_s = sum(i.duration_s for i in local_incidents)
    availability_pct = (ok_count * 100.0 / total) if total else 100.0

    # Rozložení problémů podle hodiny dne
    hourly_counts = [0] * 24
    hourly_isp = [0] * 24
    hourly_local = [0] * 24
    for r in rows:
        if r["status"] == "ok":
            continue
        hr = parse_iso(r["ts"]).hour
        hourly_counts[hr] += 1
        if r["status"] == "local_network":
            hourly_local[hr] += 1
        else:
            hourly_isp[hr] += 1

    peak_hour = max(range(24), key=lambda h: hourly_isp[h]) if any(hourly_isp) else None

    if total == 0:
        verdict_title = "Nedostatek dat"
        verdict_color = (100, 116, 139)
        verdict_text = "V databázi zatím nejsou žádná měření pro zvolené období."
    elif isp_outage_only or sum(i.duration_s for i in isp_incidents) >= 120:
        verdict_title = "Problém na straně poskytovatele internetu (ISP)"
        verdict_color = (185, 28, 28)
        gw_info = (
            f"Průměrná odezva domácího routeru byla {sum(gw_vals) / len(gw_vals):.1f} ms. "
            if gw_vals
            else ""
        )
        peak_info = (
            f" Nejčastěji se potíže projevovaly kolem {peak_hour:02d}:00–{(peak_hour + 1) % 24:02d}:00."
            if peak_hour is not None
            else ""
        )
        verdict_text = (
            f"Měření prokázalo {len(isp_incidents)} incidentů mimo domácí síť "
            f"(z toho {len(isp_outage_only)} úplných výpadků ISP) v celkové délce "
            f"{format_duration(total_downtime_s)}. {gw_info}"
            f"Domácí brána v době těchto výpadků odpovídala – chyba tedy nevznikala "
            f"na lokálním routeru ani kabeláži.{peak_info}"
        )
    elif local_incidents:
        verdict_title = "Pravděpodobná chyba v domácí síti"
        verdict_color = (194, 65, 12)
        verdict_text = (
            f"Většina zachycených problémů ({len(local_incidents)} incidentů, "
            f"{format_duration(local_downtime_s)}) se týkala nedostupnosti domácí brány "
            f"(routeru). Doporučujeme nejdříve zkontrolovat ethernetový kabel, napájení "
            f"nebo nastavení routeru."
        )
    else:
        verdict_title = "Připojení bylo ve sledovaném období stabilní"
        verdict_color = (21, 128, 61)
        verdict_text = (
            "Ve sledovaném období nebyly zaznamenány žádné významné výpadky ani "
            "dlouhodobá ztrátovost paketů na straně poskytovatele ani v domácí síti."
        )

    return {
        "total_checks": total,
        "ok_count": ok_count,
        "availability_pct": availability_pct,
        "isp_incidents": isp_incidents,
        "isp_outage_only": isp_outage_only,
        "local_incidents": local_incidents,
        "total_downtime_s": total_downtime_s,
        "local_downtime_s": local_downtime_s,
        "gw_avg_ms": (sum(gw_vals) / len(gw_vals)) if gw_vals else None,
        "ext_avg_ms": (sum(ext_vals) / len(ext_vals)) if ext_vals else None,
        "max_loss_pct": max(ext_losses) if ext_losses else 0.0,
        "hourly_isp": hourly_isp,
        "hourly_local": hourly_local,
        "peak_hour": peak_hour,
        "verdict_title": verdict_title,
        "verdict_color": verdict_color,
        "verdict_text": verdict_text,
    }


def generate_timeline_chart(rows: list[sqlite3.Row], out_path: Path) -> bool:
    """Vykreslí graf odezvy (brána vs. internet) a ztrátovosti paketů."""
    if not rows:
        return False

    # Pro velmi dlouhá měření rovnoměrně vzorkujeme, aby byl graf rychlý a čitelný
    step = max(1, len(rows) // 1200)
    sampled = rows[::step]

    times = [parse_iso(r["ts"]) for r in sampled]
    gw_ms = [r["gateway_avg_ms"] if r["gateway_avg_ms"] is not None else float("nan") for r in sampled]
    ext_ms = [r["external_avg_ms"] if r["external_avg_ms"] is not None else float("nan") for r in sampled]
    loss = [r["external_loss_pct"] if r["external_loss_pct"] is not None else 0.0 for r in sampled]

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(8.2, 4.1), sharex=True, gridspec_kw={"height_ratios": [2.2, 1]}
    )
    fig.patch.set_facecolor("white")

    ax1.plot(times, ext_ms, color="#2563eb", linewidth=0.95, label="Externí cíle (1.1.1.1 / 8.8.8.8 / Seznam)")
    ax1.plot(times, gw_ms, color="#16a34a", linewidth=0.9, label="Domácí brána (router)")
    ax1.set_ylabel("Odezva [ms]", fontsize=8.5, color="#334155")
    ax1.set_title("Průběh odezvy a ztrátovosti paketů", fontsize=10, fontweight="bold", color="#0f172a", pad=8)
    ax1.grid(True, linestyle="--", alpha=0.35, color="#94a3b8")
    ax1.legend(loc="upper right", fontsize=7.5, frameon=True, facecolor="white", edgecolor="#e2e8f0")
    ax1.tick_params(labelsize=7.5, colors="#475569")
    ax1.set_ylim(bottom=0)

    ax2.fill_between(times, loss, color="#dc2626", alpha=0.35, step="mid")
    ax2.plot(times, loss, color="#b91c1c", linewidth=0.8)
    ax2.set_ylabel("Ztráta [%]", fontsize=8.5, color="#334155")
    ax2.set_ylim(0, 105)
    ax2.grid(True, linestyle="--", alpha=0.35, color="#94a3b8")
    ax2.tick_params(labelsize=7.5, colors="#475569")

    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m.\n%H:%M"))
    fig.tight_layout(pad=1.0)
    fig.savefig(out_path, dpi=160, bbox_inches="tight")
    plt.close(fig)
    return True


def generate_hourly_chart(summary: dict[str, Any], out_path: Path) -> bool:
    """Vykreslí sloupcový graf rozložení problémů podle hodiny dne (0–23 h)."""
    hours = list(range(24))
    isp = summary["hourly_isp"]
    local = summary["hourly_local"]

    fig, ax = plt.subplots(figsize=(8.2, 2.5))
    fig.patch.set_facecolor("white")

    ax.bar(hours, isp, color="#dc2626", label="Problémy na straně ISP / DNS / packet loss", width=0.72)
    ax.bar(hours, local, bottom=isp, color="#f59e0b", label="Nedostupná domácí brána (router)", width=0.72)
    ax.set_xticks(hours)
    ax.set_xticklabels([f"{h:02d}" for h in hours], fontsize=7.5, color="#475569")
    ax.set_xlabel("Hodina dne", fontsize=8.5, color="#334155")
    ax.set_ylabel("Počet vadných měření", fontsize=8.5, color="#334155")
    ax.set_title("Rozložení výpadků podle hodiny dne (odhalení večerního přetížení)", fontsize=10, fontweight="bold", color="#0f172a", pad=8)
    ax.grid(True, axis="y", linestyle="--", alpha=0.35, color="#94a3b8")
    ax.legend(loc="upper left", fontsize=7.5, frameon=True, facecolor="white", edgecolor="#e2e8f0")
    ax.tick_params(axis="y", labelsize=7.5, colors="#475569")

    if not any(isp) and not any(local):
        ax.set_ylim(0, 5)
        ax.text(11.5, 2.5, "Žádné výpadky ve sledovaném období", ha="center", va="center", color="#15803d", fontsize=9)

    fig.tight_layout(pad=0.9)
    fig.savefig(out_path, dpi=160, bbox_inches="tight")
    plt.close(fig)
    return True


class ClaimReportPDF(FPDF):
    def __init__(self, reg_font: str, bold_font: str, mono_font: str) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.set_auto_page_break(auto=True, margin=14)
        self.add_font("Sans", "", reg_font)
        self.add_font("Sans", "B", bold_font)
        self.add_font("Mono", "", mono_font)

    def footer(self) -> None:
        self.set_y(-11)
        self.set_font("Sans", "", 7.5)
        self.set_text_color(100, 116, 139)
        self.cell(0, 6, f"Generováno sondou netmon-sonda  •  Strana {self.page_no()}/{{nb}}", align="C")


def _draw_kpi_card(
    pdf: ClaimReportPDF, x: float, y: float, w: float, h: float, label: str, value: str, sub: str = ""
) -> None:
    pdf.set_fill_color(248, 250, 252)
    pdf.set_draw_color(226, 232, 240)
    pdf.rect(x, y, w, h, style="DF")
    pdf.set_xy(x + 2.5, y + 2.2)
    pdf.set_font("Sans", "", 7.2)
    pdf.set_text_color(100, 116, 139)
    pdf.cell(w - 5, 4, label)
    pdf.set_xy(x + 2.5, y + 6.5)
    pdf.set_font("Sans", "B", 11.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(w - 5, 6, value)
    if sub:
        pdf.set_xy(x + 2.5, y + 13)
        pdf.set_font("Sans", "", 6.8)
        pdf.set_text_color(71, 85, 105)
        pdf.cell(w - 5, 4, sub)


def build_pdf_report(
    db_path: Path,
    out_path: Path,
    days: int = 7,
    customer: str | None = None,
    isp: str | None = None,
    address: str | None = None,
    max_incidents: int = 60,
    max_traceroutes: int = 8,
) -> dict[str, Any]:
    """Vytvoří kompletní PDF report a vrátí souhrnné statistiky."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    if days > 0:
        cutoff = (datetime.now(timezone.utc).astimezone() - timedelta(days=days)).isoformat(
            timespec="seconds"
        )
        rows = conn.execute("SELECT * FROM checks WHERE ts >= ? ORDER BY ts ASC", (cutoff,)).fetchall()
        traceroutes = conn.execute(
            "SELECT * FROM traceroutes WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
            (cutoff, max_traceroutes),
        ).fetchall()
        speedtests = conn.execute(
            "SELECT * FROM speed_tests WHERE ts >= ? AND download_mbps IS NOT NULL ORDER BY ts ASC",
            (cutoff,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM checks ORDER BY ts ASC").fetchall()
        traceroutes = conn.execute(
            "SELECT * FROM traceroutes ORDER BY ts DESC LIMIT ?", (max_traceroutes,)
        ).fetchall()
        speedtests = conn.execute(
            "SELECT * FROM speed_tests WHERE download_mbps IS NOT NULL ORDER BY ts ASC"
        ).fetchall()

    conn.close()

    incidents = group_incidents(rows)
    summary = build_summary(rows, incidents)

    period_str = (
        f"{parse_iso(rows[0]['ts']).strftime('%d.%m.%Y %H:%M')} – "
        f"{parse_iso(rows[-1]['ts']).strftime('%d.%m.%Y %H:%M')}"
        if rows
        else f"Posledních {days} dní (žádná data)"
    )

    reg_font, bold_font, mono_font = find_fonts()
    pdf = ClaimReportPDF(reg_font, bold_font, mono_font)
    pdf.alias_nb_pages()
    pdf.add_page()

    # Záhlaví dokumentu
    pdf.set_fill_color(15, 23, 42)
    pdf.rect(0, 0, 210, 28, style="F")
    pdf.set_xy(12, 6)
    pdf.set_font("Sans", "B", 16)
    pdf.set_text_color(255, 255, 255)
    pdf.cell(186, 8, "Protokol o měření stability internetu")
    pdf.set_xy(12, 15)
    pdf.set_font("Sans", "", 9.2)
    pdf.set_text_color(203, 213, 225)
    pdf.cell(186, 6, f"Sledované období: {period_str}  •  Celkem měření: {summary['total_checks']}")

    y = 33
    meta_parts = []
    if customer:
        meta_parts.append(f"Zákazník: {customer}")
    if isp:
        meta_parts.append(f"Poskytovatel (ISP): {isp}")
    if address:
        meta_parts.append(f"Přípojka / adresa: {address}")
    if meta_parts:
        pdf.set_xy(12, y)
        pdf.set_font("Sans", "", 8.6)
        pdf.set_text_color(51, 65, 85)
        pdf.multi_cell(186, 4.8, "  |  ".join(meta_parts))
        y = pdf.get_y() + 2

    # Verdikt box
    vr, vg, vb = summary["verdict_color"]
    pdf.set_fill_color(248, 250, 252)
    pdf.set_draw_color(vr, vg, vb)
    pdf.set_line_width(0.6)
    box_h = 24
    pdf.rect(12, y, 186, box_h, style="DF")
    pdf.set_fill_color(vr, vg, vb)
    pdf.rect(12, y, 2.5, box_h, style="F")
    pdf.set_line_width(0.2)

    pdf.set_xy(17.5, y + 2.5)
    pdf.set_font("Sans", "B", 10.5)
    pdf.set_text_color(vr, vg, vb)
    pdf.cell(178, 5.5, summary["verdict_title"])
    pdf.set_xy(17.5, y + 8.5)
    pdf.set_font("Sans", "", 8.4)
    pdf.set_text_color(30, 41, 59)
    pdf.multi_cell(178, 4.2, summary["verdict_text"])
    y = y + box_h + 4.5

    # KPI karty
    card_w = 44.2
    gap = 3.06
    gw_text = f"{summary['gw_avg_ms']:.1f} ms" if summary["gw_avg_ms"] is not None else "n/a"
    ext_text = f"{summary['ext_avg_ms']:.1f} ms" if summary["ext_avg_ms"] is not None else "n/a"

    _draw_kpi_card(
        pdf,
        12,
        y,
        card_w,
        19,
        "Dostupnost linky",
        f"{summary['availability_pct']:.2f} %",
        f"{summary['ok_count']} / {summary['total_checks']} OK",
    )
    _draw_kpi_card(
        pdf,
        12 + card_w + gap,
        y,
        card_w,
        19,
        "Incidenty mimo LAN",
        f"{len(summary['isp_incidents'])}x",
        f"Úplné výpadky: {len(summary['isp_outage_only'])}x",
    )
    _draw_kpi_card(
        pdf,
        12 + 2 * (card_w + gap),
        y,
        card_w,
        19,
        "Celková doba potíží",
        format_duration(summary["total_downtime_s"]),
        f"Lokální síť: {format_duration(summary['local_downtime_s'])}",
    )
    _draw_kpi_card(
        pdf,
        12 + 3 * (card_w + gap),
        y,
        card_w,
        19,
        "Průměrná odezva",
        ext_text,
        f"Domácí brána: {gw_text}",
    )
    y += 23

    # Grafy
    with tempfile.TemporaryDirectory() as tmpdir:
        timeline_png = Path(tmpdir) / "timeline.png"
        hourly_png = Path(tmpdir) / "hourly.png"

        if generate_timeline_chart(rows, timeline_png):
            pdf.image(str(timeline_png), x=12, y=y, w=186)
            y += 95

        if generate_hourly_chart(summary, hourly_png):
            pdf.image(str(hourly_png), x=12, y=y, w=186)
            y += 59

    # Metodika
    pdf.set_xy(12, max(y, 240))
    pdf.set_font("Sans", "B", 8.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(186, 5, "Metodika měření")
    pdf.set_xy(12, pdf.get_y() + 5)
    pdf.set_font("Sans", "", 7.6)
    pdf.set_text_color(71, 85, 105)
    pdf.multi_cell(
        186,
        3.8,
        "Sonda byla připojena kabelem přímo k routeru a v pravidelných intervalech testovala: "
        "(1) ICMP ping na výchozí bránu (vyloučení závady domácí sítě/Wi-Fi), "
        "(2) ICMP ping na nezávislé externí servery (1.1.1.1, 8.8.8.8, seznam.cz), "
        "(3) překlad DNS dotazů a (4) diagnostiku trasy pomocí traceroute při zachyceném výpadku.",
    )

    # Strana 2: Přehled incidentů
    pdf.add_page()
    pdf.set_font("Sans", "B", 13)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(186, 8, "Přehled zaznamenaných výpadků a incidentů", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)

    if not incidents:
        pdf.set_font("Sans", "", 9.2)
        pdf.set_text_color(21, 128, 61)
        pdf.cell(186, 8, "Ve sledovaném období nebyly zaznamenány žádné incidenty.", new_x="LMARGIN", new_y="NEXT")
    else:
        col_w = [29, 29, 17, 42, 13, 56]
        headers = ["Začátek", "Konec", "Trvání", "Typ problému", "Ztráta", "Poznámka"]
        pdf.set_fill_color(226, 232, 240)
        pdf.set_font("Sans", "B", 7.8)
        pdf.set_text_color(15, 23, 42)
        for w, h_txt in zip(col_w, headers):
            pdf.cell(w, 7, h_txt, border=1, fill=True)
        pdf.ln()

        pdf.set_font("Sans", "", 7.1)
        for idx, inc in enumerate(incidents[:max_incidents]):
            if pdf.get_y() > 268:
                pdf.add_page()
                pdf.set_fill_color(226, 232, 240)
                pdf.set_font("Sans", "B", 7.8)
                for w, h_txt in zip(col_w, headers):
                    pdf.cell(w, 7, h_txt, border=1, fill=True)
                pdf.ln()
                pdf.set_font("Sans", "", 7.1)

            if inc.status == "isp_outage":
                pdf.set_fill_color(254, 242, 242)
            elif inc.status == "local_network":
                pdf.set_fill_color(255, 247, 237)
            else:
                pdf.set_fill_color(255 if idx % 2 == 0 else 248, 255 if idx % 2 == 0 else 250, 255 if idx % 2 == 0 else 252)

            note_short = inc.note
            while len(note_short) > 3 and pdf.get_string_width(note_short) > (col_w[5] - 3):
                note_short = note_short[:-2].rstrip() + "…"
            vals = [
                inc.start.strftime("%d.%m.%Y %H:%M:%S"),
                inc.end.strftime("%d.%m.%Y %H:%M:%S"),
                format_duration(inc.duration_s),
                STATUS_LABELS_CS.get(inc.status, inc.status),
                f"{inc.max_loss_pct:.0f} %",
                note_short,
            ]
            pdf.set_text_color(30, 41, 59)
            for w, val in zip(col_w, vals):
                pdf.cell(w, 6, val, border=1, fill=True)
            pdf.ln()

        if len(incidents) > max_incidents:
            pdf.ln(2)
            pdf.set_font("Sans", "", 7.6)
            pdf.set_text_color(100, 116, 139)
            pdf.cell(
                186,
                5,
                f"Zobrazeno prvních {max_incidents} z celkem {len(incidents)} incidentů (všechny jsou započítány v souhrnu).",
            )

    # Volitelná sekce speedtestů
    if speedtests:
        pdf.ln(6)
        pdf.set_font("Sans", "B", 11.5)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(186, 7, "Naměřená rychlost stahování (speedtest)", new_x="LMARGIN", new_y="NEXT")
        mbps_vals = [float(r["download_mbps"]) for r in speedtests]
        pdf.set_font("Sans", "", 8.6)
        pdf.set_text_color(51, 65, 85)
        pdf.cell(
            186,
            6,
            f"Počet testů: {len(mbps_vals)}  •  Průměr: {sum(mbps_vals) / len(mbps_vals):.1f} Mbit/s  •  "
            f"Min: {min(mbps_vals):.1f} Mbit/s  •  Max: {max(mbps_vals):.1f} Mbit/s",
            new_x="LMARGIN",
            new_y="NEXT",
        )

    # Technická příloha: Traceroute
    if traceroutes:
        pdf.ln(7)
        if pdf.get_y() > 210:
            pdf.add_page()
        pdf.set_font("Sans", "B", 13)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(186, 8, "Technická příloha – záznamy traceroute při výpadku", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Sans", "", 8.0)
        pdf.set_text_color(71, 85, 105)
        pdf.multi_cell(
            186,
            4.2,
            "Následující výpisy ukazují konkrétní síťové uzly (IP adresy), na kterých se provoz "
            "zastavil mimo lokální síť zákazníka. Slouží jako podklad pro síťového technika ISP.",
        )
        pdf.ln(2)

        for tr in traceroutes:
            if pdf.get_y() > 235:
                pdf.add_page()
            ts_fmt = parse_iso(tr["ts"]).strftime("%d.%m.%Y %H:%M:%S")
            status_label = STATUS_LABELS_CS.get(tr["trigger_status"], tr["trigger_status"])
            pdf.set_font("Sans", "B", 8.2)
            pdf.set_text_color(15, 23, 42)
            pdf.cell(186, 5.5, f"{ts_fmt}  •  cíl: {tr['target']}  •  stav: {status_label}", new_x="LMARGIN", new_y="NEXT")

            pdf.set_fill_color(241, 245, 249)
            pdf.set_font("Mono", "", 6.8)
            pdf.set_text_color(30, 41, 59)
            lines = [ln[:110] for ln in (tr["output"] or "").splitlines()[:22]]
            pdf.multi_cell(186, 3.6, "\n".join(lines), border=1, fill=True)
            pdf.ln(3)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(out_path))
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Vygeneruje PDF report stability internetu z SQLite databáze netmon.py."
    )
    parser.add_argument("--db", type=Path, default=Path("data/netmon.db"), help="Cesta k SQLite databázi.")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("reports/reklamace-internetu.pdf"),
        help="Výstupní cesta pro PDF soubor.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help="Počet posledních dní v reportu (0 = všechna data v databázi).",
    )
    parser.add_argument("--customer", type=str, default=None, help="Jméno zákazníka do hlavičky.")
    parser.add_argument("--isp", type=str, default=None, help="Název poskytovatele internetu (ISP).")
    parser.add_argument("--address", type=str, default=None, help="Adresa přípojky / číslo smlouvy.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.db.exists():
        print(f"Chyba: databáze '{args.db}' neexistuje. Nejdříve spusťte netmon.py nebo demo.py.")
        return 1

    summary = build_pdf_report(
        db_path=args.db,
        out_path=args.out,
        days=args.days,
        customer=args.customer,
        isp=args.isp,
        address=args.address,
    )
    print(f"PDF report úspěšně vygenerován: {args.out}")
    print(f"  Verdikt: {summary['verdict_title']}")
    print(
        f"  Dostupnost: {summary['availability_pct']:.2f} % | "
        f"Incidenty mimo LAN: {len(summary['isp_incidents'])}x | "
        f"Celkem potíže: {format_duration(summary['total_downtime_s'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
