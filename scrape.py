#!/usr/bin/env python3
"""Self-contained Forever US PvP Horde auction-house scraper and static site builder.

Reads watchlist.json and prices.csv next to this file. Pulls the AHledger
tooltip API (forever.pvp.horde.us), at most 100 ids per call and under 30
requests per minute. Appends to prices.csv, skipping a row when both
minBuyout and median are null, or when observedAt is unchanged. Timestamps
are Europe/Paris.

All ledger math from the original helper is preserved:
  cooking expected yield = makes + masterchef_extra_chance (1.5 at 5/5)
  sale revenue = (1 - ah_cut) * min buyout * expected yield  (5% cut)
  reagent costs stay at full min buyout
  batches of batch_size (100) plus overhead_minutes (2)
  arcanite is profit per cooldown, not a 100-craft g/hr
  buy/wait signals, vendor prices, daily high/low, herb farm value
  alerts: 20% move of the depth-aware price vs its 24h median; pure herbs
  are silent when herb_alerts is reagent_herbs_only; thin items never alert

Depth-aware prices: AHledger exposes no per-listing depth (tooltip, prices,
structure and deals were checked), so every "current price" is the capped
min buyout: min(max(minBuyout, 0.7 * 7-day median of stored minBuyout),
current listing median). An item is thin when under 20 units, or under
3 hours of estimated sales (settings.thin_hours_of_sales), are listed;
thin prices stay out of profit math, buy signals and alerts.
data.json carries a status block (observed_at, built_at, stale, reason).

Writes docs/index.html and docs/data.json, plus run.json and alerts.json
for the GitHub Actions workflow. Does not touch the Cursor canvas or the
box-side routine.

Usage:
  python3 scrape.py                 # pull, append csv, rebuild the site
  python3 scrape.py --margins-only  # rebuild the site from prices.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # pragma: no cover - non-Unix fallback
    fcntl = None

ROOT = Path(__file__).resolve().parent
WATCHLIST_PATH = ROOT / "watchlist.json"
PRICES_PATH = ROOT / "prices.csv"
LAST_TOOLTIP_PATH = ROOT / "last-tooltip.json"
SITE_DIR = ROOT / "docs"
TEMPLATE_PATH = ROOT / "site_template.html"
RUN_PATH = ROOT / "run.json"
ALERTS_PATH = ROOT / "alerts.json"
MARKET = "forever.pvp.horde.us"
TOOLTIP_URL = f"https://api.ahledger.com/v1/tooltip/{MARKET}"
CSV_FIELDS = [
    "timestamp_paris",
    "item_id",
    "name",
    "minBuyout",
    "median",
    "quantity",
    "salesPerDay",
    "observedAt",
]
PARIS = ZoneInfo("Europe/Paris")
DEFAULT_THRESHOLD = 20
MIN_SECONDS_BETWEEN_REQUESTS = 2.1
MAX_HTTP_RETRIES = 3
CHART_WINDOW_DAYS = 14
USER_AGENT = "wickdlol-ah-ledger/1.0"
DEPTH_SOURCE = "fallback"  # no per-listing depth in the AHledger API
DEPTH_CAP = Fraction(7, 10)
THIN_HOURS_OF_SALES = 3.0  # thin when fewer units listed than this many hours of sales
THIN_MIN_UNITS = 20  # or fewer units listed than one N=20 buy
STALE_MINUTES = 90
STALE_PING_MINUTES = 120


def setting_val(settings: dict, key: str, default):
    value = settings.get(key)
    return default if value is None else value


def as_fraction(value: float | Fraction) -> Fraction:
    return value if isinstance(value, Fraction) else Fraction(str(value))


def half_up(value: float | Fraction) -> int:
    number = as_fraction(value)
    if number >= 0:
        return int(number + Fraction(1, 2))
    return int(number - Fraction(1, 2))


def copper(value: float | Fraction | None) -> str:
    if value is None:
        return "n/a"
    rounded = half_up(value)
    sign = "-" if rounded < 0 else ""
    n = abs(rounded)
    gold, rem = divmod(n, 10000)
    silver, cop = divmod(rem, 100)
    if gold:
        return f"{sign}{gold}g {silver}s {cop}c"
    if silver:
        return f"{sign}{silver}s {cop}c"
    return f"{sign}{cop}c"


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return ""
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes or (hours and secs):
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def load_watchlist() -> dict:
    data = json.loads(WATCHLIST_PATH.read_text())
    data.setdefault("settings", {})
    data["settings"].setdefault("masterchef_extra_chance", 0.0)
    data["settings"].setdefault("batch_size", 100)
    data["settings"].setdefault("overhead_minutes", 2)
    data["settings"].setdefault("ah_cut", 0.05)
    data["settings"].setdefault("buy_below_median", 0.15)
    data["settings"].setdefault("target_margin", 0.10)
    data["settings"].setdefault("median_confidence_hours", 24)
    data["settings"].setdefault("alert_move_pct", 0.20)
    data["settings"].setdefault("herb_alerts", "reagent_herbs_only")
    data.setdefault("items", [])
    data.setdefault("recipes", {})
    global THIN_HOURS_OF_SALES, THIN_MIN_UNITS
    if data["settings"].get("thin_hours_of_sales") is not None:
        THIN_HOURS_OF_SALES = float(data["settings"]["thin_hours_of_sales"])
    if data["settings"].get("thin_min_units") is not None:
        THIN_MIN_UNITS = int(data["settings"]["thin_min_units"])
    return data


def expected_yield(recipe: dict, settings: dict) -> float:
    base = float(recipe.get("makes") or 1)
    if recipe.get("profession") == "cooking":
        return base + float(setting_val(settings, "masterchef_extra_chance", 0.0))
    return base


def sale_revenue(sell: float, yld: float, settings: dict) -> Fraction:
    cut = as_fraction(setting_val(settings, "ah_cut", 0.0))
    return as_fraction(sell) * as_fraction(yld) * (1 - cut)


def profit_per_craft(sell: float, yld: float, cost: float, settings: dict) -> Fraction:
    return sale_revenue(sell, yld, settings) - as_fraction(cost)


def load_prices() -> list[dict]:
    if not PRICES_PATH.exists():
        return []
    with PRICES_PATH.open(newline="") as f:
        return list(csv.DictReader(f))


def group_rows_by_id(rows: list[dict]) -> dict[int, list[dict]]:
    grouped: dict[int, list[dict]] = {}
    for row in rows:
        grouped.setdefault(int(row["item_id"]), []).append(row)
    return grouped


def _retry_delay(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            seconds = float(retry_after)
            if seconds > 0:
                return max(MIN_SECONDS_BETWEEN_REQUESTS, min(seconds, 60.0))
        except ValueError:
            pass
    return MIN_SECONDS_BETWEEN_REQUESTS * (2**attempt)


def pull_tooltip(ids: list[int]) -> dict:
    unique_ids = list(dict.fromkeys(int(n) for n in ids))
    if not unique_ids:
        return {"items": []}
    items: list[dict] = []
    market = None
    chunks = [unique_ids[i : i + 100] for i in range(0, len(unique_ids), 100)]
    for index, chunk in enumerate(chunks):
        if index:
            time.sleep(MIN_SECONDS_BETWEEN_REQUESTS)
        url = f"{TOOLTIP_URL}?items={','.join(str(n) for n in chunk)}"
        data = None
        for attempt in range(MAX_HTTP_RETRIES):
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read())
                if not isinstance(data, dict):
                    raise ValueError(f"unexpected tooltip payload type: {type(data).__name__}")
                break
            except urllib.error.HTTPError as exc:
                retryable = exc.code in (408, 429) or 500 <= exc.code < 600
                if not retryable or attempt + 1 >= MAX_HTTP_RETRIES:
                    raise
                delay = _retry_delay(attempt, exc.headers.get("Retry-After") if exc.headers else None)
                time.sleep(delay)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
                if attempt + 1 >= MAX_HTTP_RETRIES:
                    raise
                time.sleep(_retry_delay(attempt))
        market = data.get("market") or market
        items.extend(data.get("items") or [])
    return {"market": market, "items": items}


def append_prices(tooltip: dict, existing: list[dict], now_paris: str) -> tuple[int, int, list[dict]]:
    seen_obs: set[tuple[int, str]] = {
        (int(row["item_id"]), str(row["observedAt"]))
        for row in existing
        if row.get("observedAt")
    }
    latest_no_obs: dict[int, tuple[str, str]] = {}
    for row in existing:
        if not row.get("observedAt"):
            latest_no_obs[int(row["item_id"])] = (
                "" if row.get("minBuyout") is None else str(row.get("minBuyout")),
                "" if row.get("median") is None else str(row.get("median")),
            )
    written = 0
    skipped_unchanged = 0
    new_rows: list[dict] = []
    for item in tooltip.get("items") or []:
        item_id = int(item["id"])
        min_buyout = item.get("minBuyout")
        median_val = item.get("median")
        observed = item.get("observedAt")
        if min_buyout is None and median_val is None:
            continue
        if observed:
            key = (item_id, str(observed))
            if key in seen_obs:
                skipped_unchanged += 1
                continue
            seen_obs.add(key)
        else:
            sig = (
                "" if min_buyout is None else str(min_buyout),
                "" if median_val is None else str(median_val),
            )
            if latest_no_obs.get(item_id) == sig:
                skipped_unchanged += 1
                continue
            latest_no_obs[item_id] = sig
        row = {
            "timestamp_paris": now_paris,
            "item_id": item_id,
            "name": item.get("name") or "",
            "minBuyout": min_buyout,
            "median": median_val,
            "quantity": item.get("quantity"),
            "salesPerDay": item.get("salesPerDay"),
            "observedAt": observed,
        }
        new_rows.append(row)
        written += 1
    if new_rows:
        with PRICES_PATH.open("a+", newline="") as f:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.seek(0, 2)
                size = f.tell()
                new_file = size == 0
                if not new_file:
                    f.seek(size - 1)
                    if f.read(1) != "\n":
                        f.seek(0, 2)
                        f.write("\n")
                    else:
                        f.seek(0, 2)
                writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
                if new_file:
                    writer.writeheader()
                writer.writerows(new_rows)
                f.flush()
            finally:
                if fcntl is not None:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    return written, skipped_unchanged, new_rows


def latest_priced(rows: list[dict]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    best_ts: dict[int, float] = {}
    for row in rows:
        if row.get("minBuyout") in ("", None) and row.get("median") in ("", None):
            continue
        item_id = int(row["item_id"])
        dt = row_time(row)
        ts = dt.timestamp() if dt is not None else float("-inf")
        prev = best_ts.get(item_id)
        if prev is None or ts >= prev:
            best_ts[item_id] = ts
            out[item_id] = row
    return out


def market_observed(priced: dict[int, dict]) -> str | None:
    best_obs: str | None = None
    best_ts: float | None = None
    for row in priced.values():
        obs = row.get("observedAt")
        if not obs:
            continue
        dt = parse_observed(obs)
        if dt is None:
            continue
        ts = dt.timestamp()
        if best_ts is None or ts > best_ts:
            best_ts = ts
            best_obs = obs
    return best_obs


def recipe_cost(recipe: dict, priced: dict[int, dict], current: str | None) -> tuple[int | None, list[str], str]:
    cost = 0
    missing = False
    bits: list[str] = []
    breakdown: list[str] = []
    for reagent in recipe.get("reagents") or []:
        qty = int(reagent["qty"])
        bits.append(f"{qty}× {reagent['name']}")
        price = current_min_buyout(int(reagent["id"]), priced, current)
        if price is None:
            missing = True
            breakdown.append(f"{qty}x {reagent['name']} @ n/a")
            continue
        line_total = price * qty
        cost += line_total
        flag = " (thin)" if item_thin(int(reagent["id"]), priced, current) else ""
        breakdown.append(f"{qty}x {reagent['name']} @ {copper(price)}{flag} = {copper(line_total)}")
    return (None if missing else cost), bits, "; ".join(breakdown)


def gold_hour_fields(recipe: dict, margin_craft: float | Fraction | None, settings: dict) -> dict:
    cast_raw = recipe.get("cast_time_seconds")
    cast = float(cast_raw) if cast_raw not in (None, "", 0) else None
    cooldown = int(recipe.get("cooldown_seconds") or 0)
    fields = {
        "cast_time_seconds": cast,
        "cooldown_seconds": cooldown or None,
        "batch_time_seconds": None,
        "batch_profit": None,
        "gold_per_hour": None,
        "profit_per_cooldown": None,
    }
    if margin_craft is None:
        return fields
    margin_f = as_fraction(margin_craft)
    if cooldown:
        fields["profit_per_cooldown"] = margin_f
        return fields
    batch = int(setting_val(settings, "batch_size", 100))
    overhead = as_fraction(setting_val(settings, "overhead_minutes", 2)) * 60
    if not cast or batch <= 0:
        return fields
    batch_time_f = batch * as_fraction(cast) + overhead
    batch_profit = batch * margin_f
    fields["batch_time_seconds"] = float(batch_time_f)
    fields["batch_profit"] = batch_profit
    fields["gold_per_hour"] = batch_profit * 3600 / batch_time_f if batch_time_f > 0 else None
    return fields


def margins(
    watch: dict,
    rows: list[dict],
    *,
    priced: dict[int, dict] | None = None,
    current: str | None = None,
) -> list[dict]:
    priced = depth_priced(rows, priced)
    current = market_observed(priced) if current is None else current
    settings = watch.get("settings") or {}
    vendor_ids = vendor_item_ids(watch)
    out = []
    for name, recipe in (watch.get("recipes") or {}).items():
        cost, bits, cost_breakdown = recipe_cost(recipe, priced, current)
        yld = expected_yield(recipe, settings)
        row = priced.get(int(recipe["id"]))
        sell = None
        observed = row.get("observedAt") if row else None
        listed_this_snapshot = (
            row is not None
            and row.get("minBuyout") not in ("", None)
            and current is not None
            and observed == current
        )
        if listed_this_snapshot:
            sell = current_min_buyout(int(recipe["id"]), priced, current)
        thin_parts: list[str] = []
        if listed_this_snapshot and item_thin(int(recipe["id"]), priced, current):
            thin_parts.append(thin_label(int(recipe["id"]), name, priced, current))
        for reagent in recipe.get("reagents") or []:
            if int(reagent["id"]) in vendor_ids:
                continue  # a vendor sells it, so a thin ah shelf doesn't matter
            if item_thin(int(reagent["id"]), priced, current):
                thin_parts.append(thin_label(int(reagent["id"]), reagent["name"], priced, current))
        thin = bool(thin_parts)
        margin_craft = None if thin or sell is None or cost is None else profit_per_craft(sell, yld, cost, settings)
        margin_item = None if margin_craft is None or yld == 0 else margin_craft / as_fraction(yld)
        buff_raw = recipe.get("buff")
        buff = str(buff_raw).strip() if buff_raw is not None and str(buff_raw).strip() else None
        entry = {
            "id": int(recipe["id"]),
            "name": name,
            "profession": recipe.get("profession") or "alchemy",
            "buff": buff,
            "expected_yield": yld,
            "reagent_cost": cost,
            "reagent_cost_breakdown": cost_breakdown,
            "mats": ", ".join(bits),
            "min_buyout": sell,
            "margin_per_craft": margin_craft,
            "margin_per_item": margin_item,
            "observedAt": observed if listed_this_snapshot else None,
            "unlisted": sell is None,
            "thin": thin,
            "output_thin": bool(listed_this_snapshot and item_thin(int(recipe["id"]), priced, current)),
            "thin_note": ("thin: " + ", ".join(thin_parts)) if thin else "",
        }
        entry.update(gold_hour_fields(recipe, margin_craft, settings))
        out.append(entry)
    return out


@lru_cache(maxsize=None)
def _parse_observed_cached(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def parse_observed(iso: str | None) -> datetime | None:
    if not iso:
        return None
    return _parse_observed_cached(str(iso))


def current_min_buyout(item_id: int, priced: dict[int, dict], current: str | None) -> int | None:
    row = priced.get(int(item_id))
    if (
        row is None
        or row.get("minBuyout") in ("", None)
        or not current
        or row.get("observedAt") != current
    ):
        return None
    if "_depth_price" in row:
        return row["_depth_price"]
    return csv_number(row["minBuyout"])


def median_7d_buyout(
    rows: list[dict],
    item_id: int,
    current: str | None = None,
    *,
    rows_by_id: dict[int, list[dict]] | None = None,
    min_hours: float = 24.0,
) -> Fraction | None:
    """7-day median of minBuyout from prices.csv; None if <24h of history."""
    snaps: list[tuple[float, int]] = []
    for row in unique_buyout_snapshots(rows, item_id, rows_by_id=rows_by_id):
        observed = parse_observed(row.get("observedAt"))
        val = csv_number(row.get("minBuyout"))
        if observed is None or val is None:
            continue
        snaps.append((observed.timestamp(), val))
    if len(snaps) < 2:
        return None
    end = parse_observed(current) if current else None
    end_ts = end.timestamp() if end is not None else max(ts for ts, _ in snaps)
    cutoff = end_ts - 168 * 3600
    window = [(ts, val) for ts, val in snaps if cutoff <= ts <= end_ts]
    if len(window) < 2:
        return None
    span_hours = (max(ts for ts, _ in window) - min(ts for ts, _ in window)) / 3600
    if span_hours < min_hours:
        return None
    return median_copper([val for _, val in window])


def capped_price(min_buyout: int | None, median_now: int | None, median_7d: Fraction | None) -> int | None:
    """Depth-aware fallback price: min(max(minBuyout, 0.7 * 7d median), current median)."""
    if min_buyout is None:
        return None
    price = Fraction(min_buyout)
    if median_7d:
        price = max(price, DEPTH_CAP * median_7d)
    if median_now:
        price = min(price, Fraction(median_now))
    return half_up(price)


def is_thin_listing(quantity, sales_per_day) -> bool:
    """Thin when under THIN_MIN_UNITS listed, or under THIN_HOURS_OF_SALES of sales listed.

    The literal "quantity < 3 x salesPerDay" rule flagged 87 of 89 items on
    this house (most shelves hold well under a day of sales), so the window
    is hours of sales and lives in watchlist settings as thin_hours_of_sales.
    """
    if quantity in ("", None):
        return False
    qty = float(quantity)
    if qty < THIN_MIN_UNITS:
        return True
    if sales_per_day in ("", None):
        return False
    return qty < float(sales_per_day) * THIN_HOURS_OF_SALES / 24


def depth_series(
    rows: list[dict],
    item_id: int,
    *,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> list[dict]:
    """One depth-aware price per stored snapshot, oldest first.

    Each point's 7d median only uses minBuyouts observed up to that point,
    so history is priced the same way the current snapshot is.
    """
    snaps: list[tuple[float, dict]] = []
    for row in unique_buyout_snapshots(rows, item_id, rows_by_id=rows_by_id):
        observed = parse_observed(row.get("observedAt"))
        if observed is not None:
            snaps.append((observed.timestamp(), row))
    snaps.sort(key=lambda pair: pair[0])
    out: list[dict] = []
    hist: list[tuple[float, int]] = []
    for ts, row in snaps:
        raw = csv_number(row.get("minBuyout"))
        if raw is None:
            continue
        hist.append((ts, raw))
        window = [(t, v) for t, v in hist if ts - 168 * 3600 <= t <= ts]
        med7 = None
        if len(window) >= 2 and (ts - min(t for t, _ in window)) / 3600 >= 24:
            med7 = median_copper([v for _, v in window])
        out.append({
            "ts": ts,
            "observedAt": row.get("observedAt"),
            "raw": raw,
            "price": capped_price(raw, csv_number(row.get("median")), med7),
            "quantity": csv_number(row.get("quantity")),
            "thin": is_thin_listing(row.get("quantity"), row.get("salesPerDay")),
        })
    return out


class DepthPriced(dict):
    """latest_priced() output with depth-aware price and thin flag per row."""


def depth_priced(
    rows: list[dict],
    priced: dict[int, dict] | None = None,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> DepthPriced:
    if isinstance(priced, DepthPriced):
        return priced
    priced = latest_priced(rows) if priced is None else priced
    rows_by_id = group_rows_by_id(rows) if rows_by_id is None else rows_by_id
    out = DepthPriced()
    for item_id, row in priced.items():
        copy = dict(row)
        raw = csv_number(row.get("minBuyout"))
        med7 = median_7d_buyout(rows, item_id, row.get("observedAt"), rows_by_id=rows_by_id)
        copy["_raw_min"] = raw
        copy["_depth_price"] = capped_price(raw, csv_number(row.get("median")), med7)
        copy["_thin"] = is_thin_listing(row.get("quantity"), row.get("salesPerDay"))
        out[item_id] = copy
    return out


def raw_min_buyout(item_id: int, priced: dict[int, dict], current: str | None) -> int | None:
    row = priced.get(int(item_id))
    if row is None or row.get("minBuyout") in ("", None) or not current or row.get("observedAt") != current:
        return None
    return csv_number(row["minBuyout"])


def item_thin(item_id: int, priced: dict[int, dict], current: str | None) -> bool:
    row = priced.get(int(item_id))
    if row is None or not current or row.get("observedAt") != current:
        return False
    if "_thin" in row:
        return bool(row["_thin"])
    return is_thin_listing(row.get("quantity"), row.get("salesPerDay"))


def vendor_item_ids(watch: dict) -> set[int]:
    return {int(it["id"]) for it in watch.get("items") or [] if it.get("vendor")}


def thin_label(item_id: int, name: str, priced: dict[int, dict], current: str | None) -> str:
    qty = current_quantity(item_id, priced, current)
    return f"{name.lower()} (thin, {qty if qty is not None else 'n/a'} listed)"


def current_quantity(item_id: int, priced: dict[int, dict], current: str | None) -> int | None:
    row = priced.get(int(item_id))
    if row is None or not current or row.get("observedAt") != current:
        return None
    return csv_number(row.get("quantity"))


def latest_sales_per_day(
    item_id: int,
    priced: dict[int, dict],
    current: str | None = None,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> float | None:
    snap = priced.get(int(item_id))
    if snap and (not current or snap.get("observedAt") == current):
        val = csv_number(snap.get("salesPerDay"), "float")
        if val is not None:
            return val
    if rows_by_id is not None:
        best_ts: float | None = None
        best_val: float | None = None
        for row in rows_by_id.get(int(item_id), []):
            val = csv_number(row.get("salesPerDay"), "float")
            if val is None:
                continue
            if current and row.get("observedAt") == current:
                return val
            dt = row_time(row)
            ts = dt.timestamp() if dt is not None else float("-inf")
            if best_ts is None or ts >= best_ts:
                best_ts = ts
                best_val = val
        if best_val is not None:
            return best_val
    if snap:
        return csv_number(snap.get("salesPerDay"), "float")
    return None


def window_buyouts(
    rows: list[dict],
    item_id: int,
    current: str | None,
    hours: float,
    *,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> list[int]:
    end = parse_observed(current)
    if end is None:
        return []
    end_ts = end.timestamp()
    cutoff = end_ts - hours * 3600
    out: list[int] = []
    for row in unique_buyout_snapshots(rows, item_id, rows_by_id=rows_by_id):
        observed = parse_observed(row.get("observedAt"))
        if observed is None:
            continue
        ts = observed.timestamp()
        if cutoff <= ts <= end_ts:
            val = csv_number(row.get("minBuyout"))
            if val is not None:
                out.append(val)
    return out


def median_copper(values: list[int]) -> Fraction | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return Fraction(ordered[mid])
    return (Fraction(ordered[mid - 1]) + Fraction(ordered[mid])) / 2


def history_span_hours(
    rows: list[dict],
    item_id: int,
    *,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> float | None:
    item_rows = rows_by_id.get(int(item_id), []) if rows_by_id is not None else rows
    times: list[float] = []
    for row in item_rows:
        if rows_by_id is None and int(row["item_id"]) != int(item_id):
            continue
        if row.get("minBuyout") in ("", None):
            continue
        observed = parse_observed(row.get("observedAt"))
        if observed is not None:
            times.append(observed.timestamp())
    if not times:
        return None
    if len(times) == 1:
        return 0.0
    return (max(times) - min(times)) / 3600


def floor_copper(value: Fraction | None) -> int | None:
    if value is None or value < 0:
        return None
    return int(value)


def reagent_caps(reagent_id: int, watch: dict, priced: dict[int, dict], current: str | None, settings: dict) -> tuple[Fraction | None, Fraction | None]:
    max_buys: list[Fraction] = []
    targets: list[Fraction] = []
    impossible_target = False
    margin = as_fraction(setting_val(settings, "target_margin", 0.0))
    for recipe in (watch.get("recipes") or {}).values():
        qty = 0
        for reagent in recipe.get("reagents") or []:
            if int(reagent["id"]) == int(reagent_id):
                qty = int(reagent["qty"])
                break
        if qty <= 0:
            continue
        sell = current_min_buyout(int(recipe["id"]), priced, current)
        if sell is None:
            continue
        if item_thin(int(recipe["id"]), priced, current) or any(
            item_thin(int(r["id"]), priced, current)
            for r in recipe.get("reagents") or []
            if int(r["id"]) not in vendor_item_ids(watch)
        ):
            continue
        this_price = current_min_buyout(reagent_id, priced, current)
        if this_price is None:
            continue
        other = 0
        missing = False
        for reagent in recipe.get("reagents") or []:
            rid = int(reagent["id"])
            if rid == int(reagent_id):
                continue
            price = current_min_buyout(rid, priced, current)
            if price is None:
                missing = True
                break
            other += price * int(reagent["qty"])
        if missing:
            continue
        yld = expected_yield(recipe, settings)
        revenue = sale_revenue(sell, yld, settings)
        profit = revenue - (other + this_price * qty)
        if profit < 0:
            continue
        max_p = (revenue - other) / qty
        target_p = ((1 - margin) * revenue - other) / qty
        if max_p >= 0:
            max_buys.append(max_p)
        if target_p >= 0:
            targets.append(target_p)
        else:
            impossible_target = True
    max_buy = min(max_buys) if max_buys else None
    target = None if (impossible_target or not targets) else min(targets)
    if max_buy is not None and target is not None and target > max_buy:
        target = max_buy
    return max_buy, target


def buy_signals(
    watch: dict,
    rows: list[dict],
    *,
    priced: dict[int, dict] | None = None,
    current: str | None = None,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> list[dict]:
    rows_by_id = group_rows_by_id(rows) if rows_by_id is None else rows_by_id
    priced = depth_priced(rows, priced, rows_by_id)
    current = market_observed(priced) if current is None else current
    settings = watch.get("settings") or {}
    below = as_fraction(setting_val(settings, "buy_below_median", 0.0))
    confidence_hours = float(setting_val(settings, "median_confidence_hours", 24))
    out: list[dict] = []
    for item in watch.get("items") or []:
        if item.get("role") != "reagent":
            continue
        item_id = int(item["id"])
        current_price = current_min_buyout(item_id, priced, current)
        thin = item_thin(item_id, priced, current)
        listed = current_quantity(item_id, priced, current)
        end_dt = parse_observed(current)
        depth_24h = [
            point["price"]
            for point in depth_series(rows, item_id, rows_by_id=rows_by_id)
            if end_dt is not None and point["price"] is not None and end_dt.timestamp() - 24 * 3600 <= point["ts"] <= end_dt.timestamp()
        ]
        buyouts_24h = window_buyouts(rows, item_id, current, 24, rows_by_id=rows_by_id)
        buyouts_7d = window_buyouts(rows, item_id, current, 168, rows_by_id=rows_by_id)
        median_24h = median_copper(depth_24h)
        span = history_span_hours(rows, item_id, rows_by_id=rows_by_id)
        has_7d = span is not None and span >= 168
        median_7d = median_copper(buyouts_7d) if has_7d else None
        max_buy, target = reagent_caps(item_id, watch, priced, current, settings)
        max_buy_c = floor_copper(max_buy)
        target_c = floor_copper(target)
        vendor_price = item.get("vendor_price")
        if vendor_price in ("", None):
            vendor_price = None
        else:
            vendor_price = int(vendor_price)
        vs_24h = None
        if current_price is not None and median_24h not in (None, 0):
            vs_24h = (as_fraction(current_price) - median_24h) / median_24h * 100
        vs_7d = None
        if current_price is not None and median_7d not in (None, 0):
            vs_7d = (as_fraction(current_price) - median_7d) / median_7d * 100
        low_confidence = span is None or span < confidence_hours
        signal = None
        if current_price is not None:
            if vendor_price is not None and current_price > vendor_price:
                signal = "buy from vendor"
            elif thin:
                signal = "thin"
            else:
                under_target = target_c is not None and current_price <= target_c
                cheap = (
                    median_24h is not None
                    and current_price <= median_24h * (1 - below)
                )
                if under_target and cheap:
                    signal = "BUY"
                elif under_target:
                    signal = "GOOD"
                else:
                    signal = "WAIT"
                if low_confidence and signal:
                    signal = f"{signal} (low confidence)"
        out.append({
            "name": item["name"],
            "id": item_id,
            "current": current_price,
            "listed": listed,
            "median_24h": median_24h,
            "snapshots_24h": len(buyouts_24h),
            "vs_24h": vs_24h,
            "median_7d": median_7d,
            "snapshots_7d": len(buyouts_7d) if has_7d else 0,
            "vs_7d": vs_7d,
            "has_7d": has_7d,
            "max_buy": max_buy_c,
            "target": target_c,
            "vendor_price": vendor_price,
            "vendor_stack": item.get("vendor_stack"),
            "low_confidence": low_confidence,
            "signal": signal,
            "thin": thin,
        })
    return out



def to_paris(iso: str | None) -> datetime | None:
    observed = parse_observed(iso)
    return observed.astimezone(PARIS) if observed else None


def paris_day_key(iso: str | None) -> str | None:
    observed = to_paris(iso)
    return observed.strftime("%Y-%m-%d") if observed else None


def format_paris_clock(iso: str | None) -> str:
    observed = to_paris(iso)
    return observed.strftime("%H:%M") if observed else ""


def unique_buyout_snapshots(
    rows: list[dict],
    item_id: int,
    *,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> list[dict]:
    item_rows = rows_by_id.get(int(item_id), []) if rows_by_id is not None else rows
    by_obs: dict[str, dict] = {}
    for row in item_rows:
        if rows_by_id is None and int(row["item_id"]) != int(item_id):
            continue
        observed = row.get("observedAt")
        if not observed or row.get("minBuyout") in ("", None):
            continue
        by_obs[str(observed)] = row
    return list(by_obs.values())


def daily_ranges(
    rows: list[dict],
    item_id: int,
    *,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> list[dict]:
    by_day: dict[str, list[dict]] = {}
    for row in unique_buyout_snapshots(rows, item_id, rows_by_id=rows_by_id):
        day = paris_day_key(row.get("observedAt"))
        if not day:
            continue
        by_day.setdefault(day, []).append(row)
    out: list[dict] = []
    for day in sorted(by_day):
        points = by_day[day]
        buys = []
        for row in points:
            price = csv_number(row.get("minBuyout"))
            dt = parse_observed(row.get("observedAt"))
            if price is not None and dt is not None:
                buys.append((price, dt.timestamp(), row["observedAt"]))
        if not buys:
            continue
        high = max(price for price, _, _ in buys)
        low = min(price for price, _, _ in buys)
        high_at = min((ts, obs) for price, ts, obs in buys if price == high)[1]
        low_at = min((ts, obs) for price, ts, obs in buys if price == low)[1]
        meds: list[tuple[int, float, str]] = []
        for row in points:
            med_val = csv_number(row.get("median"))
            dt = parse_observed(row.get("observedAt"))
            if med_val is not None and dt is not None:
                meds.append((med_val, dt.timestamp(), row["observedAt"]))
        rec = {
            "day": day,
            "high": high,
            "high_at": high_at,
            "low": low,
            "low_at": low_at,
            "snapshots": len(buys),
            "median_high": None,
            "median_high_at": None,
            "median_low": None,
            "median_low_at": None,
        }
        if meds:
            rec["median_high"] = max(price for price, _, _ in meds)
            rec["median_low"] = min(price for price, _, _ in meds)
            rec["median_high_at"] = min((ts, obs) for price, ts, obs in meds if price == rec["median_high"])[1]
            rec["median_low_at"] = min((ts, obs) for price, ts, obs in meds if price == rec["median_low"])[1]
        out.append(rec)
    return out


def latest_paris_day(rows: list[dict], *, current: str | None = None) -> str:
    obs = current if current is not None else market_observed(latest_priced(rows))
    day = paris_day_key(obs) if obs else None
    return day or datetime.now(PARIS).strftime("%Y-%m-%d")


def csv_number(value, kind: str = "int"):
    if value in ("", None):
        return None
    if kind == "float":
        return float(value)
    return int(float(value))


def is_herb(item: dict) -> bool:
    return item.get("role") == "herb" or "herb" in (item.get("tags") or [])


def is_reagent_herb(item: dict) -> bool:
    return item.get("role") == "reagent" and "herb" in (item.get("tags") or [])


def is_pure_herb(item: dict) -> bool:
    return item.get("role") == "herb"


def farm_value(median_val, sales_per_day, listed) -> Fraction | None:
    if median_val is None or sales_per_day is None or listed is None:
        return None
    listed_n = int(listed)
    if listed_n <= 0:
        return None
    ratio = as_fraction(sales_per_day) / as_fraction(listed_n)
    if ratio < 0:
        ratio = Fraction(0)
    elif ratio > 1:
        ratio = Fraction(1)
    return as_fraction(median_val) * ratio


def herb_rows(
    watch: dict,
    rows: list[dict],
    *,
    priced: dict[int, dict] | None = None,
    current: str | None = None,
    today: str | None = None,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> tuple[list[dict], list[str]]:
    """Latest snapshot stats for each herb, plus names with no price this snapshot."""
    rows_by_id_arg = rows_by_id
    priced = depth_priced(rows, priced, rows_by_id_arg)
    market = market_observed(priced) if current is None else current
    today = latest_paris_day(rows, current=market) if today is None else today
    rows_by_id = group_rows_by_id(rows) if rows_by_id is None else rows_by_id
    ranked: list[dict] = []
    missing: list[str] = []
    for item in watch.get("items") or []:
        if not is_herb(item):
            continue
        item_id = int(item["id"])
        snap = priced.get(item_id)
        on_latest = bool(
            snap
            and market
            and snap.get("observedAt") == market
            and snap.get("minBuyout") not in ("", None)
        )
        if snap is None or not on_latest:
            missing.append(item["name"])
            continue
        buy = current_min_buyout(item_id, priced, market)
        med = csv_number(snap.get("median"))
        listed = csv_number(snap.get("quantity"))
        sales = csv_number(snap.get("salesPerDay"), "float")
        today_row = next((day for day in daily_ranges(rows, item_id, rows_by_id=rows_by_id) if day["day"] == today), None)
        ranked.append(
            {
                "id": item_id,
                "name": item["name"],
                "skill": item.get("herbalism_skill"),
                "min_buyout": buy,
                "median": med,
                "listed": listed,
                "sales": sales,
                "farm_value": farm_value(med, sales, listed),
                "today": today_row,
                "on_latest": on_latest,
                "thin": item_thin(item_id, priced, market),
            }
        )
    return ranked, missing


def print_herb_ranks(
    watch: dict,
    rows: list[dict],
    *,
    herbs_data: tuple[list[dict], list[str]] | None = None,
) -> None:
    ranked, missing = herb_rows(watch, rows) if herbs_data is None else herbs_data
    print(
        "\nherbs by farm value "
        "(median * min(1, salesPerDay / units listed); blank if median, sales, or listed is missing)"
    )
    by_farm = sorted(
        ranked,
        key=lambda r: (r["farm_value"] is None, -(r["farm_value"] or 0)),
    )
    for i, row in enumerate(by_farm, 1):
        fv = copper(half_up(row["farm_value"])) if row["farm_value"] is not None else "blank"
        sales = format_sales(row["sales"])
        listed = "n/a" if row["listed"] is None else str(row["listed"])
        print(
            f"  {i:2}. {row['name']}: farm {fv}, "
            f"min {copper(row['min_buyout'])}, median {copper(row['median'])}, "
            f"listed {listed}, sales/day {sales}, skill {row['skill']}"
        )
    print("\nherbs by raw price (min buyout)")
    by_price = sorted(
        ranked,
        key=lambda r: (r["min_buyout"] is None, -(r["min_buyout"] or 0)),
    )
    for i, row in enumerate(by_price, 1):
        sales = format_sales(row["sales"])
        listed = "n/a" if row["listed"] is None else str(row["listed"])
        print(
            f"  {i:2}. {row['name']}: min {copper(row['min_buyout'])}, "
            f"median {copper(row['median'])}, listed {listed}, sales/day {sales}"
        )
    if missing:
        print("\nherbs with no min buyout on the latest snapshot: " + ", ".join(missing))


def print_daily_ranges(
    watch: dict,
    rows: list[dict],
    *,
    today: str | None = None,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> None:
    today = latest_paris_day(rows) if today is None else today
    rows_by_id = group_rows_by_id(rows) if rows_by_id is None else rows_by_id
    print(
        f"\ndaily high/low for {today} europe/paris "
        "(max/min minBuyout from our snapshots, deduped by observedAt; "
        "short spikes between 20-45 min pulls can be missed)"
    )
    history: list[tuple[str, list[dict]]] = []
    for item in watch.get("items") or []:
        days = daily_ranges(rows, int(item["id"]), rows_by_id=rows_by_id)
        history.append((item["name"], days))
        today_row = next((day for day in days if day["day"] == today), None)
        if today_row is None:
            print(f"  {item['name']}: blank (no min buyout today)")
            continue
        median_bit = ""
        if today_row["median_high"] is not None:
            median_bit = (
                f", median {copper(today_row['median_low'])} at {format_paris_clock(today_row['median_low_at'])}"
                f"–{copper(today_row['median_high'])} at {format_paris_clock(today_row['median_high_at'])}"
            )
        print(
            f"  {item['name']}: high {copper(today_row['high'])} at {format_paris_clock(today_row['high_at'])}, "
            f"low {copper(today_row['low'])} at {format_paris_clock(today_row['low_at'])}"
            f"{median_bit}, {today_row['snapshots']} snapshots"
        )
    print("\nlast 7 days (paris calendar days with snapshots)")
    cutoff = today
    for name, days in history:
        recent = [day for day in days if day["day"] <= cutoff][-7:]
        if not recent:
            continue
        bits = []
        for day in recent:
            bits.append(
                f"{day['day']} high {copper(day['high'])} at {format_paris_clock(day['high_at'])}, "
                f"low {copper(day['low'])} at {format_paris_clock(day['low_at'])}"
            )
        print(f"  {name}: " + " | ".join(bits))


def format_sales(value) -> str:
    if value is None:
        return "n/a"
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.1f}"


def format_sales_day(value) -> str:
    if value is None:
        return "n/a"
    number = float(value)
    if number < 10:
        rounded = round(number, 1)
        if rounded >= 10 or rounded.is_integer():
            return f"{int(rounded)}/day"
        return f"{rounded:.1f}/day"
    return f"{half_up(number)}/day"


def format_pct(value: Fraction | float | None) -> str:
    if value is None:
        return ""
    number = float(value)
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.1f}%"


def print_buy_signals(rows: list[dict], settings: dict) -> None:
    below = float(setting_val(settings, "buy_below_median", 0.0)) * 100
    margin = float(setting_val(settings, "target_margin", 0.0)) * 100
    hours = setting_val(settings, "median_confidence_hours", 24)
    print(f"\nbuy or wait (buy if >={below:g}% below 24h median and at or under target; target leaves {margin:g}% margin; low confidence until {hours}h of rows)")
    for row in rows:
        if row["signal"] is None and row["current"] is None:
            print(f"  {row['name']}: blank (no current min buyout)")
            continue
        vendor = f", vendor {copper(row['vendor_price'])}" if row["vendor_price"] is not None else ""
        listed = "n/a" if row["listed"] is None else str(row["listed"])
        med7 = ""
        if row.get("has_7d") and row.get("median_7d") is not None:
            med7 = f", 7d median {copper(row['median_7d'])} ({row['snapshots_7d']} snapshots, {format_pct(row['vs_7d'])})"
        print(
            f"  {row['name']}: {row['signal']}, "
            f"current {copper(row['current'])}, "
            f"24h median {copper(row['median_24h'])} ({row['snapshots_24h']} snapshots, {format_pct(row['vs_24h'])}){med7}, "
            f"target {copper(row['target']) if row['target'] is not None else ''}, "
            f"max buy {copper(row['max_buy']) if row['max_buy'] is not None else ''}, "
            f"listed {listed}{vendor}"
        )


def print_margins(rows: list[dict], settings: dict) -> None:
    chance = float(setting_val(settings, "masterchef_extra_chance", 0.0))
    batch = int(setting_val(settings, "batch_size", 100))
    overhead = setting_val(settings, "overhead_minutes", 2)
    cut = float(setting_val(settings, "ah_cut", 0.0))
    print(f"masterchef_extra_chance={chance} (cooking only; extra result treated as +1 item)")
    print(f"batch_size={batch}, overhead_minutes={overhead}, ah_cut={cut} (all profits after the ah cut)")
    for group, heading in (("alchemy", "alchemy"), ("cooking", "cooking (masterchef 5/5)")):
        print(f"\n{heading}")
        for row in rows:
            if row["profession"] != group:
                continue
            if row["unlisted"]:
                print(f"  {row['name']}: n/a (unlisted this snapshot), mats {copper(row['reagent_cost'])}")
                continue
            line = (
                f"  {row['name']}: sell {copper(row['min_buyout'])}, "
                f"mats {copper(row['reagent_cost'])}, "
                f"yield {row['expected_yield']:g}, "
                f"margin/craft {copper(row['margin_per_craft'])}, "
                f"margin/item {copper(row['margin_per_item'])} "
                f"(after {cut*100:g}% ah cut)"
            )
            print(line)

    print("\ngold/hour (ranked)")
    ranked = sorted(
        rows,
        key=lambda r: (
            r["gold_per_hour"] is None,
            -(r["gold_per_hour"] or 0),
        ),
    )
    for row in ranked:
        cast = format_duration(row["cast_time_seconds"])
        if row["cooldown_seconds"]:
            print(
                f"  {row['name']}: cast {cast}, "
                f"{format_duration(row['cooldown_seconds'])} cooldown, "
                f"profit/cd {copper(row['profit_per_cooldown'])} "
                f"(not scored as a {batch}-craft batch)"
            )
            continue
        if row["unlisted"] or row["gold_per_hour"] is None:
            print(f"  {row['name']}: cast {cast}, batch time/profit/g/hr blank (unlisted)")
            continue
        print(
            f"  {row['name']}: cast {cast}, "
            f"batch time {format_duration(row['batch_time_seconds'])}, "
            f"batch profit {copper(row['batch_profit'])}, "
            f"g/hr {copper(row['gold_per_hour'])}"
        )


def format_paris_short(iso: str | None) -> str:
    observed = to_paris(iso)
    if not observed:
        return "n/a"
    months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    return f"{observed.day} {months[observed.month - 1]} {observed:%H:%M}"


def snapshot_label(dt: datetime) -> str:
    local = dt.astimezone(PARIS)
    months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    return f"{local.day} {months[local.month - 1]} {local:%H:%M} europe/paris"


def format_day_label(day: str) -> str:
    parts = day.split("-")
    if len(parts) != 3:
        return day
    dt = datetime(int(parts[0]), int(parts[1]), int(parts[2]), 12, 0, 0, tzinfo=timezone.utc)
    months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    return f"{dt.day} {months[dt.month - 1]}"


def money(value) -> dict:
    if value is None:
        return {"copper": None, "text": "n/a"}
    return {"copper": half_up(value), "text": copper(value)}


def money_blank(value) -> dict:
    if value is None:
        return {"copper": None, "text": ""}
    return {"copper": half_up(value), "text": copper(value)}


def range_cell(day: dict | None, kind: str) -> str:
    if not day:
        return ""
    price = day["high"] if kind == "high" else day["low"]
    at = day["high_at"] if kind == "high" else day["low_at"]
    return f"{copper(price)} · {format_paris_clock(at)}"


def change_pct(
    rows: list[dict],
    item_id: int,
    hours: float,
    *,
    current: str | None = None,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> str:
    snaps = unique_buyout_snapshots(rows, item_id, rows_by_id=rows_by_id)
    mine = []
    for row in snaps:
        dt = parse_observed(row.get("observedAt"))
        if dt is not None:
            mine.append((dt.timestamp(), row))
    if len(mine) < 2:
        return "n/a"
    mine.sort(key=lambda pair: pair[0])
    t1, last = mine[-1]
    if current is not None and last.get("observedAt") != current:
        return "n/a"
    target = t1 - hours * 3600
    min_age = hours * 3600 * 0.75
    max_age = hours * 3600 * 1.25
    candidates = [
        (ts, row)
        for ts, row in mine[:-1]
        if min_age <= (t1 - ts) <= max_age
    ]
    if not candidates:
        return "n/a"
    _, best = min(candidates, key=lambda pair: abs(pair[0] - target))
    prev = csv_number(best["minBuyout"])
    curr = csv_number(last["minBuyout"])
    if prev in (None, 0) or curr is None:
        return "n/a"
    pct = (Fraction(curr) - Fraction(prev)) / Fraction(prev) * 100
    return format_pct(pct)


def sales_trend_7d(
    rows: list[dict],
    item_id: int,
    *,
    rows_by_id: dict[int, list[dict]] | None = None,
    min_hours: float = 24.0,
) -> str:
    """Pct change of latest salesPerDay vs median of prior 7 days (deduped by observedAt, excl. latest)."""
    item_rows = rows_by_id.get(int(item_id), []) if rows_by_id is not None else rows
    by_obs: dict[str, tuple[float, float]] = {}
    for row in item_rows:
        if rows_by_id is None and int(row["item_id"]) != int(item_id):
            continue
        obs = row.get("observedAt")
        if not obs:
            continue
        val = csv_number(row.get("salesPerDay"), "float")
        if val is None:
            continue
        dt = parse_observed(obs)
        if dt is None:
            continue
        by_obs[str(obs)] = (dt.timestamp(), val)
    if len(by_obs) < 2:
        return "n/a"
    snaps = sorted(by_obs.values(), key=lambda pair: pair[0])
    latest_ts, latest_val = snaps[-1]
    cutoff = latest_ts - 7 * 86400
    prior = [(ts, val) for ts, val in snaps[:-1] if cutoff <= ts < latest_ts]
    if not prior or (latest_ts - prior[0][0]) < min_hours * 3600:
        return "n/a"
    ordered = sorted(as_fraction(val) for _, val in prior)
    n = len(ordered)
    mid = n // 2
    med = ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    if med <= 0:
        return "n/a"
    pct = (as_fraction(latest_val) - med) / med * 100
    return format_pct(pct)


def last_seven_days(
    rows: list[dict],
    item_id: int,
    *,
    today: str | None = None,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> list[dict]:
    today = latest_paris_day(rows) if today is None else today
    days = [day for day in daily_ranges(rows, item_id, rows_by_id=rows_by_id) if day["day"] <= today]
    return days[-7:]


def row_time(row: dict) -> datetime | None:
    observed = parse_observed(row.get("observedAt"))
    if observed is not None:
        return observed
    stamp = row.get("timestamp_paris")
    if stamp:
        text = str(stamp).strip()
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=PARIS)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=PARIS)
    return None


def alerts_for(
    items: list[dict],
    existing: list[dict],
    added: list[dict],
    now: datetime,
    settings: dict | None = None,
    *,
    existing_by_id: dict[int, list[dict]] | None = None,
) -> list[str]:
    settings = settings or {}
    herb_alerts = setting_val(settings, "herb_alerts", "reagent_herbs_only")
    if "alert_move_pct" in settings and settings["alert_move_pct"] is not None:
        default_pct = as_fraction(settings["alert_move_pct"]) * 100
    else:
        default_pct = Fraction(DEFAULT_THRESHOLD)
    by_id = {int(item["id"]): item for item in items}
    existing_by_id = group_rows_by_id(existing) if existing_by_id is None else existing_by_id
    lines: list[str] = []
    names = {int(item["id"]): item.get("name") or "" for item in items}
    thresholds: dict[int, Fraction] = {}
    for item in items:
        item_id = int(item["id"])
        if item.get("threshold_pct") is not None:
            thresholds[item_id] = as_fraction(item["threshold_pct"])
        else:
            thresholds[item_id] = default_pct
    for row in added:
        if csv_number(row.get("minBuyout")) is None:
            continue
        item_id = int(row["item_id"])
        item = by_id.get(item_id)
        if item and is_herb(item) and herb_alerts == "reagent_herbs_only" and not is_reagent_herb(item):
            continue
        if is_thin_listing(row.get("quantity"), row.get("salesPerDay")):
            continue
        row_dt = row_time(row) or now.astimezone(timezone.utc)
        row_ts = row_dt.timestamp()
        cutoff_ts = row_ts - 24 * 3600
        history = list(existing_by_id.get(item_id, [])) + [row]
        series = depth_series(history, item_id, rows_by_id={item_id: history})
        point = next((pt for pt in series if str(pt["observedAt"]) == str(row.get("observedAt"))), None)
        if point is None or point["price"] is None:
            continue
        price = point["price"]
        window = [pt["price"] for pt in series if pt["price"] is not None and cutoff_ts <= pt["ts"] < row_ts]
        if not window:
            continue
        med = median_copper(window)
        if not med:
            continue
        pct = (Fraction(price) - med) / med * 100
        threshold = thresholds.get(item_id, default_pct)
        if abs(pct) < threshold:
            continue
        name = (row.get("name") or names.get(item_id) or str(item_id)).lower()
        direction = "down" if pct < 0 else "up"
        stamp = str(row.get("timestamp_paris") or "")
        hhmm = format_paris_clock(row.get("observedAt")) or (stamp[11:16] if len(stamp) >= 16 else "")
        lines.append(
            f"{name} price {copper(price)}, {direction} {abs(half_up(pct))}% vs 24h median {copper(med)} ({hhmm} paris)"
        )
    return lines


def price_table(
    watch_items: list[dict],
    rows: list[dict],
    with_vendor: bool,
    *,
    priced: dict[int, dict] | None = None,
    current: str | None = None,
    today: str | None = None,
    rows_by_id: dict[int, list[dict]] | None = None,
) -> list[dict]:
    rows_by_id = group_rows_by_id(rows) if rows_by_id is None else rows_by_id
    priced = depth_priced(rows, priced, rows_by_id)
    current = market_observed(priced) if current is None else current
    today = latest_paris_day(rows, current=current) if today is None else today
    out = []
    for item in watch_items:
        item_id = int(item["id"])
        snap = priced.get(item_id)
        day = next((entry for entry in daily_ranges(rows, item_id, rows_by_id=rows_by_id) if entry["day"] == today), None)
        rec = {
            "id": item_id,
            "name": item["name"],
            "min_buyout": money(current_min_buyout(item_id, priced, current)),
            "raw_min": money(raw_min_buyout(item_id, priced, current)),
            "thin": item_thin(item_id, priced, current),
            "median": money(median_7d_buyout(rows, item_id, current, rows_by_id=rows_by_id)),
            "today_high": range_cell(day, "high"),
            "today_low": range_cell(day, "low"),
            "change_24h": change_pct(rows, item_id, 24, rows_by_id=rows_by_id),
            "change_7d": change_pct(rows, item_id, 168, rows_by_id=rows_by_id),
            "listed": "n/a" if not snap or snap.get("quantity") in ("", None) else str(csv_number(snap["quantity"])),
            "sales": format_sales_day(latest_sales_per_day(item_id, priced, rows_by_id=rows_by_id)),
            "sales_7d": sales_trend_7d(rows, item_id, rows_by_id=rows_by_id),
            "observed": format_paris_short(snap.get("observedAt") if snap else None),
        }
        if with_vendor:
            rec["vendor"] = "vendor" if item.get("vendor") else "ah"
            rec["used_in"] = ", ".join(item.get("used_in") or []) or "—"
        out.append(rec)
    return out


def tone_money(value) -> dict:
    cell = money(value) if value is not None else {"copper": None, "text": "n/a"}
    if value is None:
        cell["tone"] = ""
    else:
        cell["tone"] = "good" if half_up(value) >= 0 else "bad"
    return cell


def build_dashboard(
    watch: dict,
    rows: list[dict],
    generated: datetime,
    appended: int,
    skipped: int,
    alerts: list[str],
    *,
    priced: dict[int, dict] | None = None,
    current: str | None = None,
    rows_by_id: dict[int, list[dict]] | None = None,
    report: list[dict] | None = None,
    signals: list[dict] | None = None,
    herbs_data: tuple[list[dict], list[str]] | None = None,
) -> dict:
    settings = watch.get("settings") or {}
    rows_by_id = group_rows_by_id(rows) if rows_by_id is None else rows_by_id
    priced = depth_priced(rows, priced, rows_by_id)
    current = market_observed(priced) if current is None else current
    today = latest_paris_day(rows, current=current)
    report = margins(watch, rows, priced=priced, current=current) if report is None else report
    signals = buy_signals(watch, rows, priced=priced, current=current, rows_by_id=rows_by_id) if signals is None else signals
    herbs, missing_herbs = (
        herb_rows(watch, rows, priced=priced, current=current, today=today, rows_by_id=rows_by_id)
        if herbs_data is None
        else herbs_data
    )

    gold_rows = []
    cooldown_recipes = []
    for entry in report:
        rec_sales = format_sales_day(latest_sales_per_day(entry["id"], priced, current, rows_by_id))
        rec_sales_7d = sales_trend_7d(rows, entry["id"], rows_by_id=rows_by_id)
        rec_qty = current_quantity(entry["id"], priced, current)
        rec_listed = "n/a" if rec_qty is None else str(rec_qty)
        rec_median = money(median_7d_buyout(rows, entry["id"], current, rows_by_id=rows_by_id))
        rec = {
            "id": entry["id"],
            "name": entry["name"],
            "profession": entry.get("profession") or "alchemy",
            "price": money(entry["min_buyout"]),
            "median": rec_median,
            "listed": rec_listed,
            "mat_cost": money(entry["reagent_cost"]),
            "mat_cost_breakdown": entry.get("reagent_cost_breakdown") or "",
            "sales": rec_sales,
            "sales_7d": rec_sales_7d,
            "cast": format_duration(entry.get("cast_time_seconds")),
            "batch_time": format_duration(entry.get("batch_time_seconds")) if entry.get("batch_time_seconds") else "",
            "batch_profit": tone_money(entry["batch_profit"]) if entry.get("batch_profit") is not None else {"copper": None, "text": "", "tone": ""},
            "profit_per_item": tone_money(entry["margin_per_item"]),
            "profit_per_item_sort": float(entry["margin_per_item"]) if entry.get("margin_per_item") is not None else None,
            "gold_per_hour": tone_money(entry["gold_per_hour"]) if entry.get("gold_per_hour") is not None else {"copper": None, "text": "", "tone": ""},
            "sort": float(entry["gold_per_hour"]) if entry.get("gold_per_hour") is not None else None,
            "cooldown": bool(entry.get("cooldown_seconds")),
            "thin": bool(entry.get("thin")),
            "price_thin": bool(entry.get("output_thin")),
            "thin_note": entry.get("thin_note") or "",
        }
        if entry.get("thin"):
            rec["gold_per_hour"] = {"copper": None, "text": "thin", "tone": ""}
            rec["profit_per_item"] = {"copper": None, "text": "thin", "tone": ""}
        if entry.get("buff"):
            rec["buff"] = entry["buff"]
        gold_rows.append(rec)
        if entry.get("cooldown_seconds") and entry.get("profit_per_cooldown") is not None:
            cooldown_recipes.append({
                "name": entry["name"],
                "cast": format_duration(entry.get("cast_time_seconds")),
                "cooldown": format_duration(entry.get("cooldown_seconds")),
                "cooldown_seconds": entry.get("cooldown_seconds"),
                "profit": money(entry["profit_per_cooldown"]),
            })
    arcanite = cooldown_recipes[0] if cooldown_recipes else None
    gold_rows.sort(key=lambda row: (row["sort"] is None, -(row["sort"] or 0)))

    def signal_rank(signal: str | None) -> int:
        if signal and signal.startswith("BUY"):
            return 0
        if signal == "buy from vendor":
            return 1
        if signal and signal.startswith("GOOD"):
            return 2
        return 3

    signals_sorted = sorted(signals, key=lambda row: (signal_rank(row["signal"]), row["name"].lower()))
    buy_rows = []
    history_rows = []
    for row in signals_sorted:
        sig = row["signal"] or ""
        if sig.startswith("BUY"):
            tone = "buy"
        elif sig == "buy from vendor":
            tone = "good"
        else:
            tone = ""
        row_sales = format_sales_day(latest_sales_per_day(row["id"], priced, current, rows_by_id))
        row_sales_7d = sales_trend_7d(rows, row["id"], rows_by_id=rows_by_id)
        row_median_7d = money(median_7d_buyout(rows, row["id"], current, rows_by_id=rows_by_id))
        buy_rows.append({
            "id": row["id"],
            "name": row["name"],
            "signal": sig,
            "tone": tone,
            "current": money_blank(row["current"]),
            "median": row_median_7d,
            "sales": row_sales,
            "sales_7d": row_sales_7d,
            "listed": "" if row["listed"] is None else str(row["listed"]),
            "target": money_blank(row["target"]),
            "max_buy": money_blank(row["max_buy"]),
            "vendor": money_blank(row["vendor_price"]),
            "thin": bool(row.get("thin")),
        })
        snaps_24h = "" if not row["snapshots_24h"] else str(row["snapshots_24h"])
        snaps_7d = "" if not row["snapshots_7d"] else str(row["snapshots_7d"])
        history_rows.append({
            "name": row["name"],
            "current": money_blank(row["current"]),
            "median": row_median_7d,
            "listed": "n/a" if row["listed"] is None else str(row["listed"]),
            "sales": row_sales,
            "sales_7d": row_sales_7d,
            "median_24h": money_blank(row["median_24h"]),
            "vs_24h": format_pct(row["vs_24h"]),
            "snapshots": snaps_24h,
            "snapshots_24h": snaps_24h,
            "median_7d": money_blank(row["median_7d"]),
            "vs_7d": format_pct(row["vs_7d"]),
            "snapshots_7d": snaps_7d,
            "thin": bool(row.get("thin")),
        })

    alchemy, cooking = [], []
    for entry in report:
        rec_sales = format_sales_day(latest_sales_per_day(entry["id"], priced, current, rows_by_id))
        rec_sales_7d = sales_trend_7d(rows, entry["id"], rows_by_id=rows_by_id)
        rec_qty = current_quantity(entry["id"], priced, current)
        rec_listed = "n/a" if rec_qty is None else str(rec_qty)
        rec_median = money(median_7d_buyout(rows, entry["id"], current, rows_by_id=rows_by_id))
        if entry["profession"] == "cooking":
            cooking_rec = {
                "name": entry["name"],
                "mats": entry["mats"],
                "yield": str(entry["expected_yield"]),
                "cost": money(entry["reagent_cost"]) if entry["reagent_cost"] is not None else money(None),
                "min_buyout": money(entry["min_buyout"]) if entry["min_buyout"] is not None else money(None),
                "median": rec_median,
                "listed": rec_listed,
                "sales": rec_sales,
                "sales_7d": rec_sales_7d,
                "margin_craft": tone_money(entry["margin_per_craft"]) if not entry.get("thin") else {"copper": None, "text": "thin", "tone": ""},
                "margin_item": tone_money(entry["margin_per_item"]) if not entry.get("thin") else {"copper": None, "text": "thin", "tone": ""},
                "thin": bool(entry.get("thin")),
                "price_thin": bool(entry.get("output_thin")),
                "thin_note": entry.get("thin_note") or "",
            }
            if entry.get("buff"):
                cooking_rec["buff"] = entry["buff"]
            cooking.append(cooking_rec)
        else:
            alchemy.append({
                "name": entry["name"],
                "mats": entry["mats"],
                "cost": money(entry["reagent_cost"]) if entry["reagent_cost"] is not None else money(None),
                "min_buyout": money(entry["min_buyout"]) if entry["min_buyout"] is not None else money(None),
                "median": rec_median,
                "listed": rec_listed,
                "sales": rec_sales,
                "sales_7d": rec_sales_7d,
                "margin_craft": tone_money(entry["margin_per_craft"]) if not entry.get("thin") else {"copper": None, "text": "thin", "tone": ""},
                "thin": bool(entry.get("thin")),
                "price_thin": bool(entry.get("output_thin")),
                "thin_note": entry.get("thin_note") or "",
            })

    herb_payload = []
    for row in herbs:
        today_row = row.get("today")
        item_id = int(row["id"])
        herb_payload.append({
            "id": item_id,
            "name": row["name"],
            "skill": row["skill"],
            "farm_value": money_blank(row["farm_value"]),
            "farm_sort": float(row["farm_value"]) if row["farm_value"] is not None else None,
            "min_buyout": money_blank(row["min_buyout"]),
            "price_sort": row["min_buyout"],
            "median": money(median_7d_buyout(rows, item_id, current, rows_by_id=rows_by_id)),
            "median_sort": row["median"],
            "listed": "" if row["listed"] is None else str(row["listed"]),
            "sales": format_sales_day(row["sales"]),
            "sales_7d": sales_trend_7d(rows, item_id, rows_by_id=rows_by_id),
            "sales_num": row["sales"],
            "listed_num": row["listed"],
            "today_high": range_cell(today_row, "high"),
            "today_low": range_cell(today_row, "low"),
            "change_24h": change_pct(rows, item_id, 24, current=current, rows_by_id=rows_by_id),
            "change_7d": change_pct(rows, item_id, 168, current=current, rows_by_id=rows_by_id),
            "thin": bool(row.get("thin")),
        })
    items_by_name = {it["name"]: it for it in watch.get("items") or []}
    for name in missing_herbs:
        item = items_by_name.get(name)
        item_id = int(item["id"]) if item else None
        today_row = (
            next((day for day in daily_ranges(rows, item_id, rows_by_id=rows_by_id) if day["day"] == today), None)
            if item_id is not None
            else None
        )
        missing_sales = (
            latest_sales_per_day(item_id, priced, current, rows_by_id)
            if item_id is not None
            else None
        )
        missing_sales_7d = (
            sales_trend_7d(rows, item_id, rows_by_id=rows_by_id)
            if item_id is not None
            else "n/a"
        )
        missing_median_7d = (
            money(median_7d_buyout(rows, item_id, current, rows_by_id=rows_by_id))
            if item_id is not None
            else money(None)
        )
        herb_payload.append({
            "id": item_id,
            "name": name,
            "skill": item.get("herbalism_skill") if item else None,
            "farm_value": money_blank(None),
            "farm_sort": None,
            "min_buyout": money_blank(None),
            "price_sort": None,
            "median": missing_median_7d,
            "median_sort": None,
            "listed": "",
            "sales": format_sales_day(missing_sales),
            "sales_7d": missing_sales_7d,
            "sales_num": missing_sales,
            "listed_num": None,
            "today_high": range_cell(today_row, "high"),
            "today_low": range_cell(today_row, "low"),
            "change_24h": "n/a",
            "change_7d": "n/a",
        })

    end_dt = parse_observed(current)
    chart_cutoff_ts = (end_dt.timestamp() - CHART_WINDOW_DAYS * 86400) if end_dt is not None else None
    charts = []
    for item in watch.get("items") or []:
        item_id = int(item["id"])
        by_obs: dict[str, tuple[float, dict]] = {}
        for row in rows_by_id.get(item_id, []):
            if row.get("minBuyout") in ("", None) and row.get("median") in ("", None):
                continue
            obs = row.get("observedAt")
            if not obs:
                continue
            dt = parse_observed(obs)
            if dt is None:
                continue
            ts = dt.timestamp()
            if chart_cutoff_ts is not None and ts < chart_cutoff_ts:
                continue
            by_obs[str(obs)] = (ts, row)
        points = []
        for _, row in sorted(by_obs.values(), key=lambda pair: pair[0]):
            points.append({
                "observedAt": row.get("observedAt"),
                "label": format_paris_short(row.get("observedAt")),
                "minBuyout": csv_number(row.get("minBuyout")),
                "median": csv_number(row.get("median")),
            })
        days = []
        for day in last_seven_days(rows, item_id, today=today, rows_by_id=rows_by_id):
            days.append({
                "day": day["day"],
                "label": format_day_label(day["day"]),
                "high": money(day["high"]),
                "high_at": format_paris_clock(day["high_at"]),
                "low": money(day["low"]),
                "low_at": format_paris_clock(day["low_at"]),
                "median_high": f"{copper(day['median_high'])} · {format_paris_clock(day['median_high_at'])}" if day["median_high"] is not None else "",
                "median_low": f"{copper(day['median_low'])} · {format_paris_clock(day['median_low_at'])}" if day["median_low"] is not None else "",
                "snapshots": day["snapshots"],
            })
        charts.append({"id": item_id, "name": item["name"], "role": item.get("role"), "points": points, "days": days})

    ah_cut_pct = f"{float(setting_val(settings, 'ah_cut', 0.05)) * 100:g}%"
    scored = [row for row in gold_rows if row["sort"] is not None]
    best = scored[0] if scored else None
    second = scored[1]["name"].lower() if len(scored) > 1 else None
    third = scored[2]["name"].lower() if len(scored) > 2 else None
    if best:
        if best["sort"] >= 0:
            gold_lead = f"{best['name'].lower()} is the best gold per hour this snapshot, even after the {ah_cut_pct} ah cut."
        else:
            gold_lead = f"every listed craft is negative this snapshot after the {ah_cut_pct} ah cut; {best['name'].lower()} loses the least."
        follow = []
        if best["sort"] >= 0:
            if second and third:
                follow.append(f"{second} and {third} follow.")
            elif second:
                follow.append(f"{second} follows.")
        if arcanite:
            cd_profit = arcanite["profit"]["copper"]
            if cd_profit is not None and cd_profit >= 0:
                follow.append(f"{arcanite['name'].lower()} still prints {arcanite['profit']['text']} per cooldown ({arcanite['cooldown']}).")
            elif cd_profit is not None:
                follow.append(f"{arcanite['name'].lower()} is negative at {arcanite['profit']['text']} per cooldown ({arcanite['cooldown']}).")
        thin_named = [row["name"].lower() for row in scored if 0 <= row["sort"] < 20000]
        thin_crafts = [row["name"].lower() for row in gold_rows if row.get("thin")]
        if thin_crafts:
            follow.append(f"{len(thin_crafts)} craft{'s' if len(thin_crafts) != 1 else ''} show thin instead of a profit because the output or a reagent has under 3 hours of sales listed.")
        if thin_named:
            follow.append(f"{thin_named[-1]} is a slim profit at these prices.")
        gold_body = " ".join(follow) if follow else "losing crafts show a negative rate."
    else:
        gold_lead = "no listed crafts had a gold-per-hour this snapshot."
        gold_body = "blank cells mean the item wasn't listed, or the recipe has a cooldown."

    buys = [row for row in buy_rows if row["signal"].startswith("BUY")]
    vendors = [row for row in buy_rows if row["signal"] == "buy from vendor"]
    if buys:
        buy_names = ", ".join(row["name"].lower() for row in buys)
        if all("(low confidence)" in row["signal"] for row in buys):
            buy_lead = f"BUY this snapshot (low confidence, under 24h of history): {buy_names}."
        else:
            buy_lead = f"BUY this snapshot: {buy_names}."
    else:
        history_signals = [row for row in signals if row.get("signal") not in (None, "buy from vendor")]
        if history_signals and all(row.get("low_confidence") for row in history_signals):
            buy_lead = "no BUY this snapshot, and every history signal is still low confidence until the pull has 24h of prices."
        else:
            buy_lead = "no BUY this snapshot."
    if vendors:
        vendor_names = ", ".join(row["name"].lower() for row in vendors)
        buy_body = f"{vendor_names} {'are' if len(vendors) > 1 else 'is'} cheaper from a vendor than the ah."
        vendor_name_set = {v["name"] for v in vendors}
        stocked = [it for it in watch.get("items") or [] if it.get("vendor_stock") and it.get("name") in vendor_name_set]
        for it in stocked:
            buy_body += f" {it['name'].lower()} vendors only keep {it['vendor_stock']} in stock."
    else:
        buy_body = "vendor items still use the vendor list price as a buy-from-vendor override when the ah is more expensive."

    by_farm = sorted(herb_payload, key=lambda r: (r["farm_sort"] is None, -(r["farm_sort"] or 0)))
    top = by_farm[0] if by_farm and by_farm[0]["farm_sort"] is not None else None
    if top:
        herb_lead = f"{top['name'].lower()} leads farm value this snapshot, at {top['farm_value']['text']}."
        by_raw = sorted([row for row in herb_payload if row["price_sort"] is not None], key=lambda r: -r["price_sort"])
        herb_body = "farm value is the median, weighted by how well it sells. if daily sales are at least the number listed, the score equals the median."
        slower_runner = next(
            (
                row
                for row in by_raw
                if row["name"] != top["name"]
                and row["farm_sort"] is not None
                and row["median_sort"] is not None
                and row["sales_num"] is not None
                and row["listed_num"] is not None
                and row["sales_num"] < row["listed_num"]
                and row["farm_sort"] < row["median_sort"]
            ),
            None,
        )
        if slower_runner:
            herb_body = (
                f"{slower_runner['name'].lower()} has a high raw price ({slower_runner['min_buyout']['text']}) "
                f"but sells slower than the number listed, so its farm value is {slower_runner['farm_value']['text']}."
            )
            low_skill = [row for row in by_farm if row["farm_sort"] is not None and isinstance(row["skill"], int) and row["skill"] <= 50]
            if low_skill and low_skill[0]["name"] != top["name"]:
                herb_body += f" {low_skill[0]['name'].lower()} is the strongest lower-skill pick."
    else:
        herb_lead = "no herbs had a farm-value score this snapshot."
        herb_body = "a herb needs a median, sales figure, and listing on the latest snapshot to be scored."

    for row in herb_payload:
        row.pop("median_sort", None)
        row.pop("sales_num", None)
        row.pop("listed_num", None)

    snapshots = sorted(
        {row.get("observedAt") for row in rows if row.get("observedAt")},
        key=lambda obs: parse_observed(obs).timestamp(),
    )
    first_obs = snapshots[0] if snapshots else None
    last_obs = current or (snapshots[-1] if snapshots else None)

    return {
        "meta": {
            "title": "AH Ledger",
            "market": "forever pvp horde us",
            "generated_at": snapshot_label(generated),
            "generated_iso": generated.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "latest_observed_at": last_obs,
            "latest_observed": snapshot_label(parse_observed(last_obs)) if last_obs else "n/a",
            "first_observed": snapshot_label(parse_observed(first_obs)) if first_obs else "n/a",
            "snapshot_count": len(snapshots),
            "chart_window_days": CHART_WINDOW_DAYS,
            "today": today,
            "today_label": format_day_label(today) if today else "",
            "appended": appended,
            "skipped": skipped,
            "item_count": len(watch.get("items") or []),
        },
        "settings": settings,
        "callouts": {
            "gold": {"lead": gold_lead, "body": gold_body},
            "buy": {"lead": buy_lead, "body": buy_body},
            "herbs": {"lead": herb_lead, "body": herb_body},
        },
        "gold_hour": gold_rows,
        "arcanite": arcanite,
        "cooldown_recipes": cooldown_recipes,
        "buy_signals": buy_rows,
        "buy_history": history_rows,
        "alchemy": alchemy,
        "cooking": cooking,
        "crafted": price_table([it for it in watch["items"] if it.get("role") == "crafted"], rows, False, priced=priced, current=current, today=today, rows_by_id=rows_by_id),
        "reagents": price_table([it for it in watch["items"] if it.get("role") == "reagent"], rows, True, priced=priced, current=current, today=today, rows_by_id=rows_by_id),
        "tracked": price_table([it for it in watch["items"] if it.get("role") == "tracked"], rows, False, priced=priced, current=current, today=today, rows_by_id=rows_by_id),
        "herbs": herb_payload,
        "herbs_missing": missing_herbs,
        "charts": charts,
        "alerts": alerts,
    }


def format_age(minutes: float | None) -> str:
    if minutes is None:
        return "n/a"
    total = max(0, int(minutes))
    hours, mins = divmod(total, 60)
    return f"{hours}h {mins}m" if hours else f"{mins} min"


def status_block(current: str | None, built: datetime, api_error: str | None = None) -> dict:
    """Freshness block for data.json: snapshot age at build time and why it is stale."""
    observed = parse_observed(current)
    age = (built.astimezone(timezone.utc) - observed).total_seconds() / 60 if observed else None
    stale = age is None or age > STALE_MINUTES
    clock = format_paris_clock(current) if current else "n/a"
    if api_error:
        reason = f"API failed ({api_error})"
    elif stale:
        reason = f"ahledger scan late (last scan {clock} paris)"
    else:
        reason = None
    return {
        "observed_at": current,
        "observed_paris": clock,
        "built_at": built.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "built_paris": built.astimezone(PARIS).strftime("%H:%M"),
        "age_minutes": None if age is None else round(age, 1),
        "age_text": format_age(age),
        "stale": stale,
        "stale_after_minutes": STALE_MINUTES,
        "reason": reason,
        "depth_source": DEPTH_SOURCE,
        "depth_note": "no listing depth in the ahledger api; prices are min buyout capped at 0.7x our 7d median and at the current median. thin = under 20 units or under 3 hours of sales listed.",
    }


def thin_items(watch: dict, priced: dict[int, dict], current: str | None) -> list[dict]:
    out = []
    for item in watch.get("items") or []:
        item_id = int(item["id"])
        if item_thin(item_id, priced, current):
            row = priced.get(item_id) or {}
            out.append({
                "id": item_id,
                "name": item["name"],
                "listed": csv_number(row.get("quantity")),
                "sales_per_day": csv_number(row.get("salesPerDay"), "float"),
                "price": current_min_buyout(item_id, priced, current),
            })
    return out


def _escape_inline_json(payload: str) -> str:
    return (
        payload.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def write_site(data: dict) -> None:
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    (SITE_DIR / "data.json").write_text(payload + "\n")
    template = TEMPLATE_PATH.read_text()
    if "__LEDGER_DATA__" not in template:
        raise RuntimeError("site_template.html is missing the __LEDGER_DATA__ placeholder")
    html = template.replace("__LEDGER_DATA__", _escape_inline_json(payload))
    (SITE_DIR / "index.html").write_text(html)
    print(f"wrote {SITE_DIR / 'index.html'} and {SITE_DIR / 'data.json'}")


def write_run(payload: dict) -> None:
    RUN_PATH.write_text(json.dumps(payload, indent=2) + "\n")
    ALERTS_PATH.write_text(json.dumps({"alerts": payload.get("alerts") or []}, indent=2) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--margins-only", action="store_true", help="skip the API pull; rebuild the site from prices.csv")
    args = parser.parse_args()

    watch = load_watchlist()
    items = watch.get("items") or []
    generated = datetime.now(PARIS)
    appended = 0
    skipped = 0
    added: list[dict] = []
    existing = load_prices()
    if not items and not args.margins_only:
        print("watchlist is empty; stopping quietly")
        write_run({"ok": True, "empty": True, "appended": 0, "skipped": 0, "alerts": [], "lastPullParis": None, "lastObservedAt": None})
        return 0

    before_existing = existing
    api_error: str | None = None
    if not args.margins_only:
        ids = [int(it["id"]) for it in items]
        try:
            tooltip = pull_tooltip(ids)
            if not tooltip.get("items"):
                raise ValueError("empty response")
        except urllib.error.HTTPError as exc:
            api_error = f"HTTP {exc.code}"
        except Exception as exc:  # timeouts, bad json, empty payload
            api_error = f"{type(exc).__name__}: {exc}"[:160]
        if api_error:
            print(f"api pull failed: {api_error}; rebuilding from prices.csv")
        else:
            LAST_TOOLTIP_PATH.write_text(json.dumps(tooltip, indent=2) + "\n")
            now = generated.isoformat(sep=" ", timespec="seconds")
            appended, skipped, added = append_prices(tooltip, existing, now)
            print(f"pull {now} europe/paris: appended {appended} rows, skipped {skipped} unchanged observedAt")
            existing = load_prices()

    rows_by_id = group_rows_by_id(existing)
    priced = depth_priced(existing, latest_priced(existing), rows_by_id)
    current = market_observed(priced)
    today = latest_paris_day(existing, current=current)

    report = margins(watch, existing, priced=priced, current=current)
    print_margins(report, watch.get("settings") or {})
    signals = buy_signals(watch, existing, priced=priced, current=current, rows_by_id=rows_by_id)
    print_buy_signals(signals, watch.get("settings") or {})
    print_daily_ranges(watch, existing, today=today, rows_by_id=rows_by_id)
    herbs_data = herb_rows(watch, existing, priced=priced, current=current, today=today, rows_by_id=rows_by_id)
    print_herb_ranks(watch, existing, herbs_data=herbs_data)

    if added:
        alerts = alerts_for(items, before_existing, added, generated, watch.get("settings") or {})
    else:
        alerts = []
    if alerts:
        print("\nalerts:")
        for line in alerts:
            print(f"  {line}")
    else:
        print("\nalerts: none")

    data = build_dashboard(
        watch,
        existing,
        generated,
        appended,
        skipped,
        alerts,
        priced=priced,
        current=current,
        rows_by_id=rows_by_id,
        report=report,
        signals=signals,
        herbs_data=herbs_data,
    )
    status = status_block(current, generated, api_error)
    status["thin_items"] = thin_items(watch, priced, current)
    data["status"] = status
    write_site(data)
    observed = data["meta"]["latest_observed_at"]
    write_run({
        "ok": api_error is None,
        "api_error": api_error,
        "stale": status["stale"],
        "reason": status["reason"],
        "empty": False,
        "appended": appended,
        "skipped": skipped,
        "alerts": alerts,
        "lastPullParis": generated.isoformat(sep=" ", timespec="seconds"),
        "lastObservedAt": observed,
        "latestObservedParis": data["meta"]["latest_observed"],
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
