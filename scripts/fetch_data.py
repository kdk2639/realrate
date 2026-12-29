#!/usr/bin/env python3
"""Fetch real-rate dashboard data and write data/realrate.json.

Sources (all public, no API key):
  FRED fredgraph.csv  - rates, breakevens, dollar, Fed balance sheet, M2, core PCE, KR/JP 10Y
  Yahoo Finance chart - COMEX gold futures GC=F (daily), BTC-USD (daily)
  Hyperliquid info    - xyz:GOLD and BTC daily candles (fallback / recent overlay)
  Coinbase Exchange   - BTC-USD daily candles (fallback)
If a source fails, the previous value from the existing JSON is kept.
"""
import csv, io, json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta, date

KST = timezone(timedelta(hours=9))
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "realrate.json")
UA = "Mozilla/5.0"  # Yahoo returns 429 for a full Chrome UA from this box; FRED stalls on browser UAs (handled in get)

FRED = {
    "DFII10": "미국 10년 TIPS 실질금리",
    "DGS10": "미국 10년 국채 명목금리",
    "T10YIE": "미국 10년 기대인플레이션(BEI)",
    "DFII5": "미국 5년 TIPS 실질금리",
    "T5YIE": "미국 5년 기대인플레이션(BEI)",
    "DFF": "실효 연방기금금리",
    "DTWEXBGS": "달러인덱스(광의, 연준)",
    "WALCL": "연준 총자산(백만 달러)",
    "M2SL": "미국 M2(십억 달러)",
    "PCEPILFE": "근원 PCE 물가지수",
    "IRLTLT01KRM156N": "한국 10년 국채(월간)",
    "IRLTLT01JPM156N": "일본 10년 국채(월간)",
}

errors = []

def get(url, data=None, tries=3, timeout=40):
    """Use curl: FRED stalls browser-like User-Agents sent by urllib, while Yahoo needs a browser UA."""
    import subprocess
    ua = UA if ("yahoo.com" in url or "coinbase.com" in url) else "curl/8.5"
    last = None
    for i in range(tries):
        cmd = ["curl", "-sS", "-L", "--compressed", "-m", str(timeout), "-A", ua, "-w", "\n%{http_code}", url]
        if data:
            cmd[1:1] = ["-X", "POST", "-H", "Content-Type: application/json", "--data-binary", data.decode()]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 10)
            body, _, code = p.stdout.rpartition("\n")
            if p.returncode == 0 and code == "200":
                return body
            last = RuntimeError(f"curl rc={p.returncode} http={code} {p.stderr.strip()[:120]}")
        except Exception as e:  # noqa
            last = e
        time.sleep(2 * (i + 1))
    raise last

def fred(sid):
    txt = get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}")
    rows = list(csv.reader(io.StringIO(txt)))
    if not rows or len(rows) < 2 or rows[0][0].lower() not in ("observation_date", "date"):
        raise ValueError(f"unexpected FRED response for {sid}: {txt[:80]!r}")
    out = []
    for r in rows[1:]:
        if len(r) < 2 or r[1] in ("", "."):
            continue
        try:
            out.append([r[0], round(float(r[1]), 4)])
        except ValueError:
            pass
    if not out:
        raise ValueError(f"no data for {sid}")
    return out

def yahoo(sym, start):
    p1 = int(datetime(*start, tzinfo=timezone.utc).timestamp())
    p2 = int(time.time()) + 86400
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{sym}?period1={p1}&period2={p2}&interval=1d"
    try:
        j = json.loads(get(url))
    except Exception:
        j = json.loads(get(url.replace("query2", "query1")))
    res = j["chart"]["result"][0]
    off = res["meta"].get("gmtoffset", 0) or 0
    ts = res["timestamp"]
    cl = res["indicators"]["quote"][0]["close"]
    m = {}
    for t, c in zip(ts, cl):
        if c is None:
            continue
        d = datetime.fromtimestamp(t + off, timezone.utc).date().isoformat()
        m[d] = round(float(c), 2)
    if len(m) < 100:
        raise ValueError(f"yahoo {sym}: too few rows {len(m)}")
    return sorted([d, v] for d, v in m.items())

def hl(coin, start=(2019, 1, 1)):
    body = json.dumps({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d",
                       "startTime": int(datetime(*start, tzinfo=timezone.utc).timestamp() * 1000),
                       "endTime": int(time.time() * 1000)}}).encode()
    j = json.loads(get("https://api.hyperliquid.xyz/info", data=body))
    out = []
    for k in j:
        d = datetime.fromtimestamp(k["t"] / 1000, timezone.utc).date().isoformat()
        out.append([d, round(float(k["c"]), 2)])
    if not out:
        raise ValueError(f"HL {coin}: empty")
    return out

def coinbase_btc():
    m = {}
    end = datetime.now(timezone.utc)
    start = datetime(2015, 1, 1, tzinfo=timezone.utc)
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=299), end)
        url = ("https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=86400"
               f"&start={cur.isoformat()}&end={nxt.isoformat()}")
        for k in json.loads(get(url)):
            d = datetime.fromtimestamp(k[0], timezone.utc).date().isoformat()
            m[d] = round(float(k[4]), 2)
        cur = nxt
        time.sleep(0.25)
    if len(m) < 100:
        raise ValueError("coinbase: too few rows")
    return sorted([d, v] for d, v in m.items())

def prev_data():
    try:
        with open(OUT) as f:
            return json.load(f)
    except Exception:
        return {}

def month_avg(daily):
    acc = {}
    for d, v in daily:
        acc.setdefault(d[:7], []).append(v)
    return [[k + "-01", round(sum(v) / len(v), 4)] for k, v in sorted(acc.items())]

def yoy(monthly):
    idx = {d[:7]: v for d, v in monthly}
    out = []
    for d, v in monthly:
        y, m = int(d[:4]), int(d[5:7])
        p = idx.get(f"{y-1:04d}-{m:02d}")
        if p:
            out.append([d, round((v / p - 1) * 100, 3)])
    return out

def main():
    prev = prev_data()
    pseries = prev.get("series", {})
    series, src = {}, {}

    for sid in FRED:
        try:
            series[sid] = fred(sid)
            src[sid] = "FRED"
        except Exception as e:
            errors.append(f"FRED {sid}: {e}")
            if sid in pseries:
                series[sid] = pseries[sid]; src[sid] = "이전 데이터 유지"

    # Gold: Yahoo GC=F long history, HL xyz:GOLD fallback
    gold_hl = None
    try:
        gold_hl = hl("xyz:GOLD")
    except Exception as e:
        errors.append(f"HL xyz:GOLD: {e}")
    try:
        series["GOLD"] = yahoo("GC=F", (2000, 1, 1))
        src["GOLD"] = "Yahoo Finance GC=F (COMEX 금 선물)"
    except Exception as e:
        errors.append(f"Yahoo GC=F: {e}")
        if gold_hl:
            series["GOLD"] = gold_hl; src["GOLD"] = "Hyperliquid xyz:GOLD"
        elif "GOLD" in pseries:
            series["GOLD"] = pseries["GOLD"]; src["GOLD"] = "이전 데이터 유지"
    if gold_hl:
        series["GOLD_HL"] = gold_hl

    # BTC: Yahoo BTC-USD, fallback HL, fallback Coinbase
    try:
        series["BTC"] = yahoo("BTC-USD", (2014, 1, 1))
        src["BTC"] = "Yahoo Finance BTC-USD"
    except Exception as e:
        errors.append(f"Yahoo BTC-USD: {e}")
        try:
            series["BTC"] = hl("BTC"); src["BTC"] = "Hyperliquid BTC"
        except Exception as e2:
            errors.append(f"HL BTC: {e2}")
            try:
                series["BTC"] = coinbase_btc(); src["BTC"] = "Coinbase BTC-USD"
            except Exception as e3:
                errors.append(f"Coinbase BTC: {e3}")
                if "BTC" in pseries:
                    series["BTC"] = pseries["BTC"]; src["BTC"] = "이전 데이터 유지"
    try:
        series["BTC_HL"] = hl("BTC")
    except Exception as e:
        errors.append(f"HL BTC: {e}")

    # Derived
    if "DGS10" in series:
        series["US10Y_M"] = month_avg(series["DGS10"])
    if "M2SL" in series:
        series["M2_YOY"] = yoy(series["M2SL"])
    if "PCEPILFE" in series:
        series["COREPCE_YOY"] = yoy(series["PCEPILFE"])
    if "DGS10" in series and "T10YIE" in series:
        bei = dict(series["T10YIE"])
        series["REAL_CALC"] = [[d, round(v - bei[d], 4)] for d, v in series["DGS10"] if d in bei]
    if "US10Y_M" in series:
        us = dict(series["US10Y_M"])
        for sid, key in (("IRLTLT01KRM156N", "SPREAD_KR"), ("IRLTLT01JPM156N", "SPREAD_JP")):
            if sid in series:
                series[key] = [[d, round(us[d] - v, 4)] for d, v in series[sid] if d in us]

    if "DFII10" not in series or "GOLD" not in series or "BTC" not in series:
        print("critical series missing; not writing", errors, file=sys.stderr)
        sys.exit(1)

    now = datetime.now(KST)
    doc = {
        "generated_at_kst": now.strftime("%Y-%m-%d %H:%M KST"),
        "sources": src,
        "series_names": FRED,
        "errors": errors,
        "last_dates": {k: v[-1][0] for k, v in series.items() if v},
        "series": series,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)
    for k, v in series.items():
        print(f"{k:18s} {len(v):6d}  {v[0][0]} .. {v[-1][0]}  last={v[-1][1]}  [{src.get(k,'derived')}]")
    print("errors:", errors)

if __name__ == "__main__":
    main()
