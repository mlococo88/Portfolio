#!/usr/bin/env python3
"""
Ledger nightly report — runs on a GitHub Actions schedule at 8 PM Eastern.

Reads the portfolio from the private Gist, fetches today's closes and any
after-hours prices from Alpaca, and pushes a written summary to your phone
through ntfy. If ANTHROPIC_API_KEY is set, the summary is written by Claude
from the day's facts; otherwise it is assembled from a template.

Mutual funds are priced from navs.json (see navs.py), refreshed at the start of each run.

Required secrets:  GIST_TOKEN, GIST_ID, ALPACA_KEY, ALPACA_SECRET, NTFY_TOPIC
Optional secrets:  ANTHROPIC_API_KEY
Optional vars:     CLAUDE_MODEL (default claude-sonnet-5), NTFY_SERVER
"""
import json, os, re, sys, urllib.request, urllib.error
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import navs

ET = ZoneInfo("America/New_York")
GH = "https://api.github.com"
HOLIDAYS = {"2026-01-01","2026-01-19","2026-02-16","2026-04-03","2026-05-25","2026-06-19","2026-07-03","2026-09-07","2026-11-26","2026-12-25",
            "2027-01-01","2027-01-18","2027-02-15","2027-03-26","2027-05-31","2027-06-18","2027-07-05","2027-09-06","2027-11-25","2027-12-24"}


def env(name, default=None):
    v = os.environ.get(name, default)
    if v is None or v == "":
        sys.exit(f"missing environment variable {name}")
    return v


def http(url, headers=None, data=None, method=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def money(n): return ("-" if n < 0 else "") + "${:,.2f}".format(abs(n))
def money0(n): return ("-" if n < 0 else "") + "${:,.0f}".format(abs(n))
def signed(n): return ("+" if n >= 0 else "-") + "${:,.2f}".format(abs(n))
def pct(n): return ("+" if n >= 0 else "-") + "{:.2f}%".format(abs(n))


now = datetime.now(ET)
force = os.environ.get("FORCE") == "1"
# GitHub often runs the schedule late, sometimes past midnight. Report on the most
# recent trading day whose evening has passed: today if it is 8 PM or later, else
# yesterday if it is before 4 AM (an overnight late run), else nothing.
if now.hour >= 20:
    rday = now
elif now.hour < 4:
    rday = now - timedelta(days=1)
elif force:
    rday = now
else:
    print(f"{now:%H:%M} ET — before the 8 PM reporting window"); sys.exit(0)
today = rday.strftime("%Y-%m-%d")
if not force and (rday.weekday() >= 5 or today in HOLIDAYS):
    print(f"market was closed on {today}; no report"); sys.exit(0)

# ---------------------------------------------------------------- gist
tok = env("GIST_TOKEN"); gid = env("GIST_ID")
gh_headers = {"Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json"}
gist = json.loads(http(f"{GH}/gists/{gid}", gh_headers))
f = gist["files"].get("ledger.json") or sys.exit("Gist has no ledger.json")
S = json.loads(f["content"] if not f.get("truncated") else http(f["raw_url"], gh_headers).decode())
# mutual-fund NAVs (Alpaca has none); refreshed on every run, even after the report went out
try:
    import navs as navmod
    NAV = navmod.run(gist, tok, gid) or {}
except (Exception, SystemExit) as e:
    print("fund prices skipped:", e); NAV = {}
if not force and S.get("lastReport") == today:
    print("report already sent today"); sys.exit(0)
holdings = S.get("holdings", []); cash = float(S.get("cash", 0)); log = sorted(S.get("log", []), key=lambda p: p["d"])
if not holdings:
    print("no holdings"); sys.exit(0)

# ---------------------------------------------------------------- prices
a_headers = {"APCA-API-KEY-ID": env("ALPACA_KEY"), "APCA-API-SECRET-KEY": env("ALPACA_SECRET")}
syms = ",".join(h["t"] for h in holdings if h["t"] not in NAV and not re.fullmatch(r"[A-Z]{4}X", h["t"]))


# Trade conditions that don't reflect the current market: average-price, prior-reference-price, out-of-sequence,
# derivatively priced, contingent, cash/next-day/seller trades and official open/close reprints.
ODD_PRINTS = set("WBCNRPZU479HMQVG")


def in_sessions(iso):
    """True for a time inside a trading day's 4 AM - 8 PM ET sessions. Overnight and weekend trades are thin
    off-exchange prints (e.g. MSFT at $445 at 1 AM after a $521.91 close) and not a usable price."""
    t = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ET)
    return t.weekday() < 5 and t.strftime("%Y-%m-%d") not in HOLIDAYS and 240 <= t.hour * 60 + t.minute < 1200


def last_price(snap):
    """Latest trade as {"p", "t"}; the last minute bar (regular trades only) when that trade is a special print,
    more than 3% away from it, or from outside the sessions; else the daily close."""
    snap = snap or {}
    lt, mb = snap.get("latestTrade"), snap.get("minuteBar")
    if not lt: return None
    mb = mb if mb and mb.get("c") and in_sessions(mb["t"]) else None
    if in_sessions(lt["t"]) and not (mb and (set(lt.get("c") or []) & ODD_PRINTS or abs(lt["p"] - mb["c"]) / mb["c"] > 0.03)):
        return {"p": lt["p"], "t": lt["t"]}
    if mb: return {"p": mb["c"], "t": mb["t"]}
    b = snap.get("dailyBar") or snap.get("prevDailyBar")
    return {"p": b["c"], "t": b["t"]} if b else None


def snapshots(feed):
    if not syms: return {}
    try:
        return json.loads(http(f"https://data.alpaca.markets/v2/stocks/snapshots?symbols={syms}&feed={feed}", a_headers))
    except urllib.error.HTTPError as e:
        print(f"alpaca {feed}: HTTP {e.code}"); return {}


sip = snapshots("delayed_sip"); iex = snapshots("iex")


def et_date(iso): return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ET).strftime("%Y-%m-%d")


rows = []
for h in holdings:
    s = h["t"]; sh = sum(l["q"] for l in h["lots"]); cb = sum(l["q"] * l["p"] for l in h["lots"])
    x = sip.get(s) or iex.get(s) or {}
    db, pdb = x.get("dailyBar"), x.get("prevDailyBar")
    if db and et_date(db["t"]) == today:
        close, prev = db["c"], (pdb["c"] if pdb else db["o"])
    elif db:
        close, prev = db["c"], (pdb["c"] if pdb else db["c"])
    elif s in NAV:   # mutual fund: its latest NAV and that NAV's own change, listed apart from the stocks
        n = NAV[s]; close = n["c"]; prev = n.get("pc") or close
    else:
        continue
    # after-hours: freshest trade after 4 PM from either feed
    ah = None
    for src in (sip.get(s), iex.get(s)):
        lt = last_price(src)
        if not lt: continue
        t = datetime.fromisoformat(lt["t"].replace("Z", "+00:00")).astimezone(ET)
        if t.strftime("%Y-%m-%d") == today and t.hour * 60 + t.minute > 960 and (ah is None or t > ah["t"]):
            ah = {"p": lt["p"], "t": t}
    rows.append({"t": s, "name": h.get("name") or s, "sh": sh, "basis": cb, "close": close, "prev": prev,
                 "chg": close - prev, "pct": (close - prev) / prev * 100 if prev else 0,
                 "value": close * sh, "day": (close - prev) * sh, "gain": close * sh - cb,
                 "ah": ah["p"] if ah else None, "ah_pct": (ah["p"] - close) / close * 100 if ah else None,
                 "ah_when": ah["t"].strftime("%-I:%M %p") if ah else None,
                 "bought_today": [l for l in h["lots"] if l.get("d") == today],
                 "fund": (datetime.strptime(NAV[s]["d"], "%Y-%m-%d").strftime("%a %-m/%-d") + " close") if not db and s in NAV else None})

rows.sort(key=lambda r: r["fund"] is not None)   # stocks first, then funds
# the day change is stocks only, as in the app; funds have their own once-a-day change
inv = sum(r["value"] for r in rows); cost = sum(r["basis"] for r in rows); day = sum(r["day"] for r in rows if not r["fund"])
total = inv + cash; prev_total = total - day
put = navs.money_in(S); gain = inv - cost if put is None else total - put; put = cost if put is None else put
ah_total = sum((r["ah"] if r["ah"] else r["close"]) * r["sh"] for r in rows) + cash

# week / month to date from the app's own value log
def value_on_or_before(d):
    pts = [p for p in log if p["d"] <= d]
    return pts[-1]["v"] if pts else None


wk_start = (rday - timedelta(days=rday.weekday() + 1)).strftime("%Y-%m-%d")   # last Sunday
v_wk = value_on_or_before(wk_start); v_mo = value_on_or_before((rday.replace(day=1) - timedelta(days=1)).strftime("%Y-%m-%d"))

fired_today = [a for a in S.get("alerts", []) if (a.get("firedD") == today) or (a.get("last", "").startswith(rday.strftime("%b %-d,")))]
sold_today = [x for x in S.get("sold", []) if x.get("d") == today]

facts = {
    "date": rday.strftime("%A, %B %-d"),
    "account_total": money(total), "day_change": signed(day), "day_pct": pct(day / prev_total * 100 if prev_total else 0),
    "total_gain": signed(gain), "total_gain_pct": pct(gain / put * 100 if put > 0 else 0), "cash": money(cash),
    "week_to_date": signed(total - v_wk) if v_wk else None, "month_to_date": signed(total - v_mo) if v_mo else None,
    "holdings": [{"symbol": r["t"], "name": r["name"], "close": money(r["close"]), "day_change": signed(r["chg"]) + " (" + pct(r["pct"]) + ")",
                  "position_day_change": signed(r["day"]), "position_value": money(r["value"]), "weight": f"{r['value'] / total * 100:.0f}%",
                  "total_gain": signed(r["gain"]), **({"fund_price_for": r["fund"]} if r["fund"] else {}),
                  "after_hours": (money(r["ah"]) + " (" + pct(r["ah_pct"]) + ") as of " + r["ah_when"]) if r["ah"] else "no after-hours trades reported",
                  "bought_today": [f"{l['q']:.3f} shares at {money(l['p'])}" for l in r["bought_today"]]} for r in rows],
    "after_hours_account": money(ah_total) if any(r["ah"] for r in rows) else None,
    "sold_today": [f"{x['q']:.3f} {x['t']} at {money(x['p'])}, realized {signed(x['gain'])}" for x in sold_today],
    "alerts_fired_today": [f"{a.get('s', 'Account')} {a['t']} {a['v']}" for a in fired_today],
}

# ---------------------------------------------------------------- narrative
def template(F):
    funds = any(r["fund"] for r in rows)
    L = [f"Close  {F['account_total']}   {'stocks ' if funds else ''}{F['day_change']} ({F['day_pct']})"]
    if F["after_hours_account"]:
        L.append(f"After hours  {F['after_hours_account']}")
    L.append("")
    for r in rows:
        if r["fund"] and r is next(x for x in rows if x["fund"]):
            L.append("Funds (price once a day)")
        line = f"{r['t']:<5} {money(r['close'])}  {pct(r['pct'])}  {signed(r['day'])}"
        if r["fund"]:
            line += f"  {r['fund']}"
        if r["ah"]:
            line += f"\n      after hrs {money(r['ah'])} ({pct(r['ah_pct'])})"
        L.append(line)
    buys = [f"{r['t']} {l}" for r in rows for l in F['holdings'][rows.index(r)]['bought_today']]
    if buys or F["sold_today"] or F["alerts_fired_today"]:
        L.append("")
        for x in buys: L.append("Bought  " + x)
        for x in F["sold_today"]: L.append("Sold  " + x)
        if F["alerts_fired_today"]: L.append(f"Alerts fired  {len(F['alerts_fired_today'])}")
    L.append("")
    if F["week_to_date"]: L.append(f"Week   {F['week_to_date']}")
    if F["month_to_date"]: L.append(f"Month  {F['month_to_date']}")
    L.append(f"Total gain  {F['total_gain']} ({F['total_gain_pct']})")
    L.append(f"Cash  {F['cash']}")
    return "\n".join(L)


def claude_narrative(F):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key: return None
    model = os.environ.get("CLAUDE_MODEL") or "claude-sonnet-5"
    prompt = ("You write the end-of-day phone notification for the owner of a small personal stock portfolio. "
              "Using only the facts below, produce PLAIN TEXT (no markdown, no bullets, no emojis) laid out as short lines, in this order:\n"
              "1. One line: what the account did today (closing total, dollar and percent change).\n"
              "2. One line per holding: symbol, close, day change, what it did to the position; add after-hours if any traded.\n"
              "   Holdings with fund_price_for are mutual funds, priced once a day: list them after the stocks under a 'Funds' line, "
              "naming the close their price is for (fund_price_for). The account day change covers stocks only; when there are funds, call it the stocks' change.\n"
              "3. If anything was bought or sold, one line each.\n"
              "4. One line: where the week and month stand, and total gain.\n"
              "5. One closing sentence that names what drove the day, in a calm matter-of-fact voice.\n"
              "Keep every line under 70 characters if possible. Put a blank line between sections. "
              "No advice, predictions, or commentary on what they should do. Use the figures exactly as given.\n\nFACTS:\n" + json.dumps(F, indent=1))
    body = json.dumps({"model": model, "max_tokens": 500, "messages": [{"role": "user", "content": prompt}]}).encode()
    try:
        r = json.loads(http("https://api.anthropic.com/v1/messages", {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}, body, "POST"))
        text = "".join(b.get("text", "") for b in r.get("content", []) if b.get("type") == "text").strip()
        return text or None
    except Exception as e:
        print("claude narrative failed, using template:", e); return None


text = claude_narrative(facts) or template(facts)
print(text)

# ---------------------------------------------------------------- push
topic = env("NTFY_TOPIC"); server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
title = f"Ledger · {facts['account_total']} ({facts['day_pct']})"
http(f"{server}/{topic}", {"Title": title, "Priority": "default", "Tags": "moneybag", "Markdown": "no"}, text.encode("utf-8"), "POST")
print("sent")
if not force:  # remember so a second (late) scheduled run doesn't repeat it
    S["lastReport"] = today
    body = json.dumps({"files": {"ledger.json": {"content": json.dumps(S, indent=1)}}}).encode()
    try:
        http(f"{GH}/gists/{gid}", {**gh_headers, "Content-Type": "application/json"}, body, "PATCH")
    except Exception as e:
        print("could not record lastReport:", e)
