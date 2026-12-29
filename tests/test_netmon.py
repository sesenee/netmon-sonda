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


if __name__ == "__main__":
    unittest.main()
