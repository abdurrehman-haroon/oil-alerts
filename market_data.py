#!/usr/bin/env python3
"""Wider market context for the Daily Wrap, and the raw price / positioning series kept in the history.

  python3 market_data.py          print the context as JSON (a quick check that every source answers)

- context():  WTI price by delivery month, refinery margins, dollar index, oil volatility (Yahoo Finance's
  unofficial feed, two calls) and hedge-fund positions (CFTC, weekly). Every part is optional: one that fails is None plus an error line.
- series_since(): every finished 15-minute bar and hourly Binance positioning reading after a given time.
"""
import datetime as dt
import json
import re
import urllib.parse
import urllib.request

import fetch_data as fd

UTC = dt.timezone.utc
MONTH_CODES = "FGHJKMNQUVXZ"   # January .. December futures month letters
CURVE_MONTHS = 12
STALE = dt.timedelta(days=4)   # a long weekend; older than this means the quote is dead
NEW_YORK = dt.timezone(dt.timedelta(hours=-4))   # daily bars start at New York midnight (04:00 or 05:00 UTC): -4 gives the right date in both
BAR = dt.timedelta(minutes=15)
HOUR = dt.timedelta(hours=1)
MAX_BACK = dt.timedelta(days=14)   # 15-minute bars fit one Binance call (1500) this far back
BARS = (("cl_tm", "xyz:CL", None), ("cl_bn", None, "CLUSDT"), ("bz_tm", "xyz:BRENTOIL", None), ("bz_bn", None, "BZUSDT"))


# ---------------------------------------------------------------- quotes
def wti_expiry(year, month):
    """Last trading day of the WTI contract for a delivery month: 3 business days before the 25th of the month before
    (counted from the last weekday on or before the 25th). Holidays can make it a day or two earlier; curve() copes."""
    y, m = (year - 1, 12) if month == 1 else (year, month - 1)
    d = dt.date(y, m, 25)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    left = 3
    while left:
        d -= dt.timedelta(days=1)
        left -= d.weekday() < 5
    return d


def delivery_codes(today, n):
    """Codes of the next n WTI delivery months still trading: ['F27', 'G27', ...]."""
    y, m, out = today.year, today.month, []
    while len(out) < n:
        if wti_expiry(y, m) >= today:
            out.append(f"{MONTH_CODES[m - 1]}{y % 100:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def yahoo(symbols, span):
    """Daily closes of many symbols in ONE call: {symbol: {New York date: price}}; today's is the latest price."""
    req = urllib.request.Request(f"https://query1.finance.yahoo.com/v8/finance/spark?range={span}&interval=1d&symbols="
                                 + urllib.parse.quote(",".join(symbols), safe=","), headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8"))
    return {sym: {dt.datetime.fromtimestamp(t, NEW_YORK).date(): float(c)
                  for t, c in zip(x.get("timestamp") or [], x.get("close") or []) if c is not None}
            for sym, x in data.items() if isinstance(x, dict)}


def quotes(now):
    """Every quote in ONE call (many calls get refused): {"CLF27": quote, ".DXY": quote, ".OVX": quote}.
    prev_close is the previous trading day's settlement; as_of is the trading day the last price belongs to."""
    codes = delivery_codes(now.date(), CURVE_MONTHS + 1)   # one spare, in case the first has just expired
    names = {f"CL{c}.NYM": f"CL{c}" for c in codes}
    names.update({f"{r}{c}.NYM": f"{r}{c}" for r in ("RB", "HO") for c in codes[:2]})
    names.update({"DX-Y.NYB": ".DXY", "^OVX": ".OVX"})
    data = yahoo(names, "5d")
    out = {}
    for sym, name in names.items():
        got = quote(name, sorted(data.get(sym, {}).items()), now)
        if got:
            out[name] = got
    return out


def quote(name, days, now):
    """days: [(date, price)] oldest first. None when the newest is too old to show as current."""
    if not days or now.date() - days[-1][0] > STALE:
        return None
    (day, last), prev = days[-1], days[-2][1] if len(days) > 1 else None
    return {"symbol": name, "last": round(last, 4), "as_of": day.isoformat(),
            "prev_close": round(prev, 4) if prev is not None else None,
            "change": round(last - prev, 4) if prev is not None else None,
            "change_pct": round((last / prev - 1) * 100, 2) if prev else None}


def volatility(q, now):
    """Cboe oil volatility index; Cboe's own daily file (closes only) when the quote is missing."""
    if q and ".OVX" in q:
        return q[".OVX"]
    rows = [r.split(",") for r in fd.get("https://cdn.cboe.com/api/global/us_indices/daily_prices/OVX_History.csv").split()[-2:]]
    got = quote(".OVX", [(dt.datetime.strptime(d, "%m/%d/%Y").date(), float(v)) for d, v in rows], now)
    if not got:
        raise ValueError("no fresh volatility reading")
    return got


def need(q, key):
    if key not in q:
        raise ValueError(f"no fresh {key} quote")
    return q[key]


def curve(q):
    pts = []
    for key, x in q.items():
        m = re.fullmatch(rf"CL([{MONTH_CODES}])(\d\d)", key or "")
        if m:
            pts.append({"month": f"20{m[2]}-{MONTH_CODES.index(m[1]) + 1:02d}", **x})
    newest = max((p["as_of"] for p in pts), default=None)   # an expired month stops at an older day: drop it
    pts = sorted((p for p in pts if p["as_of"] == newest), key=lambda p: p["month"])[:CURVE_MONTHS]
    if len(pts) < 2:
        raise ValueError("fewer than 2 delivery months")
    first, by = pts[0], {p["month"]: p for p in pts}

    def spread(i):   # front month minus the month i later; positive = oil now costs more than oil later
        y, m = map(int, first["month"].split("-"))
        b = by.get(f"{y + (m - 1 + i) // 12}-{(m - 1 + i) % 12 + 1:02d}")
        if not b:
            return None
        pa, pb = first["prev_close"], b["prev_close"]
        return {"to_month": b["month"], "value": round(first["last"] - b["last"], 2),
                "prev": round(pa - pb, 2) if None not in (pa, pb) else None}

    return {"points": pts, "spread_1m": spread(1), "spread_5m": spread(5)}


def margins(q, front):
    """US refinery margins in $ a barrel, all legs on the front WTI delivery month (petrol and diesel are quoted per
    gallon, 42 to a barrel). 3-2-1: three barrels of crude make two of petrol and one of diesel."""
    rb, ho = need(q, "RB" + front["symbol"][2:]), need(q, "HO" + front["symbol"][2:])

    def calc(k):
        if None in (rb[k], ho[k], front[k]):
            return {"crack_321": None, "petrol": None, "diesel": None}
        p, d, c = rb[k] * 42, ho[k] * 42, front[k]
        return {"crack_321": round((2 * p + d) / 3 - c, 2), "petrol": round(p - c, 2), "diesel": round(d - c, 2)}

    return {"month": front["month"], "now": calc("last"), "prev": calc("prev_close"), "petrol_gal": rb, "diesel_gal": ho}


def margin_history(px):
    """One year of daily 3-2-1 margins from front-month closes: {avg, low, low_date, high, high_date, month_ago, days}."""
    cl, rb, ho = (px.get(k) or {} for k in ("CL=F", "RB=F", "HO=F"))
    start = max(cl) - dt.timedelta(days=365)
    m = {d: (2 * rb[d] + ho[d]) * 14 - c for d, c in cl.items() if d > start and d in rb and d in ho}
    if len(m) < 200:
        raise ValueError(f"only {len(m)} days")
    low, high, cut = min(m, key=m.get), max(m, key=m.get), max(m) - dt.timedelta(days=30)
    return {"avg": round(sum(m.values()) / len(m), 2), "low": round(m[low], 2), "low_date": low.isoformat(),
            "high": round(m[high], 2), "high_date": high.isoformat(),
            "month_ago": round(m[max(d for d in m if d <= cut)], 2), "days": len(m)}


COT_REPORTS = 157   # 3 years of weekly reports


def cot():
    """Managed money (hedge funds and similar) in NYMEX WTI futures. As of Tuesday, published Friday 3:30 PM New York.
    Returns (the report, all rows oldest first as [(date, long, short)])."""
    q = urllib.parse.urlencode({"cftc_contract_market_code": "067651", "$order": "report_date_as_yyyy_mm_dd DESC", "$limit": COT_REPORTS})
    raw = fd.get_json("https://publicreporting.cftc.gov/resource/72hh-3qpy.json?" + q)[::-1]
    rows = [(dt.date.fromisoformat(r["report_date_as_yyyy_mm_dd"][:10]), int(r["m_money_positions_long_all"]),
             int(r["m_money_positions_short_all"])) for r in raw]

    def read(i):
        d, lo, sh = rows[i]
        return {"report_date": d.isoformat(), "long": lo, "short": sh, "net": lo - sh, "open_interest": int(raw[i]["open_interest_all"])}

    now, prev = read(-1), read(-2) if len(rows) > 1 else None
    out = {**now, "market": raw[-1].get("market_and_exchange_names"), "prev": prev,
           "net_change": now["net"] - prev["net"] if prev else None}
    traders = [raw[-1].get(f"traders_m_money_{k}_all") for k in ("long", "short")]
    if None not in traders:
        out["traders_long"], out["traders_short"] = map(int, traders)
    if len(rows) >= 53:
        year = [(lo - sh, d.isoformat()) for d, lo, sh in rows[-53:]]
        (low, low_d), (high, high_d) = min(year), max(year)
        out["history"] = {"reports": len(year), "low": low, "low_date": low_d, "high": high, "high_date": high_d}
    if len(rows) >= 5:
        out["change_4w"] = {"long": rows[-1][1] - rows[-5][1], "short": rows[-1][2] - rows[-5][2]}
    return out, rows


def cot_prices(rows, closes):
    """week_price: average front-month close in the report week (Wednesday to Tuesday). avg_price: OUR ROUGH ESTIMATE of
    what each side paid, not published by anyone: each week's increase is priced at that week's average, decreases come
    off evenly. Other fair assumptions move it by $10 or more."""
    def week(a, b):
        v = [c for d, c in closes.items() if a < d <= b]
        return sum(v) / len(v) if v else None

    avg = {}
    for i, side in ((1, "long"), (2, "short")):
        p = week(rows[0][0] - dt.timedelta(days=7), rows[0][0])
        if p is None:
            raise ValueError("price history does not reach the first report")
        for a, b in zip(rows, rows[1:]):
            w = week(a[0], b[0])
            if b[i] > a[i] and w:
                p = (p * a[i] + w * (b[i] - a[i])) / b[i]
        avg[side] = round(p, 2)
    last = week(rows[-2][0], rows[-1][0])
    return {"week_price": round(last, 2) if last else None, "avg_price": avg}


def context(now=None):
    now = now or dt.datetime.now(UTC)
    out, errors = {}, []

    def part(name, fn):
        try:
            out[name] = fn()
        except Exception as e:  # noqa: BLE001  (context must never stop the wrap)
            out[name] = None
            errors.append(f"{name}: {e}")

    part("quotes", lambda: quotes(now))
    q = out.pop("quotes")
    part("curve", lambda: curve(q or {}))
    if out["curve"]:
        part("margins", lambda: margins(q, out["curve"]["points"][0]))
    else:
        out["margins"] = None
    part("dollar", lambda: need(q or {}, ".DXY"))
    part("volatility", lambda: volatility(q, now))
    part("cot", cot)
    rows = None
    if out["cot"]:
        out["cot"], rows = out["cot"]
    # history behind the two blocks above: one more call, and losing it never loses the blocks themselves
    part("price history", lambda: yahoo(["CL=F", "RB=F", "HO=F"], "5y"))
    px = out.pop("price history")
    if px:
        for name, fn in (("margins", lambda: {"history": margin_history(px)}), ("cot", lambda: cot_prices(rows, px["CL=F"]))):
            if out[name]:
                try:
                    out[name].update(fn())
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{name} history: {e}")
    return out, errors


# ---------------------------------------------------------------- raw series for the history
def _ms(t):
    return int(t.timestamp() * 1000)


def _iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def bars_since(start, now):
    """Finished 15-minute bars opening after start: {"time_utc", "cl_tm": [open, high, low, close, volume], ...}.
    Raises if any market fails, so a gap is never saved: the next run collects the same stretch again."""
    rows = {}
    for name, coin, sym in BARS:
        if coin:
            got = [(b["t"], b["o"], b["h"], b["l"], b["c"], b["v"]) for b in fd.post_json(
                "https://api.hyperliquid.xyz/info", {"type": "candleSnapshot", "req": {
                    "coin": coin, "interval": "15m", "startTime": _ms(start), "endTime": _ms(now)}})]
        else:
            got = [r[:6] for r in fd.get_json(f"https://www.binance.com/fapi/v1/klines?symbol={sym}&interval=15m"
                                              f"&startTime={_ms(start)}&limit=1500")]
        for t, *v in got:
            if _ms(start) < t <= _ms(now - BAR):
                rows.setdefault(t, {})[name] = [float(x) for x in v]
    return [{"time_utc": _iso(t), **{n: rows[t].get(n) for n, _, _ in BARS}} for t in sorted(rows)]


def positioning_since(start, now):
    """Hourly Binance readings after start, only hours every series has finished. Raises if any call fails."""
    rows = {}
    for sym in ("CLUSDT", "BZUSDT"):
        got = {n: {r["timestamp"]: r for r in fd.get_json(
            f"https://www.binance.com/futures/data/{n}?symbol={sym}&period=1h&limit=500")}
            for n in ("topLongShortPositionRatio", "openInterestHist", "takerlongshortRatio")}
        ls, oi, tk = got.values()
        for t in set(ls) & set(oi) & set(tk):
            if _ms(start) < t <= _ms(now - HOUR):
                rows.setdefault(t, {})[sym] = {
                    "long_pct": round(float(ls[t]["longAccount"]) * 100, 2), "long_short_ratio": float(ls[t]["longShortRatio"]),
                    "oi_usd": round(float(oi[t]["sumOpenInterestValue"])), "oi_contracts": round(float(oi[t]["sumOpenInterest"])),
                    "buy_vol": float(tk[t]["buyVol"]), "sell_vol": float(tk[t]["sellVol"])}
    return [{"time_utc": _iso(t), **rows[t]} for t in sorted(rows)]


if __name__ == "__main__":
    data, errs = context()
    print(json.dumps({"context": data, "errors": errs}, ensure_ascii=False, indent=1))
