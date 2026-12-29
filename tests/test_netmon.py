#!/usr/bin/env python3
"""Základní jednotkové a integrační testy pro netmon-sondu (čistý unittest)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from demo import generate_demo_db
from netmon import (
    DnsResult,
    PingResult,
    classify_check,
    init_db,
    parse_ping_output,
)
from report import build_pdf_report, group_incidents
from web import create_app, validate_host


class TestPingParsing(unittest.TestCase):
    def test_parse_ok_output(self) -> None:
        sample = (
            "PING 1.1.1.1 (1.1.1.1) 56(84) bytes of data.\n"
            "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=13.2 ms\n"
            "--- 1.1.1.1 ping statistics ---\n"
            "3 packets transmitted, 3 received, 0% packet loss, time 2003ms\n"
            "rtt min/avg/max/mdev = 12.100/13.450/14.900/1.150 ms\n"
        )
        res = parse_ping_output(sample, "", "1.1.1.1", "Cloudflare", False, 3)
        self.assertTrue(res.reachable)
        self.assertEqual(res.sent, 3)
        self.assertEqual(res.received, 3)
        self.assertEqual(res.loss_pct, 0.0)
        self.assertAlmostEqual(res.avg_ms or 0.0, 13.45, places=2)

    def test_parse_total_loss(self) -> None:
        sample = (
            "PING 1.1.1.1 (1.1.1.1) 56(84) bytes of data.\n"
            "--- 1.1.1.1 ping statistics ---\n"
            "3 packets transmitted, 0 received, 100% packet loss, time 2050ms\n"
        )
        res = parse_ping_output(sample, "", "1.1.1.1", "Cloudflare", False, 3)
        self.assertFalse(res.reachable)
        self.assertEqual(res.loss_pct, 100.0)
        self.assertIsNone(res.avg_ms)
        self.assertIsNotNone(res.error)


class TestClassification(unittest.TestCase):
    def _ping(self, host: str, recv: int, loss: float, is_gw: bool = False) -> PingResult:
        return PingResult(
            host=host,
            name=host,
            is_gateway=is_gw,
            sent=3,
            received=recv,
            loss_pct=loss,
            min_ms=1.0 if recv else None,
            avg_ms=1.5 if recv else None,
            max_ms=2.0 if recv else None,
        )

    def test_ok(self) -> None:
        status, _ = classify_check(
            self._ping("192.168.1.1", 3, 0.0, True),
            [self._ping("1.1.1.1", 3, 0.0), self._ping("8.8.8.8", 3, 0.0)],
            [DnsResult("sys", "seznam.cz", None, True, 12.0)],
        )
        self.assertEqual(status, "ok")

    def test_local_network_down(self) -> None:
        status, _ = classify_check(
            self._ping("192.168.1.1", 0, 100.0, True),
            [self._ping("1.1.1.1", 0, 100.0)],
            [DnsResult("sys", "seznam.cz", None, False, None)],
        )
        self.assertEqual(status, "local_network")

    def test_isp_outage(self) -> None:
        status, _ = classify_check(
            self._ping("192.168.1.1", 3, 0.0, True),
            [self._ping("1.1.1.1", 0, 100.0), self._ping("8.8.8.8", 0, 100.0)],
            [DnsResult("sys", "seznam.cz", None, False, None)],
        )
        self.assertEqual(status, "isp_outage")

    def test_dns_failure(self) -> None:
        status, _ = classify_check(
            self._ping("192.168.1.1", 3, 0.0, True),
            [self._ping("1.1.1.1", 3, 0.0)],
            [DnsResult("sys", "seznam.cz", None, False, None, "NXDOMAIN")],
        )
        self.assertEqual(status, "dns_failure")

    def test_degraded_packet_loss(self) -> None:
        status, _ = classify_check(
            self._ping("192.168.1.1", 3, 0.0, True),
            [self._ping("1.1.1.1", 2, 33.3), self._ping("8.8.8.8", 3, 0.0)],
            [DnsResult("sys", "seznam.cz", None, True, 10.0)],
        )
        self.assertEqual(status, "degraded")


class TestDemoAndPdfReport(unittest.TestCase):
    def test_end_to_end_demo_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "demo.db"
            pdf_path = tmp / "report.pdf"

            count = generate_demo_db(db_path, days=7, seed=123)
            self.assertGreater(count, 1000)

            conn = init_db(db_path)
            rows = conn.execute("SELECT * FROM checks ORDER BY ts ASC").fetchall()
            conn.close()
            incidents = group_incidents(rows)
            self.assertGreaterEqual(len(incidents), 4)

            summary = build_pdf_report(
                db_path=db_path,
                out_path=pdf_path,
                days=7,
                customer="Jan Novák",
                isp="Test ISP s.r.o.",
                address="Přerov",
            )
            self.assertTrue(pdf_path.exists())
            self.assertGreater(pdf_path.stat().st_size, 25_000)
            self.assertIn("poskytovatele", summary["verdict_title"].lower())


class TestWebDashboard(unittest.TestCase):
    def test_validate_host_blocks_injection(self) -> None:
        self.assertEqual(validate_host("1.1.1.1"), "1.1.1.1")
        self.assertEqual(validate_host("seznam.cz"), "seznam.cz")
        self.assertIsNone(validate_host("1.1.1.1; rm -rf /"))
        self.assertIsNone(validate_host("$(whoami)"))
        self.assertIsNone(validate_host("-c"))
        self.assertIsNone(validate_host(""))

    def test_flask_endpoints_with_demo_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "demo.db"
            generate_demo_db(db_path, days=7, seed=99)

            app = create_app(config_path=None, db_override=db_path)
            app.config["TESTING"] = True
            client = app.test_client()

            res_home = client.get("/")
            self.assertEqual(res_home.status_code, 200)
            self.assertIn("Živá cesta paketu".encode("utf-8"), res_home.data)

            res_ov = client.get("/api/overview?period=7d")
            self.assertEqual(res_ov.status_code, 200)
            ov = res_ov.get_json()
            self.assertTrue(ov["ok"])
            self.assertGreater(ov["stats"]["total_checks"], 1000)
            self.assertGreater(len(ov["chart_points"]), 50)
            self.assertGreater(len(ov["incidents"]), 3)

            res_ev = client.get("/api/events?period=7d&status=isp_outage")
            self.assertEqual(res_ev.status_code, 200)
            ev = res_ev.get_json()
            self.assertTrue(ev["ok"])
            self.assertGreaterEqual(len(ev["traceroutes"]), 1)

            res_rep = client.get("/api/report/summary?period=7d&customer=Jan&isp=ISP")
            self.assertEqual(res_rep.status_code, 200)
            rep = res_rep.get_json()
            self.assertTrue(rep["ok"])
            self.assertLessEqual(len(rep["short_text"]), 500)
            self.assertIn("Reklamace", rep["full_text"])

            res_csv = client.get("/api/report/csv?period=7d")
            self.assertEqual(res_csv.status_code, 200)
            self.assertIn("text/csv", res_csv.content_type)
            self.assertGreater(len(res_csv.data), 1000)

            res_pdf = client.get("/api/report/pdf?period=7d&customer=Jan&isp=ISP")
            self.assertEqual(res_pdf.status_code, 200)
            self.assertEqual(res_pdf.mimetype, "application/pdf")
            self.assertTrue(res_pdf.data.startswith(b"%PDF-"))

            res_bad = client.post("/api/tests/ping", json={"target": "1.1.1.1 && id"})
            self.assertEqual(res_bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
