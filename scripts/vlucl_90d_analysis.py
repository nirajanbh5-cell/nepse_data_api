import csv
import json
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from nepse_data_api import Nepse

SYMBOL = "VLUCL"
END = date.today()
START = END - timedelta(days=90)
OUT = Path("output/vlucl_90d")
OUT.mkdir(parents=True, exist_ok=True)


def dump(name, value):
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def number(value):
    try:
        if value is None or value == "":
            return None
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def first_value(row, keys):
    if not isinstance(row, dict):
        return None
    for key in keys:
        if row.get(key) is not None:
            return row[key]
    return None


def normalised_key(key):
    return "".join(ch.lower() for ch in str(key) if ch.isalnum())


def value_by_key_family(row, exact, contains):
    value = first_value(row, exact)
    if value is not None:
        return value
    if isinstance(row, dict):
        for key, val in row.items():
            k = normalised_key(key)
            if val is not None and any(token in k for token in contains):
                return val
    return None


def parse_day(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # NEPSE graph payloads may encode epoch milliseconds.
        try:
            return datetime.fromtimestamp(value / 1000).date()
        except (ValueError, OSError, OverflowError):
            return None
    raw = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw[:10], fmt).date()
        except ValueError:
            pass
    return None


def unwrap_records(raw):
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for key in ("content", "records", "data", "floorsheets"):
            val = raw.get(key)
            if isinstance(val, list):
                return val
            if isinstance(val, dict) and isinstance(val.get("content"), list):
                return val["content"]
    return []


def main():
    api = Nepse(cache_ttl=30, enable_cache=True)

    raw = api.get_stock_ohlcv(SYMBOL, page=1, size=500, use_cache=False)
    records = unwrap_records(raw)
    dump("ohlcv_raw_schema.json", {
        "response_type": type(raw).__name__,
        "record_count": len(records),
        "top_level_keys": sorted(raw.keys()) if isinstance(raw, dict) else [],
        "first_record": records[0] if records else None,
        "first_record_keys": sorted(records[0].keys()) if records and isinstance(records[0], dict) else [],
        "note": "Raw response schema is retained to make missing or renamed NEPSE fields auditable."
    })
    if not records:
        raise RuntimeError(f"NEPSE returned no OHLCV rows. Response type={type(raw).__name__}")

    daily = []
    rejected = []
    for row in records:
        if not isinstance(row, dict):
            continue
        d = parse_day(first_value(row, ("businessDate", "date", "tradeDate", "business_date")))
        if d is None or not (START <= d <= END):
            continue
        close = number(first_value(row, ("lastTradedPrice", "closePrice", "close", "ltp")))
        volume_raw = value_by_key_family(
            row,
            ("totalTradeQuantity", "totalTradedQuantity", "totalTradeQty", "totalVolume",
             "totalTradedQty", "tradeQuantity", "quantity", "volume"),
            ("quantity", "volume", "qty")
        )
        turnover_raw = value_by_key_family(
            row,
            ("totalTradeValue", "totalTradedValue", "totalTradeAmount", "totalTurnover",
             "turnover", "tradeValue", "amount"),
            ("tradevalue", "tradeamount", "turnover", "amount")
        )
        item = {
            "date": d.isoformat(),
            "open": number(first_value(row, ("openPrice", "open"))),
            "high": number(first_value(row, ("highPrice", "high"))),
            "low": number(first_value(row, ("lowPrice", "low"))),
            "close": close,
            "volume": number(volume_raw),
            "trades": number(first_value(row, ("totalTrades", "totalTradeCount", "trades"))),
            "turnover": number(turnover_raw),
            "average_price": number(first_value(row, ("averageTradedPrice", "averagePrice"))),
            "raw_keys": sorted(row.keys())
        }
        if close is None:
            rejected.append({"reason": "missing_close", "row": row})
            continue
        daily.append(item)

    daily.sort(key=lambda x: x["date"])
    # Deduplicate dates, retaining the last returned row for each date.
    by_date = {x["date"]: x for x in daily}
    daily = [by_date[k] for k in sorted(by_date)]
    if not daily:
        raise RuntimeError("OHLCV rows were returned but none contained usable dates and closing prices.")

    closes = [x["close"] for x in daily]
    for i, row in enumerate(daily):
        for n in (5, 10, 20, 50):
            vals = closes[max(0, i - n + 1):i + 1]
            row[f"sma_{n}"] = round(sum(vals) / n, 4) if len(vals) == n else None
        if i:
            row["daily_return_pct"] = round((row["close"] / daily[i - 1]["close"] - 1) * 100, 3)
        else:
            row["daily_return_pct"] = None
        if i >= 14:
            changes = [closes[j] - closes[j - 1] for j in range(i - 13, i + 1)]
            gains = [max(v, 0) for v in changes]
            losses = [max(-v, 0) for v in changes]
            avg_gain = sum(gains) / 14
            avg_loss = sum(losses) / 14
            row["rsi14"] = round(100 if avg_loss == 0 and avg_gain > 0 else
                                 (0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)), 2)
        else:
            row["rsi14"] = None

    known_volumes = [x["volume"] for x in daily if x["volume"] is not None]
    for i, row in enumerate(daily):
        prior = [x["volume"] for x in daily[max(0, i - 20):i] if x["volume"] is not None]
        row["volume_vs_prior20d_avg"] = (
            round(row["volume"] / (sum(prior) / len(prior)), 3)
            if row["volume"] is not None and prior and sum(prior) > 0 else None
        )

    total_volume = sum(known_volumes) if known_volumes else None
    summary = {
        "symbol": SYMBOL,
        "source": "NEPSE official website API via nepse-data-api",
        "retrieved_at_utc": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "requested_window": {"from": START.isoformat(), "to": END.isoformat()},
        "actual_data_window": {"from": daily[0]["date"], "to": daily[-1]["date"]},
        "sessions": len(daily),
        "first_close": daily[0]["close"],
        "last_close": daily[-1]["close"],
        "price_change_pct": round((daily[-1]["close"] / daily[0]["close"] - 1) * 100, 2),
        "volume_field_coverage": f"{len(known_volumes)}/{len(daily)}",
        "total_volume": total_volume,
        "average_daily_volume": round(total_volume / len(known_volumes), 2) if known_volumes else None,
        "median_daily_volume": statistics.median(known_volumes) if known_volumes else None,
        "max_volume": max(known_volumes) if known_volumes else None,
        "max_volume_date": next((x["date"] for x in daily if x["volume"] == max(known_volumes)), None) if known_volumes else None,
        "last_close_sma20": daily[-1]["sma_20"],
        "last_close_sma50": daily[-1]["sma_50"],
        "last_rsi14": daily[-1]["rsi14"],
        "rejected_rows": len(rejected)
    }

    weekly = []
    for i in range(0, len(daily), 5):
        chunk = daily[i:i + 5]
        v = [x["volume"] for x in chunk if x["volume"] is not None]
        weekly.append({
            "from": chunk[0]["date"], "to": chunk[-1]["date"], "sessions": len(chunk),
            "first_close": chunk[0]["close"], "last_close": chunk[-1]["close"],
            "volume": sum(v) if v else None,
            "volume_coverage": f"{len(v)}/{len(chunk)}",
            "change_pct": round((chunk[-1]["close"] / chunk[0]["close"] - 1) * 100, 2)
        })

    monthly_map = defaultdict(list)
    for row in daily:
        monthly_map[row["date"][:7]].append(row)
    monthly = []
    for month, chunk in sorted(monthly_map.items()):
        v = [x["volume"] for x in chunk if x["volume"] is not None]
        monthly.append({
            "month": month, "sessions": len(chunk),
            "first_close": chunk[0]["close"], "last_close": chunk[-1]["close"],
            "volume": sum(v) if v else None,
            "volume_coverage": f"{len(v)}/{len(chunk)}",
            "change_pct": round((chunk[-1]["close"] / chunk[0]["close"] - 1) * 100, 2)
        })

    # Floorsheet API only exposes the latest trading session, not historical dates.
    # Fetch a bounded number of pages so a large market session cannot stall the job.
    floorsheet_raw = api.get_floorsheet(symbol=SYMBOL, size=500, limit=5, page=0)
    floorsheet = unwrap_records(floorsheet_raw)
    broker = defaultdict(lambda: {"buy_qty": 0, "sell_qty": 0, "buy_value": 0.0,
                                  "sell_value": 0.0, "buy_trades": 0, "sell_trades": 0})
    for trade in floorsheet:
        buyer = first_value(trade, ("buyerBrokerName", "buyerBroker", "buyerMemberName",
                                    "buyerMemberId", "buyerBrokerCode", "buyerBrokerId"))
        seller = first_value(trade, ("sellerBrokerName", "sellerBroker", "sellerMemberName",
                                     "sellerMemberId", "sellerBrokerCode", "sellerBrokerId"))
        buyer = str(buyer if buyer is not None else "UNKNOWN")
        seller = str(seller if seller is not None else "UNKNOWN")
        qty = number(first_value(trade, ("contractQuantity", "quantity", "tradeQuantity"))) or 0
        rate = number(first_value(trade, ("contractRate", "rate", "price"))) or 0
        broker[buyer]["buy_qty"] += qty
        broker[buyer]["buy_value"] += qty * rate
        broker[buyer]["buy_trades"] += 1
        broker[seller]["sell_qty"] += qty
        broker[seller]["sell_value"] += qty * rate
        broker[seller]["sell_trades"] += 1

    broker_rows = []
    for name, values in broker.items():
        broker_rows.append({
            "broker": name, **values,
            "net_qty": values["buy_qty"] - values["sell_qty"],
            "net_value": round(values["buy_value"] - values["sell_value"], 2)
        })
    broker_rows.sort(key=lambda x: abs(x["net_qty"]), reverse=True)

    try:
        news = api.get_company_news(SYMBOL, use_cache=False)
    except Exception as exc:
        news = {"fetch_error": str(exc)}

    dump("daily_ohlcv_and_indicators.json", daily)
    dump("summary.json", summary)
    dump("weekly_summary.json", weekly)
    dump("monthly_summary.json", monthly)
    dump("rejected_ohlcv_rows.json", rejected)
    dump("latest_session_broker_activity_only.json", {
        "warning": "Latest session only. Historical broker attribution is not provided by this floorsheet endpoint.",
        "records_returned": len(floorsheet),
        "raw_response_type": type(floorsheet_raw).__name__,
        "raw_first_record": floorsheet[0] if floorsheet else None,
        "raw_first_record_keys": sorted(floorsheet[0].keys()) if floorsheet and isinstance(floorsheet[0], dict) else [],
        "broker_rows": broker_rows
    })
    dump("company_news_raw.json", news)

    fields = [key for key in daily[0].keys() if key != "raw_keys"]
    with (OUT / "daily_ohlcv_and_indicators.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows([{k: row.get(k) for k in fields} for row in daily])

    print(json.dumps(summary, indent=2))
    print(f"Daily rows: {len(daily)}; floorsheet rows: {len(floorsheet)}")


if __name__ == "__main__":
    main()
