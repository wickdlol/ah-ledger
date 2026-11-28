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
  alerts: 20% move vs 24h median; pure herbs are silent when
  herb_alerts is reagent_herbs_only

Writes site/index.html and site/data.json, plus run.json and alerts.json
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
import urllib.request
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
WATCHLIST_PATH = ROOT / "watchlist.json"
PRICES_PATH = ROOT / "prices.csv"
LAST_TOOLTIP_PATH = ROOT / "last-tooltip.json"
SITE_DIR = ROOT / "site"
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
USER_AGENT = "wickdlol-ah-ledger/1.0"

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
    sign = "-" if value < 0 else ""
    n = abs(half_up(value))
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
    return data


def expected_yield(recipe: dict, settings: dict) -> float:
    base = float(recipe.get("makes") or 1)
    if recipe.get("profession") == "cooking":
        return base + float(settings.get("masterchef_extra_chance") or 0)
    return base


def sale_revenue(sell: float, yld: float, settings: dict) -> Fraction:
    cut = as_fraction(settings.get("ah_cut") or 0)
    return as_fraction(sell) * as_fraction(yld) * (1 - cut)


def profit_per_craft(sell: float, yld: float, cost: float, settings: dict) -> Fraction:
    return sale_revenue(sell, yld, settings) - as_fraction(cost)


def load_prices() -> list[dict]:
    if not PRICES_PATH.exists():
        return []
    with PRICES_PATH.open(newline="") as f:
        return list(csv.DictReader(f))


def pull_tooltip(ids: list[int]) -> dict:
    if not ids:
        return {"items": []}
    items: list[dict] = []
    market = None
    chunks = [ids[i : i + 100] for i in range(0, len(ids), 100)]
    for index, chunk in enumerate(chunks):
        if index:
            time.sleep(MIN_SECONDS_BETWEEN_REQUESTS)
        url = f"{TOOLTIP_URL}?items={','.join(str(n) for n in chunk)}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        market = data.get("market") or market
        items.extend(data.get("items") or [])
    return {"market": market, "items": items}


def append_prices(tooltip: dict, existing: list[dict], now_paris: str) -> tuple[int, int, list[dict]]:
    by_id = {int(row["item_id"]): row.get("observedAt") for row in existing}
    written = 0
    skipped_unchanged = 0
    new_rows: list[dict] = []
    for item in tooltip.get("items") or []:
        item_id = int(item["id"])
        min_buyout = item.get("minBuyout")
        median = item.get("median")
        observed = item.get("observedAt")
        if min_buyout is None and median is None:
            continue
        if observed and by_id.get(item_id) == observed:
            skipped_unchanged += 1
            continue
        row = {
            "timestamp_paris": now_paris,
            "item_id": item_id,
            "name": item.get("name") or "",
            "minBuyout": min_buyout,
            "median": median,
            "quantity": item.get("quantity"),
            "salesPerDay": item.get("salesPerDay"),
            "observedAt": observed,
        }
        new_rows.append(row)
        written += 1
    if new_rows:
        new_file = not PRICES_PATH.exists() or PRICES_PATH.stat().st_size == 0
        with PRICES_PATH.open("a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if new_file:
                writer.writeheader()
            writer.writerows(new_rows)
    return written, skipped_unchanged, new_rows


def latest_priced(rows: list[dict]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for row in rows:
        if row.get("minBuyout") in ("", None) and row.get("median") in ("", None):
            continue
        out[int(row["item_id"])] = row
    return out


def market_observed(priced: dict[int, dict]) -> str | None:
    times = [row.get("observedAt") for row in priced.values() if row.get("observedAt")]
    return max(times) if times else None


def recipe_cost(recipe: dict, priced: dict[int, dict]) -> tuple[float | None, list[str]]:
    cost = 0
    bits: list[str] = []
    for reagent in recipe.get("reagents") or []:
        row = priced.get(int(reagent["id"]))
        buyout = None if row is None else row.get("minBuyout")
        if buyout in ("", None):
            return None, bits
        qty = int(reagent["qty"])
        price = int(buyout)
        cost += price * qty
        bits.append(f"{qty}× {reagent['name']}")
    return cost, bits


def gold_hour_fields(recipe: dict, margin_craft: float | None, settings: dict) -> dict:
    cast = float(recipe.get("cast_time_seconds") or 0) or None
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
    if cooldown:
        fields["profit_per_cooldown"] = margin_craft
        return fields
    batch = int(settings.get("batch_size") or 100)
    overhead = float(settings.get("overhead_minutes") or 2) * 60
    if not cast:
        return fields
    batch_time = batch * cast + overhead
    batch_profit = batch * margin_craft
    fields["batch_time_seconds"] = batch_time
    fields["batch_profit"] = batch_profit
    fields["gold_per_hour"] = batch_profit * 3600 / batch_time if batch_time else None
    return fields


def margins(watch: dict, rows: list[dict]) -> list[dict]:
    priced = latest_priced(rows)
    current = market_observed(priced)
    settings = watch.get("settings") or {}
    out = []
    for name, recipe in (watch.get("recipes") or {}).items():
        cost, bits = recipe_cost(recipe, priced)
        yld = expected_yield(recipe, settings)
        row = priced.get(int(recipe["id"]))
        sell = None
        observed = row.get("observedAt") if row else None
        listed_this_snapshot = (
            row is not None
            and row.get("minBuyout") not in ("", None)
            and observed == current
        )
        if listed_this_snapshot:
            sell = int(row["minBuyout"])
        margin_craft = None if sell is None or cost is None else profit_per_craft(sell, yld, cost, settings)
        margin_item = None if margin_craft is None or yld == 0 else margin_craft / yld
        entry = {
            "name": name,
            "profession": recipe.get("profession") or "alchemy",
            "expected_yield": yld,
            "reagent_cost": cost,
            "mats": ", ".join(bits),
            "min_buyout": sell,
            "margin_per_craft": margin_craft,
            "margin_per_item": margin_item,
            "observedAt": observed if listed_this_snapshot else None,
            "unlisted": sell is None,
        }
        entry.update(gold_hour_fields(recipe, margin_craft, settings))
        out.append(entry)
    return out



def parse_observed(iso: str | None):
    if not iso:
        return None
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def current_min_buyout(item_id: int, priced: dict[int, dict], current: str | None) -> int | None:
    row = priced.get(int(item_id))
    if (
        row is None
        or row.get("minBuyout") in ("", None)
        or not current
        or row.get("observedAt") != current
    ):
        return None
    return int(row["minBuyout"])


def current_quantity(item_id: int, priced: dict[int, dict], current: str | None) -> int | None:
    row = priced.get(int(item_id))
    if row is None or not current or row.get("observedAt") != current:
        return None
    qty = row.get("quantity")
    if qty in ("", None):
        return None
    return int(float(qty))


def window_buyouts(rows: list[dict], item_id: int, current: str | None, hours: float) -> list[int]:
    end = parse_observed(current)
    if end is None:
        return []
    cutoff = end.timestamp() - hours * 3600
    out: list[int] = []
    for row in rows:
        if int(row["item_id"]) != int(item_id):
            continue
        if row.get("minBuyout") in ("", None):
            continue
        observed = parse_observed(row.get("observedAt"))
        if observed is None or observed.timestamp() < cutoff:
            continue
        out.append(int(row["minBuyout"]))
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


def history_span_hours(rows: list[dict], item_id: int) -> float | None:
    times: list[float] = []
    for row in rows:
        if int(row["item_id"]) != int(item_id):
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
    margin = as_fraction(settings.get("target_margin") or 0)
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
    return (min(max_buys) if max_buys else None, min(targets) if targets else None)


def buy_signals(watch: dict, rows: list[dict]) -> list[dict]:
    priced = latest_priced(rows)
    current = market_observed(priced)
    settings = watch.get("settings") or {}
    below = as_fraction(settings.get("buy_below_median") or 0)
    confidence_hours = float(settings.get("median_confidence_hours") or 24)
    out: list[dict] = []
    for item in watch.get("items") or []:
        if item.get("role") != "reagent":
            continue
        item_id = int(item["id"])
        current_price = current_min_buyout(item_id, priced, current)
        listed = current_quantity(item_id, priced, current)
        buyouts_24h = window_buyouts(rows, item_id, current, 24)
        buyouts_7d = window_buyouts(rows, item_id, current, 168)
        median_24h = median_copper(buyouts_24h)
        span = history_span_hours(rows, item_id)
        has_7d = span is not None and span >= 168
        median_7d = median_copper(buyouts_7d) if has_7d else None
        signal_median = median_7d if has_7d else median_24h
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
            else:
                under_target = target_c is not None and current_price <= target_c
                cheap = (
                    signal_median is not None
                    and current_price <= signal_median * (1 - below)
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


def unique_buyout_snapshots(rows: list[dict], item_id: int) -> list[dict]:
    by_obs: dict[str, dict] = {}
    for row in rows:
        if int(row["item_id"]) != int(item_id):
            continue
        observed = row.get("observedAt")
        if not observed or row.get("minBuyout") in ("", None):
            continue
        by_obs[observed] = row
    return list(by_obs.values())


def daily_ranges(rows: list[dict], item_id: int) -> list[dict]:
    by_day: dict[str, list[dict]] = {}
    for row in unique_buyout_snapshots(rows, item_id):
        day = paris_day_key(row.get("observedAt"))
        if not day:
            continue
        by_day.setdefault(day, []).append(row)
    out: list[dict] = []
    for day in sorted(by_day):
        points = by_day[day]
        buys = [(int(row["minBuyout"]), row["observedAt"]) for row in points]
        high = max(price for price, _ in buys)
        low = min(price for price, _ in buys)
        high_at = min(obs for price, obs in buys if price == high)
        low_at = min(obs for price, obs in buys if price == low)
        meds: list[tuple[int, str]] = []
        for row in points:
            median = row.get("median")
            if median not in ("", None):
                meds.append((int(float(median)), row["observedAt"]))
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
            rec["median_high"] = max(price for price, _ in meds)
            rec["median_low"] = min(price for price, _ in meds)
            rec["median_high_at"] = min(obs for price, obs in meds if price == rec["median_high"])
            rec["median_low_at"] = min(obs for price, obs in meds if price == rec["median_low"])
        out.append(rec)
    return out


def latest_paris_day(rows: list[dict]) -> str:
    current = market_observed(latest_priced(rows))
    day = paris_day_key(current) if current else None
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


def farm_value(median, sales_per_day, listed) -> Fraction | None:
    if median is None or sales_per_day is None or listed is None:
        return None
    listed_n = int(listed)
    if listed_n <= 0:
        return None
    ratio = as_fraction(sales_per_day) / as_fraction(listed_n)
    if ratio > 1:
        ratio = Fraction(1)
    return as_fraction(median) * ratio


def herb_rows(watch: dict, rows: list[dict]) -> tuple[list[dict], list[str]]:
    """Latest snapshot stats for each herb, plus names with no price this snapshot."""
    market = market_observed(latest_priced(rows))
    today = latest_paris_day(rows)
    ranked: list[dict] = []
    missing: list[str] = []
    for item in watch.get("items") or []:
        if not is_herb(item):
            continue
        item_id = int(item["id"])
        candidates = [
            row
            for row in rows
            if int(row["item_id"]) == item_id and row.get("minBuyout") not in ("", None)
        ]
        snap = candidates[-1] if candidates else None
        on_latest = bool(snap and market and snap.get("observedAt") == market)
        if snap is None or not on_latest:
            missing.append(item["name"])
            continue
        buy = csv_number(snap.get("minBuyout"))
        med = csv_number(snap.get("median"))
        listed = csv_number(snap.get("quantity"))
        sales = csv_number(snap.get("salesPerDay"), "float")
        today_row = next((day for day in daily_ranges(rows, item_id) if day["day"] == today), None)
        ranked.append(
            {
                "name": item["name"],
                "skill": item.get("herbalism_skill"),
                "min_buyout": buy,
                "median": med,
                "listed": listed,
                "sales": sales,
                "farm_value": farm_value(med, sales, listed),
                "today": today_row,
                "on_latest": on_latest,
            }
        )
    return ranked, missing


def print_herb_ranks(watch: dict, rows: list[dict]) -> None:
    ranked, missing = herb_rows(watch, rows)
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
        sales = "n/a" if row["sales"] is None else (
            str(int(row["sales"])) if float(row["sales"]).is_integer() else f"{row['sales']:.1f}"
        )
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
        sales = "n/a" if row["sales"] is None else (
            str(int(row["sales"])) if float(row["sales"]).is_integer() else f"{row['sales']:.1f}"
        )
        listed = "n/a" if row["listed"] is None else str(row["listed"])
        print(
            f"  {i:2}. {row['name']}: min {copper(row['min_buyout'])}, "
            f"median {copper(row['median'])}, listed {listed}, sales/day {sales}"
        )
    if missing:
        print("\nherbs with no min buyout on the latest snapshot: " + ", ".join(missing))


def print_daily_ranges(watch: dict, rows: list[dict]) -> None:
    today = latest_paris_day(rows)
    print(
        f"\ndaily high/low for {today} europe/paris "
        "(max/min minBuyout from our snapshots, deduped by observedAt; "
        "short spikes between 20-45 min pulls can be missed)"
    )
    history: list[tuple[str, list[dict]]] = []
    for item in watch.get("items") or []:
        days = daily_ranges(rows, int(item["id"]))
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


def format_pct(value: Fraction | float | None) -> str:
    if value is None:
        return ""
    number = float(value)
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.1f}%"


def print_buy_signals(rows: list[dict], settings: dict) -> None:
    below = float(settings.get("buy_below_median") or 0) * 100
    margin = float(settings.get("target_margin") or 0) * 100
    hours = settings.get("median_confidence_hours") or 24
    print(f"\nbuy or wait (buy if >={below:g}% below median and at or under target; target leaves {margin:g}% margin; low confidence until {hours}h of rows)")
    for row in rows:
        if row["signal"] is None and row["current"] is None:
            print(f"  {row['name']}: blank (no current min buyout)")
            continue
        vendor = f", vendor {copper(row['vendor_price'])}" if row["vendor_price"] is not None else ""
        listed = "n/a" if row["listed"] is None else str(row["listed"])
        print(
            f"  {row['name']}: {row['signal']}, "
            f"current {copper(row['current'])}, "
            f"24h median {copper(row['median_24h'])} ({row['snapshots_24h']} snapshots, {format_pct(row['vs_24h'])}), "
            f"target {copper(row['target']) if row['target'] is not None else ''}, "
            f"max buy {copper(row['max_buy']) if row['max_buy'] is not None else ''}, "
            f"listed {listed}{vendor}"
        )


def print_margins(rows: list[dict], settings: dict) -> None:
    chance = float(settings.get("masterchef_extra_chance") or 0)
    batch = int(settings.get("batch_size") or 100)
    overhead = settings.get("overhead_minutes") or 2
    cut = float(settings.get("ah_cut") or 0)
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
                f"(after {float(settings.get('ah_cut') or 0)*100:g}% ah cut)"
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




def format_sales(value) -> str:
    if value is None:
        return "n/a"
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.1f}"


def format_pct(value: Fraction | float | None) -> str:
    if value is None:
        return ""
    number = float(value)
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.1f}%"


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


def change_pct(rows: list[dict], item_id: int, hours: float) -> str:
    mine = [
        row
        for row in rows
        if int(row["item_id"]) == int(item_id)
        and row.get("minBuyout") not in ("", None)
        and row.get("observedAt")
    ]
    if len(mine) < 2:
        return "n/a"
    last = mine[-1]
    t1 = parse_observed(last["observedAt"]).timestamp()
    target = t1 - hours * 3600
    min_age = hours * 3600 * 0.75
    candidates = [
        row
        for row in mine[:-1]
        if t1 - parse_observed(row["observedAt"]).timestamp() >= min_age
    ]
    if not candidates:
        return "n/a"
    best = min(candidates, key=lambda row: abs(parse_observed(row["observedAt"]).timestamp() - target))
    prev = int(float(best["minBuyout"]))
    curr = int(float(last["minBuyout"]))
    if prev == 0:
        return "n/a"
    pct = (curr - prev) / prev * 100
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.1f}%"


def last_seven_days(rows: list[dict], item_id: int) -> list[dict]:
    today = latest_paris_day(rows)
    days = [day for day in daily_ranges(rows, item_id) if day["day"] <= today]
    return days[-7:]


def row_time(row: dict) -> datetime | None:
    if row.get("observedAt"):
        return datetime.fromisoformat(str(row["observedAt"]).replace("Z", "+00:00"))
    stamp = row.get("timestamp_paris")
    if stamp:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=PARIS)
    return None


def alerts_for(items: list[dict], existing: list[dict], added: list[dict], now: datetime, settings: dict | None = None) -> list[str]:
    settings = settings or {}
    herb_alerts = settings.get("herb_alerts") or "reagent_herbs_only"
    if "alert_move_pct" in settings:
        default_pct = float(settings.get("alert_move_pct") or 0.20) * 100
    else:
        default_pct = float(DEFAULT_THRESHOLD)
    by_id = {int(item["id"]): item for item in items}
    all_rows = existing + added
    cutoff = now.astimezone(timezone.utc) - timedelta(hours=24)
    lines: list[str] = []
    names = {int(item["id"]): item.get("name") or "" for item in items}
    thresholds = {}
    for item in items:
        item_id = int(item["id"])
        if item.get("threshold_pct") is not None:
            thresholds[item_id] = item.get("threshold_pct")
        else:
            thresholds[item_id] = default_pct
    for row in added:
        buyout = row.get("minBuyout")
        if buyout in ("", None):
            continue
        buyout = int(float(buyout))
        item = by_id.get(int(row["item_id"]))
        if item and is_herb(item) and herb_alerts == "reagent_herbs_only" and not is_reagent_herb(item):
            continue
        window = []
        for other in all_rows:
            if int(other["item_id"]) != int(row["item_id"]) or other.get("minBuyout") in ("", None):
                continue
            t = row_time(other)
            if t is not None and t >= cutoff:
                window.append(int(float(other["minBuyout"])))
        if len(window) < 2:
            continue
        med = median(window)
        if not med:
            continue
        pct = (buyout - med) / med * 100
        threshold = thresholds.get(int(row["item_id"]), DEFAULT_THRESHOLD)
        if abs(pct) < threshold:
            continue
        name = (row.get("name") or names.get(int(row["item_id"])) or str(row["item_id"])).lower()
        direction = "down" if pct < 0 else "up"
        stamp = str(row.get("timestamp_paris") or "")
        hhmm = stamp[11:16] if len(stamp) >= 16 else format_paris_clock(row.get("observedAt"))
        lines.append(
            f"{name} min buyout {copper(buyout)}, {direction} {abs(round(pct))}% vs 24h median {copper(med)} ({hhmm} paris)"
        )
    return lines


def price_table(watch_items: list[dict], rows: list[dict], with_vendor: bool) -> list[dict]:
    today = latest_paris_day(rows)
    priced = latest_priced(rows)
    out = []
    for item in watch_items:
        snap = priced.get(int(item["id"]))
        day = next((entry for entry in daily_ranges(rows, int(item["id"])) if entry["day"] == today), None)
        rec = {
            "id": int(item["id"]),
            "name": item["name"],
            "min_buyout": money(csv_number(snap["minBuyout"]) if snap else None),
            "median": money(csv_number(snap["median"]) if snap else None),
            "today_high": range_cell(day, "high"),
            "today_low": range_cell(day, "low"),
            "change_24h": change_pct(rows, int(item["id"]), 24),
            "change_7d": change_pct(rows, int(item["id"]), 168),
            "listed": "n/a" if not snap or snap.get("quantity") in ("", None) else str(int(float(snap["quantity"]))),
            "sales": format_sales(csv_number(snap.get("salesPerDay"), "float") if snap else None) if snap else "n/a",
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


def build_dashboard(watch: dict, rows: list[dict], generated: datetime, appended: int, skipped: int, alerts: list[str]) -> dict:
    settings = watch.get("settings") or {}
    priced = latest_priced(rows)
    current = market_observed(priced)
    report = margins(watch, rows)
    signals = buy_signals(watch, rows)
    herbs, missing_herbs = herb_rows(watch, rows)
    today = latest_paris_day(rows)

    gold_rows = []
    arcanite = None
    for entry in report:
        rec = {
            "name": entry["name"],
            "cast": format_duration(entry.get("cast_time_seconds")),
            "batch_time": format_duration(entry.get("batch_time_seconds")) if entry.get("batch_time_seconds") else "",
            "batch_profit": tone_money(entry["batch_profit"]) if entry.get("batch_profit") is not None else {"copper": None, "text": "", "tone": ""},
            "gold_per_hour": tone_money(entry["gold_per_hour"]) if entry.get("gold_per_hour") is not None else {"copper": None, "text": "", "tone": ""},
            "sort": float(entry["gold_per_hour"]) if entry.get("gold_per_hour") is not None else None,
            "cooldown": bool(entry.get("cooldown_seconds")),
        }
        gold_rows.append(rec)
        if entry.get("cooldown_seconds") and entry.get("profit_per_cooldown") is not None:
            arcanite = {
                "name": entry["name"],
                "cast": format_duration(entry.get("cast_time_seconds")),
                "cooldown": format_duration(entry.get("cooldown_seconds")),
                "profit": money(entry["profit_per_cooldown"]),
            }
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
        tone = "good" if row["signal"] and (row["signal"].startswith("BUY") or row["signal"] == "buy from vendor") else ""
        buy_rows.append({
            "name": row["name"],
            "signal": row["signal"] or "",
            "tone": tone,
            "current": money_blank(row["current"]),
            "listed": "" if row["listed"] is None else str(row["listed"]),
            "target": money_blank(row["target"]),
            "max_buy": money_blank(row["max_buy"]),
            "vendor": money_blank(row["vendor_price"]),
        })
        history_rows.append({
            "name": row["name"],
            "current": money_blank(row["current"]),
            "median_24h": money_blank(row["median_24h"]),
            "vs_24h": format_pct(row["vs_24h"]),
            "snapshots": "" if not row["snapshots_24h"] else str(row["snapshots_24h"]),
        })

    alchemy, cooking = [], []
    for entry in report:
        if entry["profession"] == "cooking":
            cooking.append({
                "name": entry["name"],
                "mats": entry["mats"],
                "yield": str(entry["expected_yield"]),
                "cost": money(entry["reagent_cost"]) if entry["reagent_cost"] is not None else money(None),
                "min_buyout": money(entry["min_buyout"]) if entry["min_buyout"] is not None else money(None),
                "margin_craft": tone_money(entry["margin_per_craft"]),
                "margin_item": tone_money(entry["margin_per_item"]),
            })
        else:
            alchemy.append({
                "name": entry["name"],
                "mats": entry["mats"],
                "cost": money(entry["reagent_cost"]) if entry["reagent_cost"] is not None else money(None),
                "min_buyout": money(entry["min_buyout"]) if entry["min_buyout"] is not None else money(None),
                "margin_craft": tone_money(entry["margin_per_craft"]),
            })

    herb_payload = []
    for row in herbs:
        today_row = row.get("today")
        item_id = next(int(it["id"]) for it in watch["items"] if it["name"] == row["name"])
        herb_payload.append({
            "id": item_id,
            "name": row["name"],
            "skill": row["skill"],
            "farm_value": money_blank(row["farm_value"]),
            "farm_sort": float(row["farm_value"]) if row["farm_value"] is not None else None,
            "min_buyout": money_blank(row["min_buyout"]),
            "price_sort": row["min_buyout"],
            "median": money_blank(row["median"]),
            "listed": "" if row["listed"] is None else str(row["listed"]),
            "sales": "" if row["sales"] is None else format_sales(row["sales"]),
            "today_high": range_cell(today_row, "high"),
            "today_low": range_cell(today_row, "low"),
            "change_24h": change_pct(rows, item_id, 24),
            "change_7d": change_pct(rows, item_id, 168),
        })
    name_to_id = {it["name"]: int(it["id"]) for it in watch.get("items") or []}
    for name in missing_herbs:
        item = next((it for it in watch["items"] if it["name"] == name), None)
        herb_payload.append({
            "name": name,
            "skill": item.get("herbalism_skill") if item else None,
            "farm_value": money_blank(None),
            "farm_sort": None,
            "min_buyout": money_blank(None),
            "price_sort": None,
            "median": money_blank(None),
            "listed": "",
            "sales": "",
            "today_high": "",
            "today_low": "",
            "change_24h": change_pct(rows, name_to_id[name], 24) if name in name_to_id else "n/a",
            "change_7d": change_pct(rows, name_to_id[name], 168) if name in name_to_id else "n/a",
        })

    charts = []
    for item in watch.get("items") or []:
        item_id = int(item["id"])
        points = []
        for row in rows:
            if int(row["item_id"]) != item_id:
                continue
            if row.get("minBuyout") in ("", None) and row.get("median") in ("", None):
                continue
            points.append({
                "observedAt": row.get("observedAt"),
                "label": format_paris_short(row.get("observedAt")),
                "minBuyout": csv_number(row.get("minBuyout")),
                "median": csv_number(row.get("median")),
            })
        days = []
        for day in last_seven_days(rows, item_id):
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

    scored = [row for row in gold_rows if row["sort"] is not None]
    best = scored[0] if scored else None
    second = scored[1]["name"].lower() if len(scored) > 1 else None
    third = scored[2]["name"].lower() if len(scored) > 2 else None
    if best:
        gold_lead = f"{best['name'].lower()} is the best gold per hour this snapshot, even after the 5% ah cut."
        follow = []
        if second and third:
            follow.append(f"{second} and {third} follow.")
        elif second:
            follow.append(f"{second} follows.")
        if arcanite:
            follow.append(f"{arcanite['name'].lower()} still prints the most gold per transmute, but that's one craft every 2 days.")
        thin = [row["name"].lower() for row in scored if 0 <= (row["sort"] or 0) < 20000]
        # don't over-claim; mention a thin profit if one exists near the bottom of winners
        thin_named = [row["name"].lower() for row in scored if row["sort"] is not None and 0 <= row["sort"] < 20000]
        if thin_named:
            follow.append(f"{thin_named[-1]} is a thin profit at these prices.")
        gold_body = " ".join(follow) if follow else "losing crafts show a negative rate."
    else:
        gold_lead = "no listed crafts had a gold-per-hour this snapshot."
        gold_body = "blank cells mean the item wasn't listed, or the recipe has a cooldown."

    buys = [row for row in buy_rows if row["signal"].startswith("BUY")]
    vendors = [row for row in buy_rows if row["signal"] == "buy from vendor"]
    if buys:
        buy_lead = "BUY this snapshot: " + ", ".join(row["name"].lower() for row in buys) + "."
    else:
        history_signals = [row for row in signals if row.get("signal") not in (None, "buy from vendor")]
        if history_signals and all(row.get("low_confidence") for row in history_signals):
            buy_lead = "no BUY this snapshot, and every history signal is still low confidence until the pull has 24h of prices."
        else:
            buy_lead = "no BUY this snapshot."
    if vendors:
        vendor_names = ", ".join(row["name"].lower() for row in vendors)
        buy_body = f"{vendor_names} {'are' if len(vendors) > 1 else 'is'} cheaper from a vendor than the ah."
        if any(it.get("vendor_stock") for it in watch.get("items") or [] if it.get("name") and any(v["name"] == it["name"] for v in vendors) and it.get("vendor_stock")):
            stocked = [it for it in watch.get("items") or [] if it.get("vendor_stock") and any(v["name"] == it["name"] for v in vendors)]
            for it in stocked:
                buy_body += f" {it['name'].lower()} vendors only keep {it['vendor_stock']} in stock."
    else:
        buy_body = "vendor items still use the vendor list price as a buy-from-vendor override when the ah is more expensive."

    by_farm = sorted(herb_payload, key=lambda r: (r["farm_sort"] is None, -(r["farm_sort"] or 0)))
    top = by_farm[0] if by_farm and by_farm[0]["farm_sort"] is not None else None
    if top:
        herb_lead = f"{top['name'].lower()} leads farm value this snapshot, at {top['farm_value']['text']}."
        # mention a high raw-price herb that ranks lower on farm value, if any
        by_raw = sorted([row for row in herb_payload if row["price_sort"] is not None], key=lambda r: -r["price_sort"])
        herb_body = "farm value is the median, weighted by how well it sells. if daily sales are at least the number listed, the score equals the median."
        if len(by_raw) >= 2 and by_raw[1]["name"] != top["name"]:
            runner = by_raw[1]
            herb_body = (
                f"{runner['name'].lower()} is close in raw price ({runner['min_buyout']['text']}) "
                f"but may sell slower than the number listed, so its farm value is {runner['farm_value']['text']}."
            )
            # add a lower-skill highlight if one ranks in the top 5
            low_skill = [row for row in by_farm if row["farm_sort"] is not None and isinstance(row["skill"], int) and row["skill"] <= 50]
            if low_skill and low_skill[0]["name"] != top["name"]:
                herb_body += f" {low_skill[0]['name'].lower()} is the strongest lower-skill pick."
    else:
        herb_lead = "no herbs had a farm-value score this snapshot."
        herb_body = "a herb needs a median, sales figure, and listing on the latest snapshot to be scored."

    snapshots = sorted({row.get("observedAt") for row in rows if row.get("observedAt")})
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
        "buy_signals": buy_rows,
        "buy_history": history_rows,
        "alchemy": alchemy,
        "cooking": cooking,
        "crafted": price_table([it for it in watch["items"] if it.get("role") == "crafted"], rows, False),
        "reagents": price_table([it for it in watch["items"] if it.get("role") == "reagent"], rows, True),
        "tracked": price_table([it for it in watch["items"] if it.get("role") == "tracked"], rows, False),
        "herbs": herb_payload,
        "herbs_missing": missing_herbs,
        "charts": charts,
        "alerts": alerts,
    }


def write_site(data: dict) -> None:
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    (SITE_DIR / "data.json").write_text(payload + "\n")
    template = TEMPLATE_PATH.read_text()
    if "__LEDGER_DATA__" not in template:
        raise RuntimeError("site_template.html is missing the __LEDGER_DATA__ placeholder")
    html = template.replace("__LEDGER_DATA__", payload)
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

    if not args.margins_only:
        ids = [int(it["id"]) for it in items]
        tooltip = pull_tooltip(ids)
        LAST_TOOLTIP_PATH.write_text(json.dumps(tooltip, indent=2) + "\n")
        now = generated.strftime("%Y-%m-%d %H:%M:%S")
        appended, skipped, added = append_prices(tooltip, existing, now)
        print(f"pull {now} europe/paris: appended {appended} rows, skipped {skipped} unchanged observedAt")
        existing = load_prices()

    report = margins(watch, existing)
    print_margins(report, watch.get("settings") or {})
    signals = buy_signals(watch, existing)
    print_buy_signals(signals, watch.get("settings") or {})
    print_daily_ranges(watch, existing)
    print_herb_ranks(watch, existing)

    if added:
        before = existing[: max(0, len(existing) - len(added))]
        alerts = alerts_for(items, before, added, generated, watch.get("settings") or {})
    else:
        alerts = []
    if alerts:
        print("\nalerts:")
        for line in alerts:
            print(f"  {line}")
    else:
        print("\nalerts: none")

    data = build_dashboard(watch, existing, generated, appended, skipped, alerts)
    write_site(data)
    observed = data["meta"]["latest_observed_at"]
    write_run({
        "ok": True,
        "empty": False,
        "appended": appended,
        "skipped": skipped,
        "alerts": alerts,
        "lastPullParis": generated.strftime("%Y-%m-%d %H:%M:%S"),
        "lastObservedAt": observed,
        "latestObservedParis": data["meta"]["latest_observed"],
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
