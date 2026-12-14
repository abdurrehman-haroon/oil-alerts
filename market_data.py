#!/usr/bin/env python3
"""Wider market context for the Daily Wrap, and the raw price / positioning series kept in the history.

  python3 market_data.py          print the context as JSON (a quick check that every source answers)

- context():  WTI price by delivery month, refinery margins, dollar index, oil volatility (CNBC's quote
  page, one call) and hedge-fund positions (CFTC, weekly). Every part is optional: one that fails is None plus an error line.
- series_since(): every finished 15-minute bar and hourly Binance positioning reading after a given time.
"""
import datetime as dt
import json
import re
import urllib.parse

import fetch_data as fd

UTC = dt.timezone.utc
MONTH_CODES = "FGHJKMNQUVXZ"   # January .. December futures month letters
CURVE_MONTHS = 12
STALE = dt.timedelta(hours=96)   # a long weekend; older than this means the quote is dead
BAR = dt.timedelta(minutes=15)
HOUR = dt.timedelta(hours=1)
MAX_BACK = dt.timedelta(days=14)   # 15-minute bars fit one Binance call (1500) this far back
BARS = (("cl_tm", "xyz:CL", None), ("cl_bn", None, "CLUSDT"), ("bz_tm", "xyz:BRENTOIL", None), ("bz_bn", None, "BZUSDT"))


# ---------------------------------------------------------------- CNBC quotes
def quotes(now):
    """Every quote in one call: {symbol: quote}. Futures are keyed by contract (CLF27); prev_close is the last settlement."""
    syms = [f"@CL.{i}" for i in range(1, CURVE_MONTHS + 1)] + ["@RB.1", "@RB.2", "@RB.3", "@HO.1", "@HO.2", "@HO.3", ".DXY", ".OVX"]
    d = fd.get_json("https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol?symbols="
                    + urllib.parse.quote("|".join(syms)) + "&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1&output=json")
    num = lambda x: float(str(x).replace(",", "")) if x not in (None, "") else None
    out = {}
    for q in d["FormattedQuoteResult"]["FormattedQuote"]:
        try:
            last, prev = num(q["last"]), num(q.get("previous_day_closing"))
            t = q["last_time"]
            if len(t) == 10:   # only a date: that day's close (21:00 UTC)
                t += "T21:00:00+0000"
            at = dt.datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", t)).astimezone(UTC)
        except (KeyError, ValueError, TypeError):
            continue
        expired = q.get("expiration_date") and q["expiration_date"] < now.date().isoformat()
        if last is None or expired or now - at > STALE:   # an old price must never be shown as today's
            continue
        key = q["symbol"] if q["symbol"].startswith(".") else q.get("altSymbol")
        out[key] = {"symbol": key, "last": last, "time_utc": at.isoformat(), "prev_close": prev,
                    "change": round(last - prev, 4) if prev is not None else None,
                    "change_pct": round((last / prev - 1) * 100, 2) if prev else None,
                    "volume": num(q.get("volume")), "open_interest": num(q.get("open_interest")),
                    "expires": q.get("expiration_date")}
    return out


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
    pts.sort(key=lambda p: p["month"])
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


def cot():
    """Managed money (hedge funds and similar) in NYMEX WTI futures. As of Tuesday, published Friday 3:30 PM New York."""
    q = urllib.parse.urlencode({"cftc_contract_market_code": "067651", "$order": "report_date_as_yyyy_mm_dd DESC", "$limit": 2})
    rows = fd.get_json("https://publicreporting.cftc.gov/resource/72hh-3qpy.json?" + q)

    def read(r):
        lo, sh = int(r["m_money_positions_long_all"]), int(r["m_money_positions_short_all"])
        return {"report_date": r["report_date_as_yyyy_mm_dd"][:10], "long": lo, "short": sh, "net": lo - sh,
                "open_interest": int(r["open_interest_all"])}

    now, prev = read(rows[0]), read(rows[1]) if len(rows) > 1 else None
    return {**now, "market": rows[0].get("market_and_exchange_names"), "prev": prev,
            "net_change": now["net"] - prev["net"] if prev else None}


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
    if q is None:
        out.update(curve=None, margins=None, dollar=None, volatility=None)
    else:
        part("curve", lambda: curve(q))
        part("margins", lambda: margins(q, (out["curve"] or {"points": [{"symbol": "CL (no curve)"}]})["points"][0]))
        part("dollar", lambda: need(q, ".DXY"))
        part("volatility", lambda: need(q, ".OVX"))
    part("cot", cot)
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
