import csv
import json
import math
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


def num(x):
    try:
        return float(str(x).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def parse_date(x):
    if not x:
        return None
    s = str(x)[:10].replace("/", "-")
    for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def dump(name, value):
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def pick(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return None


def main():
    api = Nepse(cache_ttl=30, enable_cache=True)
    # Official NEPSE security price-history endpoint; fetch a generous page.
    raw = api.get_stock_ohlcv(SYMBOL, page=1, size=500, use_cache=False) or []
    dump("ohlcv_raw_schema.json", {
        "response_type": type(raw).__name__,
        "record_count": len(raw) if isinstance(raw, list) else None,
        "first_record": raw[0] if isinstance(raw, list) and raw else raw,
        "first_record_keys": sorted(raw[0].keys()) if isinstance(raw, list) and raw and isinstance(raw[0], dict) else [],
    })
    daily = []
    for r in raw:
        d = parse_date(pick(r, "businessDate", "date"))
        if not d or not (START <= d <= END):
            continue
        daily.append({
            "date": d.isoformat(),
            "open": num(pick(r, "openPrice", "open")),
            "high": num(pick(r, "highPrice", "high")),
            "low": num(pick(r, "lowPrice", "low")),
            "close": num(pick(r, "lastTradedPrice", "closePrice", "close")),
            "volume": num(pick(r, "totalTradeQuantity", "totalTradedQuantity", "totalTradeQty", "totalVolume", "totalTradedQty", "tradeQuantity", "quantity", "volume")),
            "trades": num(pick(r, "totalTrades", "totalTradeCount")),
            "turnover": num(pick(r, "totalTradeValue", "totalTradedValue", "totalTradeAmount", "totalTurnover", "turnover", "tradeValue")),
            "average_price": num(pick(r, "averageTradedPrice", "averagePrice")),
        })
    daily.sort(key=lambda x: x["date"])
    if not daily:
        raise RuntimeError("No VLUCL OHLCV records returned for the requested 90-day window.")

    closes = [x["close"] for x in daily if x["close"] is not None]
    volumes = [x["volume"] or 0 for x in daily]
    for i, row in enumerate(daily):
        for n in (5, 10, 20, 50):
            vals = [x["close"] for x in daily[max(0, i-n+1):i+1] if x["close"] is not None]
            row[f"sma_{n}"] = round(sum(vals)/len(vals), 4) if len(vals) == n else None
        if i >= 19:
            base = volumes[i-19:i]
            avg = sum(base)/len(base) if base else 0
            row["volume_vs_prior20d_avg"] = round(volumes[i]/avg, 3) if avg else None
        else:
            row["volume_vs_prior20d_avg"] = None
        if i:
            prev = daily[i-1]["close"]
            row["daily_return_pct"] = round((row["close"]/prev-1)*100, 3) if row["close"] and prev else None
        else:
            row["daily_return_pct"] = None

    # RSI-14, using simple average gain/loss for a transparent descriptive indicator.
    for i, row in enumerate(daily):
        if i < 14:
            row["rsi14"] = None
            continue
        changes = [daily[j]["close"]-daily[j-1]["close"] for j in range(i-13, i+1)
                   if daily[j]["close"] is not None and daily[j-1]["close"] is not None]
        gains = [max(v, 0) for v in changes]
        losses = [max(-v, 0) for v in changes]
        ag = sum(gains)/len(gains) if gains else 0
        al = sum(losses)/len(losses) if losses else 0
        row["rsi14"] = round(100 if al == 0 and ag > 0 else (0 if al == 0 else 100-100/(1+ag/al)), 2)

    # Daily summary: actual records and transparent period aggregates.
    vols = [v for v in volumes if v is not None]
    total_vol = sum(vols)
    summary = {
        "symbol": SYMBOL,
        "source": "NEPSE official website API via nepse-data-api",
        "retrieved_at_utc": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "requested_window": {"from": START.isoformat(), "to": END.isoformat()},
        "actual_data_window": {"from": daily[0]["date"], "to": daily[-1]["date"]},
        "sessions": len(daily),
        "first_close": daily[0]["close"],
        "last_close": daily[-1]["close"],
        "price_change_pct": round((daily[-1]["close"]/daily[0]["close"]-1)*100, 2) if daily[0]["close"] else None,
        "total_volume": total_vol,
        "average_daily_volume": round(total_vol/len(daily), 2),
        "median_daily_volume": statistics.median(vols) if vols else None,
        "max_volume": max(vols) if vols else None,
        "max_volume_date": next((x["date"] for x in daily if x["volume"] == max(vols)), None) if vols else None,
        "last_close_sma20": daily[-1]["sma_20"],
        "last_close_sma50": daily[-1]["sma_50"],
        "last_rsi14": daily[-1]["rsi14"],
    }
    # Weekly buckets (NEPSE session weeks) and calendar-month slices.
    weekly = []
    for i in range(0, len(daily), 5):
        chunk = daily[i:i+5]
        v = sum(x["volume"] or 0 for x in chunk)
        weekly.append({"from": chunk[0]["date"], "to": chunk[-1]["date"],
                       "sessions": len(chunk), "first_close": chunk[0]["close"],
                       "last_close": chunk[-1]["close"], "volume": v,
                       "change_pct": round((chunk[-1]["close"]/chunk[0]["close"]-1)*100, 2)
                       if chunk[0]["close"] else None})
    monthly = defaultdict(list)
    for x in daily:
        monthly[x["date"][:7]].append(x)
    monthly_rows = []
    for m, chunk in sorted(monthly.items()):
        monthly_rows.append({"month": m, "sessions": len(chunk),
                             "first_close": chunk[0]["close"], "last_close": chunk[-1]["close"],
                             "volume": sum(x["volume"] or 0 for x in chunk),
                             "change_pct": round((chunk[-1]["close"]/chunk[0]["close"]-1)*100, 2)
                             if chunk[0]["close"] else None})

    # Current-session floorsheet only. Library source code explicitly states
    # that historical floorsheet requests return latest-session data.
    floorsheet = api.get_floorsheet(symbol=SYMBOL, size=500, limit=0) or []
    broker = defaultdict(lambda: {"buy_qty": 0, "sell_qty": 0, "buy_value": 0.0, "sell_value": 0.0, "buy_trades": 0, "sell_trades": 0})
    for t in floorsheet:
        buyer = str(pick(t, "buyerBrokerName", "buyerBroker", "buyerMemberName", "buyerBrokerCode") or "UNKNOWN")
        seller = str(pick(t, "sellerBrokerName", "sellerBroker", "sellerMemberName", "sellerBrokerCode") or "UNKNOWN")
        qty = num(pick(t, "contractQuantity", "quantity", "tradeQuantity")) or 0
        rate = num(pick(t, "contractRate", "rate", "price")) or 0
        broker[buyer]["buy_qty"] += qty
        broker[buyer]["buy_value"] += qty*rate
        broker[buyer]["buy_trades"] += 1
        broker[seller]["sell_qty"] += qty
        broker[seller]["sell_value"] += qty*rate
        broker[seller]["sell_trades"] += 1
    broker_rows = []
    for name, x in broker.items():
        broker_rows.append({"broker": name, **x,
                            "net_qty": x["buy_qty"]-x["sell_qty"],
                            "net_value": round(x["buy_value"]-x["sell_value"], 2)})
    broker_rows.sort(key=lambda x: abs(x["net_qty"]), reverse=True)

    # News endpoint may provide relevant company announcements; preserve raw response.
    try:
        news = api.get_company_news(SYMBOL, use_cache=False)
    except Exception as exc:
        news = {"fetch_error": str(exc)}

    dump("daily_ohlcv_and_indicators.json", daily)
    dump("summary.json", summary)
    dump("weekly_summary.json", weekly)
    dump("monthly_summary.json", monthly_rows)
    dump("latest_session_broker_activity_only.json", {
        "warning": "Latest session only. Historical broker attribution is not available from this floorsheet endpoint.",
        "records_returned": len(floorsheet),
        "broker_rows": broker_rows,
        "raw_sample": floorsheet[:10],
    })
    dump("company_news_raw.json", news)
    news_attachments = []
    if isinstance(news, list):
        for item in news:
            docs = item.get("applicationDocumentDetailsList") or []
            headline = (item.get("companyNews") or {}).get("newsHeadline")
            for doc in docs:
                encrypted_id = doc.get("encryptedId")
                news_attachments.append({
                    "headline": headline,
                    "submitted_date": doc.get("submittedDate"),
                    "file_path": doc.get("filePath"),
                    "encrypted_id": encrypted_id,
                    "official_url": (f"https://www.nepalstock.com/api/nots/application/fetchFiles?encryptedId={encrypted_id}" if encrypted_id else None),
                })
    dump("company_news_attachments.json", news_attachments)
    with (OUT / "daily_ohlcv_and_indicators.csv").open("w", newline="", encoding="utf-8-sig") as f:
        fields = list(daily[0].keys())
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(daily)
    print(json.dumps(summary, indent=2))
    print(f"Daily rows: {len(daily)}; current-session floorsheet rows: {len(floorsheet)}")

if __name__ == "__main__":
    main()
