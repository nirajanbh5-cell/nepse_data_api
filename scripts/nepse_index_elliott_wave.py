import csv
import json
from datetime import date
from pathlib import Path

from nepse_data_api import Nepse

START_DATE = "2026-05-01"
END_DATE = date.today().isoformat()
OUT = Path("output")
OUT.mkdir(exist_ok=True)


def zigzag(rows, threshold):
    """Percent-reversal swing detector; pivots are analytical candidates, not official wave labels."""
    if len(rows) < 3:
        return []
    pivots = []
    extreme_i = 0
    direction = 0
    for i in range(1, len(rows)):
        p0 = float(rows[extreme_i]["closingIndex"])
        p = float(rows[i]["closingIndex"])
        change = p / p0 - 1
        if direction == 0:
            if abs(change) >= threshold:
                direction = 1 if change > 0 else -1
                pivots.append({"date": rows[extreme_i]["businessDate"], "close": p0, "type": "low" if direction == 1 else "high"})
                extreme_i = i
        elif direction == 1:
            if p >= float(rows[extreme_i]["closingIndex"]):
                extreme_i = i
            elif p / float(rows[extreme_i]["closingIndex"]) - 1 <= -threshold:
                pivots.append({"date": rows[extreme_i]["businessDate"], "close": float(rows[extreme_i]["closingIndex"]), "type": "high"})
                direction = -1
                extreme_i = i
        else:
            if p <= float(rows[extreme_i]["closingIndex"]):
                extreme_i = i
            elif p / float(rows[extreme_i]["closingIndex"]) - 1 >= threshold:
                pivots.append({"date": rows[extreme_i]["businessDate"], "close": float(rows[extreme_i]["closingIndex"]), "type": "low"})
                direction = 1
                extreme_i = i
    if direction:
        pivots.append({"date": rows[extreme_i]["businessDate"], "close": float(rows[extreme_i]["closingIndex"]), "type": "high" if direction == 1 else "low"})
    # Remove duplicate adjacent pivot dates.
    cleaned = []
    for p in pivots:
        if not cleaned or p["date"] != cleaned[-1]["date"]:
            cleaned.append(p)
    return cleaned


def main():
    api = Nepse(cache_ttl=3600, enable_cache=True)
    raw = api.get_index_history("nepse", start_date=START_DATE, end_date=END_DATE, size=500, use_cache=False)
    rows = []
    for r in raw or []:
        try:
            d = str(r.get("businessDate", ""))[:10]
            close = float(r.get("closingIndex"))
            if START_DATE <= d <= END_DATE:
                rows.append({
                    "date": d,
                    "open": float(r.get("openIndex") or 0),
                    "high": float(r.get("highIndex") or 0),
                    "low": float(r.get("lowIndex") or 0),
                    "close": close,
                    "turnover": float(r.get("turnoverValue") or 0),
                    "volume": float(r.get("turnoverVolume") or 0),
                    "transactions": int(r.get("totalTransaction") or 0),
                })
        except (TypeError, ValueError):
            continue
    rows.sort(key=lambda x: x["date"])
    if len(rows) < 20:
        raise RuntimeError(f"Insufficient NEPSE index history returned: {len(rows)} sessions")
    pivots_3 = zigzag(rows, 0.03)
    pivots_5 = zigzag(rows, 0.05)
    payload = {
        "index": "NEPSE",
        "start_date_requested": START_DATE,
        "end_date_requested": END_DATE,
        "first_observation": rows[0]["date"],
        "last_observation": rows[-1]["date"],
        "sessions": len(rows),
        "methodology": "Daily OHLC index history; 3% and 5% close-to-close ZigZag swing candidates. These are not automatic Elliott Wave counts.",
        "pivots_3pct": pivots_3,
        "pivots_5pct": pivots_5,
        "daily_history": rows,
    }
    (OUT / "nepse_index_elliott_wave.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    with (OUT / "nepse_index_daily.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    for threshold, pivots in ((3, pivots_3), (5, pivots_5)):
        with (OUT / f"nepse_index_pivots_{threshold}pct.csv").open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=["date", "close", "type"])
            writer.writeheader()
            writer.writerows(pivots)
    print(f"NEPSE index sessions: {len(rows)}")
    print(f"Data range: {rows[0]['date']} to {rows[-1]['date']}")
    print(f"3% ZigZag pivots: {len(pivots_3)}; 5% ZigZag pivots: {len(pivots_5)}")
    print("Saved daily OHLC, turnover, and swing-pivot outputs in output/")

if __name__ == "__main__":
    main()
