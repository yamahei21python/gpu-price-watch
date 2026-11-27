#!/usr/bin/env python3
"""GPU価格トラッカーの回帰テスト。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import gpu_price_tracker as tracker


UTC = timezone.utc
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def points(days: int, value: str = "2.00", end: datetime = NOW) -> list[tuple[str, Decimal]]:
    return [
        (iso(end - timedelta(days=days) + timedelta(hours=h)), Decimal(value))
        for h in range(days * 24)
    ]


def metric_row(
    at: datetime = NOW,
    *,
    variant: str = "H100 SXM",
    low: str = "2.00",
    count: int | None = 5,
    median: str | None = "2.20",
) -> dict:
    return {
        "gpu_variant": variant,
        "timestamp": iso(at),
        "avail_p10": Decimal(low),
        "avail_median": Decimal(median) if median is not None else None,
        "avail_p90": None,
        "rented_p10": None,
        "rented_median": None,
        "rented_p90": None,
        "avail_count": count,
    }


class NumericTests(unittest.TestCase):
    def test_normalize_gpu_family_and_variant(self):
        self.assertEqual(tracker.normalize_gpu("Preemptible NVIDIA® B300 NVLink"), ("B300", "B300 NVLink"))
        self.assertEqual(tracker.normalize_gpu("H100 SXM"), ("H100", "H100 SXM"))
        self.assertEqual(tracker.normalize_gpu("H200 NVL"), ("H200", "H200 NVL"))
        self.assertEqual(tracker.normalize_gpu("H100_SXM"), ("H100", "H100_SXM"))
        self.assertEqual(tracker.normalize_gpu("H200_NVL"), ("H200", "H200_NVL"))
        self.assertEqual(tracker.normalize_gpu("RTX PRO 6000 Blackwell"), ("RTX PRO 6000", "RTX PRO 6000 Blackwell"))
        self.assertEqual(tracker.normalize_gpu("unknown accelerator"), ("UNKNOWN", "unknown accelerator"))

    def test_parse_decimal_price_rejects_missing_invalid_and_nonpositive(self):
        self.assertEqual(tracker.parse_decimal_price("0.7900", "price"), Decimal("0.7900"))
        for raw in (None, "", "-", "NaN", "Infinity", 0, -1, True):
            with self.subTest(raw=raw), self.assertRaises(tracker.TrackerError):
                tracker.parse_decimal_price(raw, "price")

    def test_unix_and_count_parsers_do_not_coerce_missing_or_fractional(self):
        self.assertEqual(tracker.parse_unix_timestamp(int(NOW.timestamp())), NOW)
        self.assertEqual(tracker.parse_count("3"), 3)
        self.assertIsNone(tracker.parse_count(None))
        for raw in (True, "NaN", "Infinity", 1.5, -1):
            with self.subTest(raw=raw), self.assertRaises(tracker.TrackerError):
                tracker.parse_count(raw)
        for raw in (None, True, "bad", float("nan")):
            with self.subTest(raw=raw), self.assertRaises(tracker.TrackerError):
                tracker.parse_unix_timestamp(raw)

    def test_percent_change_uses_decimal_and_zero_baseline_fails_closed(self):
        change = tracker.percent_change(Decimal("3.90"), Decimal("8.00"))
        self.assertEqual(change, Decimal("-51.25"))
        with self.assertRaises(tracker.TrackerError):
            tracker.percent_change(Decimal("1"), Decimal("0"))

    def test_window_stats_reject_insufficient_coverage(self):
        sparse = [(iso(NOW - timedelta(days=d)), Decimal("2")) for d in range(30)]
        self.assertIsNone(tracker.window_stats(sparse, NOW, days=7, expected_step_hours=1))
        full = points(7)
        avg, count, days = tracker.window_stats(full, NOW, days=7, expected_step_hours=1)
        self.assertEqual((avg, count, days), (Decimal("2"), 168, 7))

    def test_nearest_value_has_bounded_staleness(self):
        series = points(2)
        self.assertEqual(tracker.nearest_value(series, NOW - timedelta(hours=24), tolerance_hours=2), Decimal("2"))
        self.assertIsNone(tracker.nearest_value(series, NOW - timedelta(hours=52), tolerance_hours=2))
        self.assertIsNone(tracker.nearest_value([], NOW, tolerance_hours=2))

    def test_alert_thresholds_and_missing_metrics(self):
        self.assertEqual(tracker.classify_alert(Decimal("-20"), None), "warning")
        self.assertEqual(tracker.classify_alert(Decimal("-50"), None), "critical")
        self.assertEqual(tracker.classify_alert(None, Decimal("-15")), "warning")
        self.assertEqual(tracker.classify_alert(None, None), "normal")


class VastAggregationTests(unittest.TestCase):
    def test_offer_aggregation_is_per_single_gpu_and_keeps_region_separate(self):
        offers = [
            {"gpu_name": "H100 SXM", "geolocation": "Hubei, CN", "dph_total": 2.5, "num_gpus": 1, "verified": True},
            {"gpu_name": "H100 SXM", "geolocation": "Hubei, CN", "dph_total": 1.5, "num_gpus": 1, "verified": False},
            {"gpu_name": "H100 SXM", "geolocation": "Virginia, US", "dph_total": 3.0, "num_gpus": 1, "verified": True},
            {"gpu_name": "H100 SXM", "geolocation": "Hubei, CN", "dph_total": 0.0, "num_gpus": 1, "verified": True},
            {"gpu_name": "H100 SXM", "geolocation": "Hubei, CN", "dph_total": 1.0, "num_gpus": 2, "verified": True},
        ]
        rows = tracker.aggregate_vast_offers(offers, market_type="on-demand", observed_at=iso(NOW))["rows"]
        self.assertEqual(len(rows), 2)
        cn = next(r for r in rows if r["region"] == "Hubei, CN")
        self.assertEqual(cn["price_low"], Decimal("1.5"))
        self.assertEqual(cn["price_median"], Decimal("2.0"))
        self.assertEqual(cn["offers_count"], 2)
        self.assertEqual(cn["verified_count"], 1)

    def test_invalid_offer_is_quarantined_not_silently_used(self):
        result = tracker.aggregate_vast_offers(
            [{"gpu_name": "H100 SXM", "geolocation": "Hubei, CN", "dph_total": "bad", "num_gpus": 1}],
            market_type="on-demand",
            observed_at=iso(NOW),
        )
        self.assertEqual(result["rows"], [])
        self.assertEqual(len(result["quarantined"]), 1)

    def test_all_empty_vast_offers_fail_instead_of_reusing_stale_data(self):
        with patch.object(tracker, "fetch_json", return_value={"success": True, "offers": []}), \
             patch.object(tracker.time, "sleep"):
            with self.assertRaises(tracker.TrackerError):
                tracker.fetch_vast(NOW)


class VastMetricsTests(unittest.TestCase):
    @staticmethod
    def payload() -> dict:
        stamps = [int((NOW - timedelta(hours=h)).timestamp()) for h in (26, 24, 2)]
        return {
            "success": True,
            "gpus": {"H100 SXM": {
                "pricing": {
                    "timestamps": stamps,
                    "avail_p10": ["2.00", "2.10", "2.20"],
                    "avail_median": ["2.20", None, "2.40"],
                    "avail_p90": None,
                    "rented_p10": ["2.50", "2.60", "2.70"],
                    "rented_median": None,
                    "rented_p90": None,
                },
                "supply_demand": {
                    "timestamps": stamps[:2],
                    "avail_verified": [1, 2],
                    "avail_unverified": [2, 3],
                },
            }},
        }

    def test_fetch_uses_host_key_and_joins_counts_by_timestamp(self):
        with patch.dict(os.environ, {"VAST_HOST_API_KEY": "host-secret"}, clear=True), \
             patch.object(tracker, "fetch_json", return_value=self.payload()) as mock_fetch:
            rows, quarantined = tracker.fetch_vast_metrics(NOW)
        self.assertEqual(quarantined, 0)
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["avail_count"] for row in rows], [3, 5, None])
        self.assertEqual(rows[0]["avail_p10"], Decimal("2.00"))
        self.assertIsNone(rows[1]["avail_median"])
        self.assertEqual(mock_fetch.call_args.kwargs["headers"], {"Authorization": "Bearer host-secret"})
        params = mock_fetch.call_args.kwargs["params"]
        self.assertEqual(params["gpu_name"], "all")
        self.assertEqual(params["step"], 3600)
        self.assertEqual(params["end"], int(NOW.timestamp()))

    def test_missing_host_key_skips_request_entirely(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(tracker, "fetch_json") as mock_fetch:
            self.assertIsNone(tracker.fetch_vast_metrics(NOW))
        mock_fetch.assert_not_called()

    def test_api_failure_and_empty_history_fail_closed(self):
        with patch.dict(os.environ, {"VAST_HOST_API_KEY": "host-secret"}, clear=True):
            with patch.object(tracker, "fetch_json", return_value={"success": False, "error": "forbidden"}):
                with self.assertRaises(tracker.TrackerError):
                    tracker.fetch_vast_metrics(NOW)
            broken = self.payload()
            broken["gpus"]["H100 SXM"]["pricing"]["timestamps"] = []
            with patch.object(tracker, "fetch_json", return_value=broken):
                with self.assertRaises(tracker.TrackerError):
                    tracker.fetch_vast_metrics(NOW)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "prices.db"
        self.db = tracker.connect_db(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_nebius_upsert_is_idempotent_and_points_survive_reload(self):
        current = [{
            "skuId": "sku-h100",
            "productTitle": "Preemptible NVIDIA® H100 NVLink",
            "region": "eu-north1",
            "computeInstance": {"platform": "gpu-h100-sxm"},
            "price": {"value": "0.79", "currency": "usd", "unitTitle": "GPU hour"},
            "effectiveTime": iso(NOW),
        }]
        series = [{
            "skuId": "sku-h100",
            "productTitle": "Preemptible NVIDIA® H100 NVLink",
            "region": "eu-north1",
            "computeInstance": {"platform": "gpu-h100-sxm"},
            "currency": "usd",
            "unitTitle": "GPU hour",
            "points": [{"timestamp": iso(NOW - timedelta(hours=1)), "value": "0.80"}],
        }]
        tracker.upsert_nebius(self.db, current, series, iso(NOW))
        tracker.upsert_nebius(self.db, current, series, iso(NOW))
        rows = tracker.load_nebius(self.db, NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["current"], Decimal("0.79"))
        self.assertEqual(rows[0]["points"], [(iso(NOW - timedelta(hours=1)), Decimal("0.80"))])

    def test_vast_daily_baseline_requires_28_days(self):
        rows = []
        for day in range(27):
            ts = NOW - timedelta(days=27 - day, hours=1)
            rows.append({
                "observed_at": iso(ts), "market_type": "on-demand", "gpu_variant": "H100 SXM",
                "gpu_family": "H100", "region": "Hubei, CN", "price_low": Decimal("2.0"),
                "price_median": Decimal("2.0"), "price_mean": Decimal("2.0"),
                "offers_count": 1, "verified_count": 1,
            })
        tracker.upsert_vast(self.db, rows)
        loaded = tracker.load_vast(self.db, NOW)
        self.assertIsNone(loaded[0]["avg30"])

        extra = dict(rows[-1])
        extra["observed_at"] = iso(NOW)
        tracker.upsert_vast(self.db, [extra])
        loaded = tracker.load_vast(self.db, NOW)
        self.assertEqual(loaded[0]["avg30"], Decimal("2.0"))

    def test_duplicate_current_sku_fails_instead_of_overwriting(self):
        item = {
            "skuId": "sku-h100",
            "productTitle": "Preemptible NVIDIA® H100 NVLink",
            "region": "eu-north1",
            "computeInstance": {"platform": "gpu-h100-sxm"},
            "price": {"value": "0.79", "currency": "usd", "unitTitle": "GPU hour"},
            "effectiveTime": iso(NOW),
        }
        with self.assertRaises(tracker.TrackerError):
            tracker.upsert_nebius(self.db, [item, dict(item)], [], iso(NOW))

    def test_official_metrics_are_stored_and_kept_separate_from_offers(self):
        tracker.upsert_vast_metrics(self.db, [
            metric_row(NOW - timedelta(hours=2), low="2.10", count=7),
            metric_row(NOW - timedelta(hours=1), low="2.00", median=None, count=4),
        ])
        tracker.upsert_vast(self.db, [{
            "observed_at": iso(NOW - timedelta(hours=1)), "market_type": "on-demand",
            "gpu_variant": "H100 SXM", "gpu_family": "H100", "region": "Hubei, CN",
            "price_low": Decimal("1.9"), "price_median": Decimal("2.0"),
            "price_mean": Decimal("2.0"), "offers_count": 1, "verified_count": 1,
        }])
        raw = self.db.execute(
            "SELECT avail_p10, avail_median, avail_count FROM vast_metric_points "
            "WHERE timestamp = ?", (iso(NOW - timedelta(hours=1)),),
        ).fetchone()
        self.assertEqual(raw["avail_p10"], "2.00")
        self.assertIsNone(raw["avail_median"])
        self.assertEqual(raw["avail_count"], 4)

        metrics = tracker.load_vast_metrics(self.db, NOW)
        self.assertEqual(len(metrics), 1)
        self.assertEqual(metrics[0]["market_type"], "market-metrics")
        self.assertEqual(metrics[0]["region"], "global")
        self.assertEqual(metrics[0]["current"], Decimal("2.00"))
        self.assertEqual(metrics[0]["available_count"], 4)
        offers = tracker.load_vast(self.db, NOW)
        self.assertEqual([row["market_type"] for row in offers], ["on-demand"])

    def test_prune_removes_only_expired_points(self):
        old = iso(NOW - timedelta(days=100))
        recent = iso(NOW - timedelta(days=1))
        self.db.execute(
            "INSERT INTO nebius_points (sku_id, timestamp, price) VALUES (?, ?, ?)",
            ("sku", old, "1.00"),
        )
        self.db.execute(
            "INSERT INTO nebius_points (sku_id, timestamp, price) VALUES (?, ?, ?)",
            ("sku", recent, "1.00"),
        )
        for at in (old, recent):
            self.db.execute(
                "INSERT INTO vast_snapshots (observed_at, market_type, gpu_variant, gpu_family, "
                "region, price_low, price_median, price_mean, offers_count, verified_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (at, "on-demand", "H100 SXM", "H100", "Hubei, CN", "2.0", "2.0", "2.0", 1, 1),
            )
            self.db.execute(
                "INSERT INTO vast_metric_points (gpu_variant, timestamp, avail_p10) VALUES (?, ?, ?)",
                ("H100 SXM", at, "2.00"),
            )
        tracker.prune_old_data(self.db, NOW)
        for table, column in (("nebius_points", "timestamp"), ("vast_snapshots", "observed_at"), ("vast_metric_points", "timestamp")):
            rows = self.db.execute(f"SELECT {column} FROM {table}").fetchall()
            self.assertEqual([row[column] for row in rows], [recent])

    def test_dashboard_includes_official_metrics_series_with_thirty_day_history(self):
        hourly = [
            metric_row(NOW - timedelta(hours=hour), low="2.00", count=3)
            for hour in range(30 * 24)
        ]
        tracker.upsert_vast_metrics(self.db, hourly)
        dashboard = tracker.build_dashboard(
            self.db, NOW, errors=[], warnings=[], nebius_snapshot_time=None,
        )
        tracker.validate_dashboard(dashboard)
        metrics = [item for item in dashboard["series"] if item["market_type"] == "market-metrics"]
        self.assertEqual(len(metrics), 1)
        self.assertEqual(metrics[0]["provider"], "Vast.ai")
        self.assertEqual(metrics[0]["region"], "global")
        self.assertEqual(metrics[0]["current"], 2.0)
        self.assertIsNotNone(metrics[0]["avg30"])
        self.assertIsNotNone(metrics[0]["drop30"])
        self.assertEqual(metrics[0]["available_count"], 3)
        self.assertEqual(len(metrics[0]["points"]), 30 * 24)

    def test_refresh_without_host_key_warns_and_skips_metrics_request(self):
        tracker.upsert_vast_metrics(self.db, [metric_row(NOW - timedelta(hours=1))])
        output = Path(self.tmp.name) / "dashboard.json"
        args = argparse.Namespace(
            db=self.db_path, output=output, skip_nebius=True, skip_vast=True, skip_vast_metrics=False,
        )
        with patch.dict(os.environ, {}, clear=True), patch.object(tracker, "fetch_json") as mock_fetch:
            code = tracker.refresh(args)
        self.assertEqual(code, 0)
        mock_fetch.assert_not_called()
        warnings = json.loads(output.read_text(encoding="utf-8"))["meta"]["warnings"]
        self.assertTrue(any("VAST_HOST_API_KEY未設定" in warning for warning in warnings))


class ValidationTests(unittest.TestCase):
    @staticmethod
    def dashboard() -> dict:
        return {
            "series": [{
                "id": "vast:market-metrics:H100 SXM:global", "provider": "Vast.ai",
                "market_type": "market-metrics", "region": "global", "gpu": "H100",
                "current": 2.0, "avg7": 2.1, "avg30": 2.2,
                "drop7": -4.8, "drop30": -9.1, "drop24": None,
                "points": [["2026-11-27T11:00:00Z", 2.1], ["2026-11-27T12:00:00Z", 2.0]],
                "available_count": 4, "severity": "watch",
            }],
            "alerts": [],
        }

    def test_valid_dashboard_passes(self):
        tracker.validate_dashboard(self.dashboard())

    def test_invalid_available_count_and_mixed_market_region_fail(self):
        data = self.dashboard()
        data["series"][0]["available_count"] = -1
        with self.assertRaises(tracker.TrackerError):
            tracker.validate_dashboard(data)
        data = self.dashboard()
        data["series"][0]["region"] = "Hubei, CN"
        with self.assertRaises(tracker.TrackerError):
            tracker.validate_dashboard(data)
        data = self.dashboard()
        data["series"][0]["market_type"] = "on-demand"
        data["series"][0]["region"] = "global"
        with self.assertRaises(tracker.TrackerError):
            tracker.validate_dashboard(data)


if __name__ == "__main__":
    unittest.main()
