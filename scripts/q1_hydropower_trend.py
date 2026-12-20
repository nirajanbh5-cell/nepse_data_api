import csv
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from nepse_data_api import Nepse

FY_Q1 = ("2083/84", "2083-84", "2083-2084")
FY_Q4 = ("2082/83", "2082-83", "2082-2083")
OUT = Path("output")
OUT.mkdir(exist_ok=True)

def norm(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()

def nested_text(obj):
    if isinstance(obj, dict):
        return " ".join(nested_text(v) for v in obj.values())
    if isinstance(obj, list):
        return " ".join(nested_text(v) for v in obj)
    return str(obj or "")

def fiscal_and_quarter(report):
    fr = report.get("fiscalReport") or {}
    fy = (fr.get("financialYear") or {}).get("fyNameNepali", "")
    q = (fr.get("quarterMaster") or {}).get("quarterName", "")
    return norm(fy), norm(q), fr

def is_target_period(fy, q, period):
    fy_terms = FY_Q1 if period == "q1" else FY_Q4
    fy_ok = any(norm(x) in fy for x in fy_terms)
    q1_terms = ("first", "1st", "प्रथम", "पहिलो", "q1", "quarter 1", "1")
    q4_terms = ("fourth", "4th", "चौथो", "चौथ", "q4", "quarter 4", "4")
    terms = q1_terms if period == "q1" else q4_terms
    q_ok = any(t in q for t in terms)
    return fy_ok and q_ok

def extract_date_candidates(obj, path=""):
    found = []
    date_keys = ("date", "published", "publish", "created", "application", "approved", "submitted", "news")
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else k
            if any(x in k.lower() for x in date_keys) and isinstance(v, (str, int, float)):
                sv = str(v)
                if re.search(r"20\d{2}[-/]\d{1,2}[-/]\d{1,2}", sv) or re.search(r"\d{1,2}[-/]\d{1,2}[-/]20\d{2}", sv):
                    found.append((p, sv))
            found.extend(extract_date_candidates(v, p))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found.extend(extract_date_candidates(v, f"{path}[{i}]"))
    return found

def parse_iso_date(value):
    value = str(value)[:10].replace("/", "-")
    for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None

def as_float(value):
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None

def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

def main():
    nepse = Nepse(cache_ttl=3600, enable_cache=True)
    companies = nepse.get_company_list()
    sectors = nepse.get_sector_list()
    write_json(OUT / "company_list_raw.json", companies)
    write_json(OUT / "sector_list_raw.json", sectors)

    # Build a candidate hydropower universe from company metadata. If the
    # API shape changes, preserve raw files and make the omission visible.
    hydro_symbols = set()
    company_rows = companies if isinstance(companies, list) else companies.get("content", []) if isinstance(companies, dict) else []
    for c in company_rows:
        text_blob = norm(nested_text(c))
        symbol = c.get("symbol") or c.get("securitySymbol") or c.get("stockSymbol")
        if symbol and ("hydro" in text_blob or "जलविद्युत" in text_blob or "hydropower" in text_blob):
            hydro_symbols.add(str(symbol).upper())

    # Fallback to securities whose own record contains a hydropower sector label.
    if not hydro_symbols:
        securities = nepse.get_security_list()
        sec_rows = securities if isinstance(securities, list) else securities.get("content", []) if isinstance(securities, dict) else []
        for c in sec_rows:
            text_blob = norm(nested_text(c))
            symbol = c.get("symbol")
            if symbol and ("hydro" in text_blob or "जलविद्युत" in text_blob):
                hydro_symbols.add(str(symbol).upper())

    if not hydro_symbols:
        raise RuntimeError("Could not identify hydropower tickers from company/security metadata. Raw metadata was saved; inspect schema before proceeding.")

    rows = []
    raw_reports = {}
    for idx, symbol in enumerate(sorted(hydro_symbols), 1):
        print(f"[{idx}/{len(hydro_symbols)}] {symbol}", flush=True)
        reports = nepse.get_financial_reports(symbol, use_cache=False)
        raw_reports[symbol] = reports
        q1_matches, q4_matches = [], []
        for r in reports or []:
            fy, q, fr = fiscal_and_quarter(r)
            if is_target_period(fy, q, "q1"):
                q1_matches.append((r, fr))
            if is_target_period(fy, q, "q4"):
                q4_matches.append((r, fr))
        if not q1_matches:
            continue
        # Select latest matching record if API returns duplicates.
        q1_report, q1 = q1_matches[0]
        q4_report, q4 = q4_matches[0] if q4_matches else ({}, {})
        q1_eps = as_float(q1.get("epsValue"))
        q4_eps = as_float(q4.get("epsValue"))
        if q1_eps is None or q1_eps <= 15:
            continue

        date_candidates = extract_date_candidates(q1_report)
        pub_date = None
        chosen_date_field = ""
        for field, value in date_candidates:
            parsed = parse_iso_date(value)
            if parsed:
                pub_date, chosen_date_field = parsed, field
                break

        price_rows = []
        before_after = []
        if pub_date:
            hist = nepse.get_stock_ohlcv(symbol, page=1, size=500, use_cache=False)
            for p in hist or []:
                d = parse_iso_date(p.get("businessDate"))
                if d and abs((d - pub_date).days) <= 60:
                    price_rows.append(p)
            price_rows.sort(key=lambda x: parse_iso_date(x.get("businessDate")) or date.min)
            dates = [parse_iso_date(p.get("businessDate")) for p in price_rows]
            prior = [p for p in price_rows if parse_iso_date(p.get("businessDate")) < pub_date][-15:]
            # Exclude the report date itself: the post-event window contains
            # the next 15 trading sessions strictly after the candidate date.
            after = [p for p in price_rows if parse_iso_date(p.get("businessDate")) > pub_date][:15]
            for label, window in (("before", prior), ("after", after)):
                closes = [as_float(p.get("lastTradedPrice")) for p in window]
                closes = [x for x in closes if x is not None]
                ma = sum(closes) / len(closes) if closes else None
                before_after.append({
                    "window": label,
                    "trading_days": len(closes),
                    "first_date": window[0].get("businessDate") if window else None,
                    "last_date": window[-1].get("businessDate") if window else None,
                    "sma_close": ma,
                })
            for p in price_rows:
                price_date = parse_iso_date(p.get("businessDate"))
                p["window_relative_to_report"] = (
                    "before" if price_date < pub_date else "report_date" if price_date == pub_date else "after"
                )

        rows.append({
            "symbol": symbol,
            "q1_fy": (q1.get("financialYear") or {}).get("fyNameNepali"),
            "q1_quarter": (q1.get("quarterMaster") or {}).get("quarterName"),
            "q1_eps_annualized_reported": q1_eps,
            "q4_fy": (q4.get("financialYear") or {}).get("fyNameNepali") if q4 else None,
            "q4_quarter": (q4.get("quarterMaster") or {}).get("quarterName") if q4 else None,
            "q4_eps_reported": q4_eps,
            "eps_change": (q1_eps - q4_eps) if q4_eps is not None else None,
            "report_date_candidate": pub_date.isoformat() if pub_date else None,
            "report_date_source_field": chosen_date_field or None,
            "report_date_validation": "candidate_only_verify_against_official_NE​​PSE_disclosure",
            "price_window_summary": before_after,
            "raw_q1_report": q1_report,
            "raw_q4_report": q4_report,
            "price_history_near_report": price_rows,
        })

    write_json(OUT / "q1_hydropower_eps_gt15_detail.json", rows)
    write_json(OUT / "all_hydropower_financial_reports_raw.json", raw_reports)
    csv_rows = []
    for r in rows:
        pre = next((x for x in r["price_window_summary"] if x["window"] == "before"), {})
        post = next((x for x in r["price_window_summary"] if x["window"] == "after"), {})
        csv_rows.append({
            "symbol": r["symbol"],
            "q1_eps_annualized_reported": r["q1_eps_annualized_reported"],
            "q4_eps_reported": r["q4_eps_reported"],
            "eps_change": r["eps_change"],
            "report_date_candidate": r["report_date_candidate"],
            "report_date_source_field": r["report_date_source_field"],
            "pre15_from_date": pre.get("first_date"),
            "pre15_to_date": pre.get("last_date"),
            "pre15_sma_close": pre.get("sma_close"),
            "pre15_days": pre.get("trading_days"),
            "post15_from_date": post.get("first_date"),
            "post15_to_date": post.get("last_date"),
            "post15_sma_close": post.get("sma_close"),
            "post15_days": post.get("trading_days"),
        })
    with (OUT / "q1_hydropower_eps_gt15_summary.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(csv_rows[0].keys()) if csv_rows else [
            "symbol","q1_eps_annualized_reported","q4_eps_reported","eps_change",
            "report_date_candidate","report_date_source_field","pre15_from_date","pre15_to_date",
            "pre15_sma_close","pre15_days","post15_from_date","post15_to_date","post15_sma_close","post15_days"])
        writer.writeheader()
        writer.writerows(csv_rows)

    print(f"Hydropower tickers identified: {len(hydro_symbols)}")
    print(f"Q1 annualized EPS > Rs 15: {len(rows)}")
    print("Report dates are candidate dates only; validate against the official NEPSE disclosure/PDF before interpreting the event window.")
    print("Pre window = 15 trading sessions strictly before the candidate date; post window = next 15 trading sessions strictly after it. The report date itself is excluded from both averages.")
    print("Output files are in output/.")

if __name__ == "__main__":
    main()
