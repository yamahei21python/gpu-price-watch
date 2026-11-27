#!/usr/bin/env python3
"""Nebius / Vast.ai のGPUレンタル価格を収集・比較・警告する。

標準ライブラリのみ。価格は SQLite に Decimal の文字列として保存し、
JSON に書き出す直前だけ float へ変換する。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable

BASE = Path(__file__).resolve().parent
DEFAULT_DB = BASE / "data" / "prices.db"
DEFAULT_OUTPUT = BASE / "web" / "dashboard.json"
UTC = timezone.utc
USER_AGENT = "gpu-price-watch/0.1 (+local personal dashboard)"
NEBIUS_CURRENT_URL = "https://api.nebius.cloud/billing/v1alpha1/spot-price"
NEBIUS_SERIES_URL = "https://api.nebius.cloud/billing/v1alpha1/spot-price/list-series"
VAST_BUNDLES_URL = "https://console.vast.ai/api/v0/bundles/"
VAST_METRICS_URL = "https://console.vast.ai/api/v0/metrics/gpu/history/"
VAST_VARIANTS = ("H100 SXM", "H100 NVL", "H200", "H200 NVL", "B200", "B300")
VAST_MARKETS = (("ondemand", "on-demand"), ("bid", "interruptible"))
VAST_METRIC_MARKET = "market-metrics"
VAST_METRIC_REGION = "global"
VAST_METRIC_PRICE_FIELDS = (
    "avail_p10", "avail_median", "avail_p90",
    "rented_p10", "rented_median", "rented_p90",
)

GPU_PATTERNS = (
    (r"\bGB300\b", "GB300"),
    (r"\bB300\b", "B300"),
    (r"\bB200\b", "B200"),
    (r"\bH200\b", "H200"),
    (r"\bH100\b", "H100"),
    (r"\bH20\b", "H20"),
    (r"RTX\s*PRO\s*6000", "RTX PRO 6000"),
    (r"\bL40S\b", "L40S"),
    (r"\bA100\b", "A100"),
    (r"RTX[_\s]+4090", "RTX 4090"),
    (r"RTX[_\s]+5090", "RTX 5090"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS nebius_meta (
    sku_id TEXT PRIMARY KEY,
    product_title TEXT NOT NULL,
    gpu_family TEXT NOT NULL,
    region TEXT NOT NULL,
    platform TEXT NOT NULL,
    currency TEXT NOT NULL,
    unit_title TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nebius_current (
    sku_id TEXT PRIMARY KEY,
    effective_time TEXT NOT NULL,
    price TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    FOREIGN KEY (sku_id) REFERENCES nebius_meta(sku_id)
);
CREATE TABLE IF NOT EXISTS nebius_points (
    sku_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    price TEXT NOT NULL,
    PRIMARY KEY (sku_id, timestamp),
    FOREIGN KEY (sku_id) REFERENCES nebius_meta(sku_id)
);
CREATE TABLE IF NOT EXISTS vast_snapshots (
    observed_at TEXT NOT NULL,
    market_type TEXT NOT NULL,
    gpu_variant TEXT NOT NULL,
    gpu_family TEXT NOT NULL,
    region TEXT NOT NULL,
    price_low TEXT NOT NULL,
    price_median TEXT NOT NULL,
    price_mean TEXT NOT NULL,
    offers_count INTEGER NOT NULL,
    verified_count INTEGER NOT NULL,
    PRIMARY KEY (observed_at, market_type, gpu_variant, region)
);
CREATE TABLE IF NOT EXISTS fetch_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    status TEXT NOT NULL,
    errors_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vast_metric_points (
    gpu_variant TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    avail_p10 TEXT NOT NULL,
    avail_median TEXT,
    avail_p90 TEXT,
    rented_p10 TEXT,
    rented_median TEXT,
    rented_p90 TEXT,
    avail_count INTEGER,
    PRIMARY KEY (gpu_variant, timestamp)
);
CREATE INDEX IF NOT EXISTS nebius_points_time ON nebius_points(timestamp);
CREATE INDEX IF NOT EXISTS vast_snapshots_time ON vast_snapshots(observed_at);
CREATE INDEX IF NOT EXISTS vast_metric_points_time ON vast_metric_points(timestamp);
"""


class TrackerError(RuntimeError):
    """欠損・不正データ・取得失敗を明示する。"""


def now_utc() -> datetime:
    return datetime.now(UTC)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_timestamp(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        if not isinstance(value, str) or not value.strip():
            raise TrackerError("timestamp が空")
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise TrackerError(f"timestamp 形式が不正: {value!r}") from exc
    if dt.tzinfo is None:
        raise TrackerError(f"timestamp に timezone がない: {value!r}")
    return dt.astimezone(UTC)


def parse_decimal_price(value: Any, label: str = "price") -> Decimal:
    if value is None or isinstance(value, bool):
        raise TrackerError(f"{label} が欠損")
    try:
        price = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise TrackerError(f"{label} が数値でない: {value!r}") from exc
    if not price.is_finite() or price <= 0:
        raise TrackerError(f"{label} が正の有限値でない: {value!r}")
    return price


def parse_optional_decimal_price(value: Any, label: str) -> Decimal | None:
    """任意項目は欠損を None で返す。不正値も 0 で埋めず None に隔離する。"""
    if value is None:
        return None
    try:
        return parse_decimal_price(value, label)
    except TrackerError:
        return None


def parse_unix_timestamp(value: Any, label: str = "timestamp") -> datetime:
    if value is None or isinstance(value, bool):
        raise TrackerError(f"{label} が欠損")
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise TrackerError(f"{label} がunix秒でない: {value!r}") from exc
    if not math.isfinite(seconds):
        raise TrackerError(f"{label} が有限値でない: {value!r}")
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise TrackerError(f"{label} が範囲外: {value!r}") from exc


def parse_count(value: Any, label: str = "count") -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise TrackerError(f"{label} が整数でない: {value!r}")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise TrackerError(f"{label} が整数でない: {value!r}") from exc
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise TrackerError(f"{label} が非負整数でない: {value!r}")
    return int(number)


def percent_change(current: Decimal, baseline: Decimal) -> Decimal:
    if baseline <= 0:
        raise TrackerError("比較基準価格が0以下")
    return (current / baseline - Decimal("1")) * Decimal("100")


def normalize_gpu(title: str) -> tuple[str, str]:
    raw = str(title or "").strip()
    if not raw:
        raise TrackerError("GPU名が空")
    variant = re.sub(r"^Preemptible\s+NVIDIA®?\s*", "", raw, flags=re.IGNORECASE).strip()
    probe = variant.replace("_", " ").upper()  # 判定用。variant表記は維持
    for pattern, family in GPU_PATTERNS:
        if re.search(pattern, probe, flags=re.IGNORECASE):
            return family, variant
    return "UNKNOWN", variant


def window_stats(
    points: Iterable[tuple[str | datetime, Decimal]],
    now: datetime,
    *,
    days: int,
    expected_step_hours: int,
) -> tuple[Decimal, int, int] | None:
    """時間窓の平均。取得点数が期待値の80%未満なら未判定。"""
    cutoff = now - timedelta(days=days)
    values: list[Decimal] = []
    for raw_ts, raw_price in points:
        ts = parse_timestamp(raw_ts)
        if cutoff <= ts <= now:
            values.append(parse_decimal_price(raw_price))
    if not values:
        return None
    expected_points = days * 24 / expected_step_hours
    if len(values) < expected_points * 0.8:
        return None
    avg = sum(values, Decimal("0")) / Decimal(len(values))
    covered_days = int(len(values) * expected_step_hours / 24)
    return avg, len(values), covered_days


def nearest_value(
    points: Iterable[tuple[str | datetime, Decimal]],
    target: datetime,
    *,
    tolerance_hours: float,
) -> Decimal | None:
    candidates: list[tuple[timedelta, Decimal]] = []
    for raw_ts, raw_price in points:
        ts = parse_timestamp(raw_ts)
        distance = abs(ts - target)
        if distance <= timedelta(hours=tolerance_hours):
            candidates.append((distance, parse_decimal_price(raw_price)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def classify_alert(drop_30d: Decimal | None, drop_24h: Decimal | None) -> str:
    if drop_30d is not None and drop_30d <= Decimal("-50"):
        return "critical"
    if drop_24h is not None and drop_24h <= Decimal("-30"):
        return "critical"
    if drop_30d is not None and drop_30d <= Decimal("-20"):
        return "warning"
    if drop_24h is not None and drop_24h <= Decimal("-15"):
        return "warning"
    if drop_30d is not None and drop_30d <= Decimal("-10"):
        return "watch"
    if drop_24h is not None and drop_24h <= Decimal("-10"):
        return "watch"
    return "normal"


def median_decimal(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / Decimal("2")


def aggregate_vast_offers(
    offers: list[dict[str, Any]],
    *,
    market_type: str,
    observed_at: str,
) -> dict[str, Any]:
    """単体GPUオファーを variant × region で集計。不正行は隔離する。"""
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    quarantined: list[dict[str, Any]] = []
    for index, offer in enumerate(offers):
        try:
            if not isinstance(offer, dict):
                raise TrackerError("offer が object でない")
            if offer.get("num_gpus") != 1:
                raise TrackerError("単体GPUオファーではない")
            variant = str(offer.get("gpu_name") or "").strip()
            region = str(offer.get("geolocation") or "").strip()
            if not variant or not region:
                raise TrackerError("gpu_name/geolocation が空")
            family, variant = normalize_gpu(variant)
            price = parse_decimal_price(offer.get("dph_total"), "dph_total")
            groups[(market_type, variant, region)].append({
                "family": family,
                "price": price,
                "verified": bool(offer.get("verified")),
            })
        except TrackerError as exc:
            quarantined.append({"index": index, "reason": str(exc)})

    rows: list[dict[str, Any]] = []
    for (market, variant, region), items in sorted(groups.items()):
        prices = [item["price"] for item in items]
        rows.append({
            "observed_at": observed_at,
            "market_type": market,
            "gpu_variant": variant,
            "gpu_family": items[0]["family"],
            "region": region,
            "price_low": min(prices),
            "price_median": median_decimal(prices),
            "price_mean": sum(prices, Decimal("0")) / Decimal(len(prices)),
            "offers_count": len(prices),
            "verified_count": sum(1 for item in items if item["verified"]),
        })
    return {"rows": rows, "quarantined": quarantined}


def connect_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _require_text(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise TrackerError(f"{label} が空")
    return text


def _validate_nebius_unit(currency: Any, unit_title: Any) -> tuple[str, str]:
    cur = _require_text(currency, "currency").lower()
    unit = _require_text(unit_title, "unitTitle")
    if cur != "usd":
        raise TrackerError(f"想定外通貨: {cur}")
    if "hour" not in unit.lower():
        raise TrackerError(f"想定外単位: {unit}")
    return cur, unit


def upsert_nebius(
    conn: sqlite3.Connection,
    current_items: list[dict[str, Any]],
    series_items: list[dict[str, Any]],
    fetched_at: str,
) -> None:
    current_by_sku: dict[str, dict[str, Any]] = {}
    for item in current_items:
        sku_id = _require_text(item.get("skuId"), "skuId")
        if sku_id in current_by_sku:
            raise TrackerError(f"Nebius current SKU が重複: {sku_id}")
        current_by_sku[sku_id] = item
    if not current_by_sku:
        raise TrackerError("Nebius current prices が空")
    with conn:
        for sku_id, item in current_by_sku.items():
            title = _require_text(item.get("productTitle"), "productTitle")
            region = _require_text(item.get("region"), "region")
            platform = _require_text((item.get("computeInstance") or {}).get("platform"), "platform")
            price_obj = item.get("price") or {}
            currency, unit = _validate_nebius_unit(price_obj.get("currency"), price_obj.get("unitTitle"))
            price = parse_decimal_price(price_obj.get("value"), "price.value")
            effective = iso_z(parse_timestamp(item.get("effectiveTime")))
            family, _variant = normalize_gpu(title)
            conn.execute(
                "INSERT OR REPLACE INTO nebius_meta "
                "(sku_id, product_title, gpu_family, region, platform, currency, unit_title) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sku_id, title, family, region, platform, currency, unit),
            )
            conn.execute(
                "INSERT OR REPLACE INTO nebius_current "
                "(sku_id, effective_time, price, fetched_at) VALUES (?, ?, ?, ?)",
                (sku_id, effective, str(price), fetched_at),
            )

        seen_series: set[str] = set()
        for item in series_items:
            sku_id = _require_text(item.get("skuId"), "series.skuId")
            if sku_id in seen_series:
                raise TrackerError(f"Nebius series が重複: {sku_id}")
            seen_series.add(sku_id)
            if sku_id not in current_by_sku:
                raise TrackerError(f"series の SKU が current にない: {sku_id}")
            currency, _unit = _validate_nebius_unit(item.get("currency"), item.get("unitTitle"))
            points = item.get("points")
            if not isinstance(points, list) or not points:
                raise TrackerError(f"Nebius points が空: {sku_id}")
            seen_ts: set[str] = set()
            for point in points:
                ts = iso_z(parse_timestamp(point.get("timestamp")))
                if ts in seen_ts:
                    raise TrackerError(f"Nebius point timestamp が重複: {sku_id}/{ts}")
                seen_ts.add(ts)
                price = parse_decimal_price(point.get("value"), "point.value")
                conn.execute(
                    "INSERT OR REPLACE INTO nebius_points (sku_id, timestamp, price) VALUES (?, ?, ?)",
                    (sku_id, ts, str(price)),
                )


def load_nebius(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    cutoff = iso_z(now - timedelta(days=30))
    rows = conn.execute(
        "SELECT m.*, c.effective_time, c.price, c.fetched_at "
        "FROM nebius_current c JOIN nebius_meta m ON m.sku_id = c.sku_id "
        "ORDER BY m.gpu_family, m.region, m.sku_id"
    ).fetchall()
    output: list[dict[str, Any]] = []
    for row in rows:
        point_rows = conn.execute(
            "SELECT timestamp, price FROM nebius_points "
            "WHERE sku_id = ? AND timestamp >= ? AND timestamp <= ? ORDER BY timestamp",
            (row["sku_id"], cutoff, iso_z(now)),
        ).fetchall()
        output.append({
            "sku_id": row["sku_id"],
            "product_title": row["product_title"],
            "gpu": row["gpu_family"],
            "region": row["region"],
            "platform": row["platform"],
            "currency": row["currency"],
            "unit_title": row["unit_title"],
            "current": Decimal(row["price"]),
            "effective_time": row["effective_time"],
            "fetched_at": row["fetched_at"],
            "points": [(p["timestamp"], Decimal(p["price"])) for p in point_rows],
        })
    return output


def upsert_vast(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO vast_snapshots "
            "(observed_at, market_type, gpu_variant, gpu_family, region, price_low, "
            "price_median, price_mean, offers_count, verified_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(
                row["observed_at"], row["market_type"], row["gpu_variant"], row["gpu_family"],
                row["region"], str(row["price_low"]), str(row["price_median"]),
                str(row["price_mean"]), int(row["offers_count"]), int(row["verified_count"]),
            ) for row in rows],
        )


def daily_window_average(
    points: list[tuple[str, Decimal]],
    now: datetime,
    *,
    days: int,
    min_days: int,
) -> Decimal | None:
    """Vast.aiの日次最安値の単純平均。履歴日数不足なら未判定。"""
    cutoff = (now - timedelta(days=days)).date()
    per_day: dict[Any, Decimal] = {}
    for raw_ts, price in points:
        ts = parse_timestamp(raw_ts)
        if cutoff <= ts.date() <= now.date():
            day = ts.date()
            per_day[day] = min(per_day.get(day, price), price)
    if len(per_day) < min_days:
        return None
    return sum(per_day.values(), Decimal("0")) / Decimal(len(per_day))


def load_vast(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    latest_row = conn.execute("SELECT MAX(observed_at) AS latest FROM vast_snapshots").fetchone()
    if not latest_row or not latest_row["latest"]:
        return []
    latest = latest_row["latest"]
    current_rows = conn.execute(
        "SELECT * FROM vast_snapshots WHERE observed_at = ? "
        "ORDER BY gpu_family, market_type, gpu_variant, region",
        (latest,),
    ).fetchall()
    cutoff = iso_z(now - timedelta(days=30))
    output: list[dict[str, Any]] = []
    for row in current_rows:
        history = conn.execute(
            "SELECT observed_at, price_low FROM vast_snapshots "
            "WHERE market_type = ? AND gpu_variant = ? AND region = ? "
            "AND observed_at >= ? AND observed_at <= ? ORDER BY observed_at",
            (row["market_type"], row["gpu_variant"], row["region"], cutoff, iso_z(now)),
        ).fetchall()
        points = [(h["observed_at"], Decimal(h["price_low"])) for h in history]
        avg7 = daily_window_average(points, now, days=7, min_days=7)
        avg30 = daily_window_average(points, now, days=30, min_days=28)
        prior24 = nearest_value(points, now - timedelta(hours=24), tolerance_hours=6)
        current = Decimal(row["price_low"])
        output.append({
            "market_type": row["market_type"],
            "gpu_variant": row["gpu_variant"],
            "gpu": row["gpu_family"],
            "region": row["region"],
            "current": current,
            "price_median": Decimal(row["price_median"]),
            "price_mean": Decimal(row["price_mean"]),
            "offers_count": int(row["offers_count"]),
            "verified_count": int(row["verified_count"]),
            "observed_at": row["observed_at"],
            "points": points,
            "avg7": avg7,
            "avg30": avg30,
            "drop7": percent_change(current, avg7) if avg7 is not None else None,
            "drop30": percent_change(current, avg30) if avg30 is not None else None,
            "drop24": percent_change(current, prior24) if prior24 is not None else None,
        })
    return output


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def upsert_vast_metrics(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO vast_metric_points "
            "(gpu_variant, timestamp, avail_p10, avail_median, avail_p90, "
            "rented_p10, rented_median, rented_p90, avail_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(
                row["gpu_variant"], row["timestamp"], _decimal_text(row["avail_p10"]),
                _decimal_text(row["avail_median"]), _decimal_text(row["avail_p90"]),
                _decimal_text(row["rented_p10"]), _decimal_text(row["rented_median"]),
                _decimal_text(row["rented_p90"]), row["avail_count"],
            ) for row in rows],
        )


def load_vast_metrics(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """公式metricsの avail_p10 を variant 別に読み出す。市場・地域は混ぜない。"""
    cutoff = iso_z(now - timedelta(days=30))
    variants = conn.execute(
        "SELECT gpu_variant, MAX(timestamp) AS latest FROM vast_metric_points "
        "WHERE timestamp >= ? AND timestamp <= ? GROUP BY gpu_variant ORDER BY gpu_variant",
        (cutoff, iso_z(now)),
    ).fetchall()
    output: list[dict[str, Any]] = []
    for variant_row in variants:
        variant = variant_row["gpu_variant"]
        rows = conn.execute(
            "SELECT * FROM vast_metric_points "
            "WHERE gpu_variant = ? AND timestamp >= ? AND timestamp <= ? ORDER BY timestamp",
            (variant, cutoff, iso_z(now)),
        ).fetchall()
        points = [(row["timestamp"], Decimal(row["avail_p10"])) for row in rows]
        if not points:
            continue
        current = points[-1][1]
        stats7 = window_stats(points, now, days=7, expected_step_hours=1)
        stats30 = window_stats(points, now, days=30, expected_step_hours=1)
        avg7 = stats7[0] if stats7 else None
        avg30 = stats30[0] if stats30 else None
        prior24 = nearest_value(points, now - timedelta(hours=24), tolerance_hours=2)
        family, _ = normalize_gpu(variant)
        output.append({
            "gpu_variant": variant,
            "gpu_family": family,
            "region": VAST_METRIC_REGION,
            "market_type": VAST_METRIC_MARKET,
            "current": current,
            "avg7": avg7,
            "avg30": avg30,
            "drop7": percent_change(current, avg7) if avg7 is not None else None,
            "drop30": percent_change(current, avg30) if avg30 is not None else None,
            "drop24": percent_change(current, prior24) if prior24 is not None else None,
            "points": points,
            "available_count": rows[-1]["avail_count"],
            "observed_at": rows[-1]["timestamp"],
            "coverage_days_30": stats30[2] if stats30 else 0,
        })
    return output


def fetch_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 45,
    retries: int = 3,
) -> dict[str, Any]:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    request_headers.update(headers or {})
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(url, headers=request_headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise TrackerError(f"JSON解析失敗: {url}") from exc
            if not isinstance(data, dict):
                raise TrackerError(f"JSONトップレベルがobjectでない: {url}")
            return data
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt + 1 >= retries:
                raise TrackerError(f"HTTP {exc.code}: {url}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt + 1 >= retries:
                raise TrackerError(f"取得失敗: {url} ({exc})") from exc
        time.sleep(1.2 * (attempt + 1))
    raise TrackerError(f"取得失敗: {url} ({last_error})")


def fetch_all_pages(url: str, base_params: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    seen_tokens: set[str] = set()
    for _page in range(20):
        params = dict(base_params)
        if page_token:
            params["pageToken"] = page_token
        data = fetch_json(url, params=params, timeout=90)
        page_items = data.get("items")
        if not isinstance(page_items, list):
            raise TrackerError(f"{url}: items が配列でない")
        items.extend(page_items)
        page_token = str(data.get("nextPageToken") or "")
        if not page_token:
            return items
        if page_token in seen_tokens:
            raise TrackerError(f"{url}: pageToken が循環")
        seen_tokens.add(page_token)
    raise TrackerError(f"{url}: ページ数上限超過")


def fetch_nebius(now: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    current = fetch_all_pages(NEBIUS_CURRENT_URL, {"pageSize": 100})
    start = now - timedelta(days=30)
    series = fetch_all_pages(NEBIUS_SERIES_URL, {
        "filters.startTime": iso_z(start),
        "filters.endTime": iso_z(now),
        "aggregation.granularity": "GRANULARITY_HOUR_1",
        "aggregation.method": "METHOD_AVG_PRICE",
        "pageSize": 100,
    })
    snapshot_data = fetch_json(NEBIUS_CURRENT_URL, params={"pageSize": 1}, timeout=30)
    snapshot_raw = snapshot_data.get("snapshotTime")
    snapshot_time = iso_z(parse_timestamp(snapshot_raw)) if snapshot_raw else None
    return current, series, snapshot_time


def fetch_vast(now: datetime) -> tuple[list[dict[str, Any]], int]:
    observed_at = iso_z(now)
    headers: dict[str, str] = {}
    api_key = os.environ.get("VAST_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    rows: list[dict[str, Any]] = []
    quarantined = 0
    for api_type, market_type in VAST_MARKETS:
        for variant in VAST_VARIANTS:
            query = {
                "type": api_type,
                "limit": 1000,
                "gpu_name": {"eq": variant},
                "num_gpus": {"eq": 1},
                "rentable": {"eq": True},
                "order": [["dph_total", "asc"]],
            }
            data = fetch_json(
                VAST_BUNDLES_URL,
                params={"q": json.dumps(query, separators=(",", ":"))},
                headers=headers,
                timeout=45,
            )
            if data.get("success") is False:
                raise TrackerError(f"Vast.ai API error ({market_type}/{variant}): {data.get('error') or data.get('msg')}")
            offers = data.get("offers")
            if not isinstance(offers, list):
                raise TrackerError(f"Vast.ai offers が配列でない ({market_type}/{variant})")
            result = aggregate_vast_offers(offers, market_type=market_type, observed_at=observed_at)
            rows.extend(result["rows"])
            quarantined += len(result["quarantined"])
            time.sleep(0.12)
    if not rows:
        raise TrackerError("Vast.ai: 対象GPUのrentable単体オファーが0件")
    return rows, quarantined


def _metric_avail_counts(supply: Any) -> dict[int, int | None]:
    """supply_demand を unix秒で突き合わせ。欠損は None のまま残す。"""
    if not isinstance(supply, dict) or not isinstance(supply.get("timestamps"), list):
        return {}
    verified = supply.get("avail_verified")
    unverified = supply.get("avail_unverified")
    counts: dict[int, int | None] = {}
    for index, raw_ts in enumerate(supply["timestamps"]):
        try:
            key = int(parse_unix_timestamp(raw_ts, "supply_demand.timestamp").timestamp())
            if not isinstance(verified, list) or not isinstance(unverified, list):
                counts[key] = None
                continue
            if index >= len(verified) or index >= len(unverified):
                counts[key] = None
                continue
            left = parse_count(verified[index], "avail_verified")
            right = parse_count(unverified[index], "avail_unverified")
            counts[key] = None if left is None or right is None else left + right
        except TrackerError:
            continue
    return counts


def fetch_vast_metrics(now: datetime) -> tuple[list[dict[str, Any]], int] | None:
    """公式履歴を取得。ホストAPIキー未設定ならリクエストせず None。"""
    api_key = os.environ.get("VAST_HOST_API_KEY")
    if not api_key:
        return None
    params = {
        "gpu_name": "all",
        "verified": "all",
        "hosting_type": "all",
        "num_gpus": "all",
        "start": int((now - timedelta(days=30)).timestamp()),
        "end": int(now.timestamp()),
        "step": 3600,
    }
    data = fetch_json(
        VAST_METRICS_URL,
        params=params,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=90,
    )
    if data.get("success") is False:
        raise TrackerError(f"Vast.ai metrics API error: {data.get('error') or data.get('msg')}")
    gpus = data.get("gpus")
    if not isinstance(gpus, dict) or not gpus:
        raise TrackerError("Vast.ai metrics gpus が空")
    rows: list[dict[str, Any]] = []
    quarantined = 0
    optional_fields = tuple(field for field in VAST_METRIC_PRICE_FIELDS if field != "avail_p10")
    for gpu_name, payload in sorted(gpus.items()):
        try:
            if not isinstance(payload, dict):
                raise TrackerError("metrics GPU payload が object でない")
            variant = _require_text(gpu_name, "metrics.gpu_name")
            counts = _metric_avail_counts(payload.get("supply_demand"))
            pricing = payload.get("pricing")
            if not isinstance(pricing, dict):
                raise TrackerError("pricing が object でない")
            stamps = pricing.get("timestamps")
            lows = pricing.get("avail_p10")
            if not isinstance(stamps, list) or not isinstance(lows, list) or len(stamps) != len(lows):
                raise TrackerError("timestamps / avail_p10 が不一致")
            arrays = {field: pricing.get(field) for field in optional_fields}
            for index, raw_ts in enumerate(stamps):
                dt = parse_unix_timestamp(raw_ts, "metrics.timestamp")
                low = parse_decimal_price(lows[index], "avail_p10")
                extras = {}
                for field in optional_fields:
                    array = arrays[field]
                    raw = array[index] if isinstance(array, list) and index < len(array) else None
                    extras[field] = parse_optional_decimal_price(raw, field)
                rows.append({
                    "gpu_variant": variant,
                    "timestamp": iso_z(dt),
                    "avail_p10": low,
                    "avail_median": extras["avail_median"],
                    "avail_p90": extras["avail_p90"],
                    "rented_p10": extras["rented_p10"],
                    "rented_median": extras["rented_median"],
                    "rented_p90": extras["rented_p90"],
                    "avail_count": counts.get(int(dt.timestamp())),
                })
        except TrackerError:
            quarantined += 1
    if not rows:
        raise TrackerError("Vast.ai metrics: 有効な価格ポイントが0件")
    return rows, quarantined


def decimal_or_none(value: Decimal | None, places: int = 4) -> float | None:
    if value is None:
        return None
    return float(round(value, places))


def build_dashboard(
    conn: sqlite3.Connection,
    now: datetime,
    *,
    errors: list[dict[str, str]],
    warnings: list[str],
    nebius_snapshot_time: str | None,
) -> dict[str, Any]:
    series: list[dict[str, Any]] = []

    for row in load_nebius(conn, now):
        stats7 = window_stats(row["points"], now, days=7, expected_step_hours=1)
        stats30 = window_stats(row["points"], now, days=30, expected_step_hours=1)
        avg7 = stats7[0] if stats7 else None
        avg30 = stats30[0] if stats30 else None
        prior24 = nearest_value(row["points"], now - timedelta(hours=24), tolerance_hours=2)
        current = row["current"]
        drop24 = percent_change(current, prior24) if prior24 is not None else None
        drop30 = percent_change(current, avg30) if avg30 is not None else None
        drop7 = percent_change(current, avg7) if avg7 is not None else None
        series.append({
            "id": f"nebius:{row['sku_id']}",
            "provider": "Nebius",
            "market_type": "preemptible",
            "gpu": row["gpu"],
            "variant": row["product_title"],
            "region": row["region"],
            "current": decimal_or_none(current),
            "currency": "USD",
            "unit": "USD/GPU-hour",
            "avg7": decimal_or_none(avg7),
            "avg30": decimal_or_none(avg30),
            "drop7": decimal_or_none(drop7, 1),
            "drop30": decimal_or_none(drop30, 1),
            "drop24": decimal_or_none(drop24, 1),
            "points": [[ts, decimal_or_none(price)] for ts, price in row["points"]],
            "effective_time": row["effective_time"],
            "observed_at": row["fetched_at"],
            "offers_count": None,
            "verified_count": None,
            "available_count": None,
            "coverage_days_30": stats30[2] if stats30 else 0,
            "severity": classify_alert(drop30, drop24),
        })

    vast_rows = load_vast(conn, now)
    for row in vast_rows:
        series.append({
            "id": f"vast:{row['market_type']}:{row['gpu_variant']}:{row['region']}",
            "provider": "Vast.ai",
            "market_type": row["market_type"],
            "gpu": row["gpu"],
            "variant": row["gpu_variant"],
            "region": row["region"],
            "current": decimal_or_none(row["current"]),
            "currency": "USD",
            "unit": "USD/GPU-hour",
            "avg7": decimal_or_none(row["avg7"]),
            "avg30": decimal_or_none(row["avg30"]),
            "drop7": decimal_or_none(row["drop7"], 1),
            "drop30": decimal_or_none(row["drop30"], 1),
            "drop24": decimal_or_none(row["drop24"], 1),
            "points": [[ts, decimal_or_none(price)] for ts, price in row["points"]],
            "effective_time": row["observed_at"],
            "observed_at": row["observed_at"],
            "offers_count": row["offers_count"],
            "verified_count": row["verified_count"],
            "available_count": None,
            "coverage_days_30": len({parse_timestamp(ts).date() for ts, _ in row["points"]}),
            "severity": classify_alert(row["drop30"], row["drop24"]),
        })

    for row in load_vast_metrics(conn, now):
        series.append({
            "id": f"vast:{VAST_METRIC_MARKET}:{row['gpu_variant']}:{VAST_METRIC_REGION}",
            "provider": "Vast.ai",
            "market_type": VAST_METRIC_MARKET,
            "gpu": row["gpu_family"],
            "variant": row["gpu_variant"],
            "region": VAST_METRIC_REGION,
            "current": decimal_or_none(row["current"]),
            "currency": "USD",
            "unit": "USD/GPU-hour",
            "avg7": decimal_or_none(row["avg7"]),
            "avg30": decimal_or_none(row["avg30"]),
            "drop7": decimal_or_none(row["drop7"], 1),
            "drop30": decimal_or_none(row["drop30"], 1),
            "drop24": decimal_or_none(row["drop24"], 1),
            "points": [[ts, decimal_or_none(price)] for ts, price in row["points"]],
            "effective_time": row["observed_at"],
            "observed_at": row["observed_at"],
            "offers_count": None,
            "verified_count": None,
            "available_count": row["available_count"],
            "coverage_days_30": row["coverage_days_30"],
            "severity": classify_alert(row["drop30"], row["drop24"]),
        })

    if not series:
        raise TrackerError("表示可能な価格系列が0件")

    severity_order = {"critical": 0, "warning": 1, "watch": 2, "normal": 3}
    alerts = sorted(
        (item for item in series if item["severity"] != "normal"),
        key=lambda item: (
            severity_order[item["severity"]],
            item["drop30"] if item["drop30"] is not None else 0,
            item["drop24"] if item["drop24"] is not None else 0,
        ),
    )
    warnings = list(warnings)
    offer_series = [item for item in series if item["market_type"] in {m for _, m in VAST_MARKETS}]
    vast_days = max((item["coverage_days_30"] for item in offer_series), default=0)
    if offer_series and vast_days < 28:
        warnings.append(
            f"Vast.ai地域別オファーの自前履歴は{vast_days}日分。30日平均比は28日分の蓄積後に算出"
        )
    metric_days = max(
        (item["coverage_days_30"] for item in series if item["market_type"] == VAST_METRIC_MARKET),
        default=0,
    )
    if errors:
        warnings.append("一部プロバイダの取得に失敗。前回データを表示している可能性あり")

    return {
        "meta": {
            "generated_at": iso_z(now),
            "warnings": warnings,
            "errors": errors,
            "nebius_snapshot_time": nebius_snapshot_time,
            "vast_history_days": vast_days,
            "vast_metrics_days": metric_days,
            "methodology": {
                "nebius_avg": "直近7/30日の時間別平均価格に対する現在価格の変化率",
                "vast_avg": "自前取得した日次最安値の単純平均。単体GPU・rentableオファーのみ",
                "vast_metrics": "VAST_HOST_API_KEYがある場合のみ公式 /metrics/gpu/history の avail_p10 を取得。market-metrics / global として地域別オファーと混ぜない",
                "alert": "30日比 -20% 以上または24時間比 -15% 以上で警告。-50%/-30% は重大",
                "causality": "価格下落は供給増・需要減・在庫構成変化のいずれかを示す。GPU余りや中国供給説を断定しない",
            },
            "counterevidence": "Nebius Q3の長期契約側は別指標。スポット価格だけで長期需要や収益動向を否定しない",
            "sources": [
                {"name": "Nebius Spot Prices", "url": "https://nebius.com/spot-prices"},
                {"name": "Nebius API docs", "url": "https://docs.nebius.com/signup-billing/spot-prices"},
                {"name": "Vast.ai API docs", "url": "https://docs.vast.ai/api-reference/search/search-offers"},
            ],
        },
        "series": series,
        "alerts": alerts,
    }


def validate_dashboard(data: dict[str, Any]) -> None:
    def finite(value: Any, label: str, *, positive: bool = False) -> None:
        if value is None:
            return
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise TrackerError(f"{label}が不正: {series_id}")
        if positive and value <= 0:
            raise TrackerError(f"{label}が正でない: {series_id}")

    series_items = data.get("series")
    if not isinstance(series_items, list) or not series_items:
        raise TrackerError("dashboard series が空")
    ids: set[str] = set()
    for item in series_items:
        series_id = item.get("id")
        if not series_id or series_id in ids:
            raise TrackerError(f"series id が空または重複: {series_id!r}")
        ids.add(series_id)
        finite(item.get("current"), "current", positive=True)
        for label in ("avg7", "avg30"):
            finite(item.get(label), label, positive=True)
        for label in ("drop7", "drop30", "drop24"):
            finite(item.get(label), label)
        if item.get("severity") not in {"critical", "warning", "watch", "normal"}:
            raise TrackerError(f"severityが不正: {series_id}")
        available = item.get("available_count")
        if available is not None and (
            isinstance(available, bool) or not isinstance(available, int) or available < 0
        ):
            raise TrackerError(f"available_countが不正: {series_id}")
        if item.get("market_type") == VAST_METRIC_MARKET and item.get("region") != VAST_METRIC_REGION:
            raise TrackerError(f"market-metrics の地域が不正: {series_id}")
        if item.get("market_type") in {m for _, m in VAST_MARKETS} and item.get("region") == VAST_METRIC_REGION:
            raise TrackerError(f"地域別オファーが global に混在: {series_id}")
        for point in item.get("points", []):
            if not isinstance(point, list) or len(point) != 2:
                raise TrackerError(f"point形式が不正: {series_id}")
            parse_timestamp(point[0])
            finite(point[1], "point価格", positive=True)
    for alert in data.get("alerts", []):
        if alert.get("drop30") is None and alert.get("drop24") is None:
            raise TrackerError(f"比較指標なしのアラート: {alert.get('id')}")
        if alert.get("severity") not in {"critical", "warning", "watch", "normal"}:
            raise TrackerError(f"alert severityが不正: {alert.get('id')}")


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            handle.write("\n")
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def record_run(conn: sqlite3.Connection, started: str, finished: str, status: str, errors: list[dict[str, str]]) -> None:
    with conn:
        conn.execute(
            "INSERT INTO fetch_runs (started_at, finished_at, status, errors_json) VALUES (?, ?, ?, ?)",
            (started, finished, status, json.dumps(errors, ensure_ascii=False)),
        )


def prune_old_data(
    conn: sqlite3.Connection,
    now: datetime,
    *,
    nebius_days: int = 30,
    vast_days: int = 90,
    metric_days: int = 90,
) -> None:
    """保持期間を超えたポイントのみ削除。現在値と直近窓は維持する。"""
    with conn:
        conn.execute("DELETE FROM nebius_points WHERE timestamp < ?", (iso_z(now - timedelta(days=nebius_days)),))
        conn.execute("DELETE FROM vast_snapshots WHERE observed_at < ?", (iso_z(now - timedelta(days=vast_days)),))
        conn.execute("DELETE FROM vast_metric_points WHERE timestamp < ?", (iso_z(now - timedelta(days=metric_days)),))


def refresh(args: argparse.Namespace) -> int:
    started = now_utc()
    conn = connect_db(args.db)
    errors: list[dict[str, str]] = []
    warnings: list[str] = []
    snapshot_time: str | None = None
    try:
        if not args.skip_nebius:
            try:
                current, series, snapshot_time = fetch_nebius(started)
                upsert_nebius(conn, current, series, iso_z(now_utc()))
                print(f"Nebius: {len(current)} SKU / {len(series)} series")
            except Exception as exc:  # provider境界で隔離し、meta.errorsへ伝播
                traceback.print_exc()
                errors.append({"provider": "Nebius", "message": str(exc)})
        if not args.skip_vast:
            try:
                rows, quarantined = fetch_vast(started)
                upsert_vast(conn, rows)
                print(f"Vast.ai offers: {len(rows)} region-series / quarantined={quarantined}")
                if quarantined:
                    warnings.append(f"Vast.aiの不正オファー{quarantined}件を集計から除外")
            except Exception as exc:  # provider境界で隔離し、meta.errorsへ伝播
                traceback.print_exc()
                errors.append({"provider": "Vast.ai", "message": str(exc)})
        if not args.skip_vast_metrics:
            try:
                result = fetch_vast_metrics(started)
                if result is None:
                    warnings.append(
                        "VAST_HOST_API_KEY未設定のため Vast.ai 公式 market metrics は取得しない。"
                        "地域別オファーの自前蓄積は継続"
                    )
                else:
                    rows, quarantined = result
                    upsert_vast_metrics(conn, rows)
                    print(f"Vast.ai metrics: {len(rows)} points / quarantined={quarantined}")
                    if quarantined:
                        warnings.append(f"Vast.ai公式metricsの不正ポイント{quarantined}件を除外")
            except Exception as exc:  # provider境界で隔離し、meta.errorsへ伝播
                traceback.print_exc()
                errors.append({"provider": "Vast.ai metrics", "message": str(exc)})

        finished = now_utc()
        prune_old_data(conn, finished)
        try:
            dashboard = build_dashboard(
                conn,
                finished,
                errors=errors,
                warnings=warnings,
                nebius_snapshot_time=snapshot_time,
            )
            validate_dashboard(dashboard)
            write_json_atomic(args.output, dashboard)
        except Exception as exc:
            record_run(conn, iso_z(started), iso_z(now_utc()), "failed", errors + [
                {"provider": "dashboard", "message": str(exc)},
            ])
            raise
        record_run(conn, iso_z(started), iso_z(finished), "failed" if errors else "ok", errors)
        print(f"Alerts: {len(dashboard['alerts'])} / output={args.output}")
        if errors:
            for error in errors:
                print(f"ERROR {error['provider']}: {error['message']}", file=sys.stderr)
            return 1
        return 0
    finally:
        conn.close()


def serve(args: argparse.Namespace) -> int:
    web_dir = BASE / "web"
    if not (web_dir / "index.html").is_file():
        raise TrackerError("web/index.html がない")
    handler = partial(SimpleHTTPRequestHandler, directory=str(web_dir))
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    print(f"http://127.0.0.1:{args.port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GPU rental price watcher")
    sub = parser.add_subparsers(dest="command", required=True)
    refresh_parser = sub.add_parser("refresh", help="API取得 -> SQLite保存 -> dashboard.json生成")
    refresh_parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    refresh_parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    refresh_parser.add_argument("--skip-nebius", action="store_true")
    refresh_parser.add_argument("--skip-vast", action="store_true")
    refresh_parser.add_argument("--skip-vast-metrics", action="store_true")
    refresh_parser.set_defaults(func=refresh)
    serve_parser = sub.add_parser("serve", help="ローカルHTTPサーバ")
    serve_parser.add_argument("--port", type=int, default=8788)
    serve_parser.set_defaults(func=serve)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.func(args)
    except TrackerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
