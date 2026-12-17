#!/usr/bin/env python3
"""
Politician Stock Trade Tracker
==============================
Tracks U.S. House + Senate trades disclosed under the STOCK Act.

Data source (free, no API key):
  Bargo Congress API - https://www.bargo.ai/free-apis/congress/v1
  Derived from official House Clerk Financial Disclosure reports and
  Senate eFD Periodic Transaction Reports. Rolling last ~3 months.
  Keyless fair use: ~30 requests / 100 rows per day per IP.
  Attribution required if you republish: credit Bargo / link back.

Important reality check:
  STOCK Act filings lag the trade by up to 45 days by law.
  This is a disclosure tracker, not a real-time tape.
  Amounts are disclosed ranges ($1,001 - $15,000, etc.), not exact sizes.

No third-party packages needed - Python 3.10+ standard library only.

Usage:
  python3 tracker.py latest                 # newest disclosed trades
  python3 tracker.py latest --limit 20 --chamber senate
  python3 tracker.py ticker NVDA            # all recent trades in NVDA
  python3 tracker.py ticker NVDA --type buy
  python3 tracker.py member --name pelosi   # slug or part of a name
  python3 tracker.py members                # most active members (3 mo)
  python3 tracker.py options --name gottheimer
      # options trades (call/put, strike, expiry) parsed from the
      # member's official House PTR PDFs; needs poppler's pdftotext.
      # The Bargo feed carries stock trades only, and Senate eFD
      # filings are not parsed yet, so this is House members only.
  python3 tracker.py latest --min-amount 50000 --csv trades.csv
  python3 tracker.py watch                  # poll, alert only on NEW trades
  python3 tracker.py watch --tickers NVDA,MSFT --members pelosi,khanna \
                         --interval 3600

Watch mode stores everything it has seen in trades.db (SQLite, next to
this file), so a trade only alerts once. First run seeds the DB silently
unless you pass --alert-on-first-run.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path

API_BASE = "https://www.bargo.ai/free-apis/congress/v1"
DB_PATH = Path(__file__).with_name("trades.db")
USER_AGENT = "politician-stock-tracker/1.0 (personal use)"


# ---------------------------------------------------------------- API ---

def _fetch_json_urllib(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_json_curl(url: str) -> dict:
    """Fallback transport. The data host's CDN intermittently cuts
    Python-urllib transfers mid-body (IncompleteRead at random offsets,
    verified 2026-11-30) while curl transfers complete reliably, so
    api_get falls back to the curl binary when one is installed."""
    import subprocess
    out = subprocess.run(
        ["curl", "-fsS", "--max-time", "30",
         "-H", f"User-Agent: {USER_AGENT}",
         "-H", "Accept: application/json", url],
        capture_output=True, text=True, timeout=40)
    if out.returncode != 0:
        raise RuntimeError(f"curl fallback failed: {out.stderr.strip()}")
    return json.loads(out.stdout)


def api_get(path: str, **params) -> dict:
    params = {k: v for k, v in params.items() if v is not None}
    url = f"{API_BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    last_err = None
    for attempt in range(2):
        try:
            return _fetch_json_urllib(url)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                sys.exit("Rate limited by the free API (keyless: "
                         "~30 req/day). Wait, or get a free Bargo key "
                         "to raise the limit.")
            sys.exit(f"API error {e.code} for {url}: {e.reason}")
        except Exception as e:  # IncompleteRead, URLError, bad JSON, ...
            last_err = e
            time.sleep(0.7 * (attempt + 1))
    # urllib kept failing (see _fetch_json_curl): try curl before dying.
    try:
        return _fetch_json_curl(url)
    except FileNotFoundError:
        pass  # no curl installed; report the urllib error below
    except Exception as e:
        last_err = e
    sys.exit(f"Network error reaching the API after retries: {last_err}")


def fetch_trades(ticker=None, member=None, chamber=None, type_=None,
                 from_date=None, to_date=None, limit=25, page=0) -> list[dict]:
    """Global feed, or a single-ticker feed when ticker is given."""
    if ticker:
        data = api_get(f"/trades/{ticker.upper()}",
                       limit=min(limit, 100), page=page,
                       **{"from": from_date, "to": to_date})
    else:
        data = api_get("/trades", limit=min(limit, 100), page=page,
                       member=member, chamber=chamber, type=type_,
                       **{"from": from_date, "to": to_date})
    trades = data.get("trades", [])
    # Normalize: the feed calls buys "purchase" in some rows, "buy" in others.
    for t in trades:
        if t.get("type") == "purchase":
            t["type"] = "buy"
    # The global endpoint already filters server-side; the ticker endpoint
    # does not take member/type, so apply any extra filters locally.
    if ticker:
        trades = [t for t in trades
                  if (not member or member.lower() in t["member"].lower()
                      or member.lower() == t.get("member_slug", ""))
                  and (not chamber or t.get("chamber") == chamber)
                  and (not type_ or t.get("type") == type_)]
    # Drop exact duplicate rows the upstream feed sometimes repeats.
    seen, unique = set(), []
    for t in trades:
        tid = trade_id(t)
        if tid not in seen:
            seen.add(tid)
            unique.append(t)
    return unique


# -------------------------------------------------------------- storage ---

def trade_id(t: dict) -> str:
    key = "|".join(str(t.get(k, "")) for k in
                   ("member_slug", "ticker", "type", "transaction_date",
                    "disclosure_date", "amount_low", "amount_high"))
    return hashlib.sha256(key.encode()).hexdigest()[:24]


def open_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id TEXT PRIMARY KEY, member TEXT, member_slug TEXT,
            chamber TEXT, state TEXT, ticker TEXT, asset TEXT,
            type TEXT, amount_low INTEGER, amount_high INTEGER,
            amount_range TEXT, transaction_date TEXT,
            disclosure_date TEXT, est_price REAL, perf_pct REAL,
            first_seen TEXT DEFAULT (datetime('now'))
        )""")
    return conn


def store_new(trades: list[dict]) -> list[dict]:
    """Insert trades; return only the ones not already in the DB."""
    conn, new = open_db(), []
    for t in trades:
        tid = trade_id(t)
        cur = conn.execute("INSERT OR IGNORE INTO trades "
                           "(id, member, member_slug, chamber, state, ticker,"
                           " asset, type, amount_low, amount_high,"
                           " amount_range, transaction_date, disclosure_date,"
                           " est_price, perf_pct) "
                           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (tid, t.get("member"), t.get("member_slug"),
                            t.get("chamber"), t.get("state"), t.get("ticker"),
                            t.get("asset"), t.get("type"), t.get("amount_low"),
                            t.get("amount_high"), t.get("amount_range"),
                            t.get("transaction_date"),
                            t.get("disclosure_date"), t.get("est_price"),
                            t.get("perf_pct")))
        if cur.rowcount:
            new.append(t)
    conn.commit(), conn.close()
    return new


# -------------------------------------------------------------- display ---

def lag_days(t: dict) -> str:
    try:
        from datetime import date
        tx = date.fromisoformat(t["transaction_date"])
        dx = date.fromisoformat(t["disclosure_date"])
        return f"{(dx - tx).days}d lag"
    except Exception:
        return ""


def print_trades(trades: list[dict]) -> None:
    if not trades:
        print("No trades matched.")
        return
    for t in trades:
        perf = t.get("perf_pct")
        perf_s = f"  since: {perf:+.1f}%" if isinstance(perf, (int, float)) else ""
        print(f"{t['disclosure_date']}  {t['member']:<24} "
              f"{t.get('chamber',''):<6} {t.get('state',''):<5} "
              f"{t['type'].upper():<4} {t['ticker']:<6} "
              f"{t.get('amount_range',''):<22} "
              f"traded {t['transaction_date']} ({lag_days(t)}){perf_s}")
        if t.get("asset"):
            print(f"{'':>13}{t['asset']}")
    print(f"\n{len(trades)} trade(s). Data: Bargo Congress API "
          f"(official House/Senate STOCK Act filings).")


def write_csv(trades: list[dict], path: str) -> None:
    fields = ["member", "member_slug", "chamber", "state", "ticker", "asset",
              "type", "amount_range", "amount_low", "amount_high",
              "transaction_date", "disclosure_date", "est_price", "perf_pct"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(trades)
    print(f"Wrote {len(trades)} rows to {path}")


def passes(t: dict, min_amount, tickers, members) -> bool:
    if min_amount and (t.get("amount_high") or 0) < min_amount:
        return False
    if tickers and t.get("ticker") not in tickers:
        return False
    if members and not any(m in t["member"].lower()
                            or m == t.get("member_slug", "") for m in members):
        return False
    return True


# -------------------------------------------------------------- commands --

def cmd_latest(args):
    trades = fetch_trades(chamber=args.chamber, type_=args.type,
                          limit=args.limit)
    trades = [t for t in trades if passes(t, args.min_amount, None, None)]
    print_trades(trades)
    if args.csv:
        write_csv(trades, args.csv)
    if args.save:
        store_new(trades)


def cmd_ticker(args):
    trades = fetch_trades(ticker=args.symbol, chamber=args.chamber,
                          type_=args.type, limit=args.limit)
    trades = [t for t in trades if passes(t, args.min_amount, None, None)]
    print(f"Recent congressional trades in {args.symbol.upper()}:\n")
    print_trades(trades)
    if args.csv:
        write_csv(trades, args.csv)


def _word_match(tok: str, word: str) -> bool:
    if tok == word:
        return True
    # A typed short form may be a prefix of a listed word ("ro" for
    # "rohit"), but never the reverse and never substring matching:
    # the bare initial "h" in "Thomas H. Kean Jr" substring-matched
    # the needle "khanna" and pulled in the wrong member, and
    # "johnson" prefix-matched the first name "John" (Boozman).
    return len(tok) >= 2 and word.startswith(tok)


def member_matches(needle: str, m: dict) -> bool:
    """Match a typed name against a members-list entry. The list calls
    him 'Ro Khanna' while users type 'Rohit Khanna' (slug
    rohit-khanna), so compare word by word over name + slug words."""
    words = (m["member"].lower().replace("-", " ").replace(".", " ")
             + " " + m.get("member_slug", "").replace("-", " ")).split()
    toks = needle.lower().replace("-", " ").replace(".", " ").split()
    return bool(toks) and all(
        any(_word_match(tok, w) for w in words) for tok in toks)


def cmd_member(args):
    data = api_get("/members")
    matches = [m for m in data.get("members", [])
               if member_matches(args.name, m)]
    if not matches:
        sys.exit(f"No member matching '{args.name}' in the last ~3 months. "
                 "Try: python3 tracker.py members")
    for m in matches:
        print(f"\n{m['member']} ({m['chamber']}, {m.get('state','')}) - "
              f"{m['trades']} trades, {m['buys']} buys / {m['sells']} sells, "
              f"last trade {m['last_trade']}")
        detail = api_get(f"/members/{m['member_slug']}")
        print_trades(detail.get("trades", [])[: args.limit])


def cmd_members(args):
    data = api_get("/members")
    members = data.get("members", [])[: args.limit]
    print(f"Most active members, last ~3 months:\n")
    for m in members:
        print(f"{m['member']:<26} {m['chamber']:<7} {m.get('state',''):<5} "
              f"{m['trades']:>3} trades  ({m['buys']} buy / {m['sells']} sell)"
              f"  last {m['last_trade']}")
    print("\nData: Bargo Congress API.")


def cmd_watch(args):
    tickers = ({s.strip().upper() for s in args.tickers.split(",")}
               if args.tickers else None)
    members = ({s.strip().lower() for s in args.members.split(",")}
               if args.members else None)
    print(f"Watching every {args.interval}s. Ctrl+C to stop. "
          f"DB: {DB_PATH}")
    first = True
    while True:
        try:
            trades = fetch_trades(limit=100)
            trades = [t for t in trades
                      if passes(t, args.min_amount, tickers, members)]
            new = store_new(trades)
            if new and (not first or args.alert_on_first_run):
                print(f"\n*** {len(new)} NEW trade(s) "
                      f"{time.strftime('%Y-%m-%d %H:%M:%S')} ***")
                print_trades(new)
                # Plug a real notifier here if you want one, e.g.:
                # send an email / webhook / ntfy.sh POST for each new trade.
            elif first:
                print(f"Seeded {len(trades)} existing trades; "
                      "only new disclosures will alert from now on.")
            first = False
            time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nStopped.")
            return


# ------------------------------------------------- House PTR options ---
# The Bargo feed carries stock trades only. Options detail (call or
# put, strike, expiry) exists only in the official filings, so for
# House members we download their Periodic Transaction Report PDFs
# from the House Clerk and parse the [OP] rows. Parsing needs
# poppler's pdftotext (the PDFs use a custom font encoding that the
# standard library cannot decode). Senate eFD reports are not parsed
# yet, so options are House only for now.

HOUSE_FD_BASE = "https://disclosures-clerk.house.gov/public_disc"
PTR_CACHE = Path.home() / ".cache" / "congress-stock-tracker" / "ptr"
INDEX_TTL = timedelta(hours=12)

_TXN_ROW = re.compile(
    r"\b([PS])\s+(\d{2}/\d{2}/\d{4})\s+(\d{2}/\d{2}/\d{4})\s+"
    r"(\$[\d,]+)(?:\s*-\s*(\$[\d,]+))?\s*(-)?\s*$")
_TICKER_ROW = re.compile(r"\(([A-Z]{1,6})\)\s*\[(ST|OP)\]")
_OPT_SPEC = re.compile(
    r"(Call|Put)\s+options?;\s*Strike price \$([\d,]+(?:\.\d+)?);\s*"
    r"Expires (\d{1,2}/\d{1,2}/\d{4})", re.I)
_MONEY = re.compile(r"\$([\d,]+)")


def _fetch_bytes(url: str) -> bytes:
    """Download bytes with the same retry + curl fallback as api_get."""
    last_err = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except Exception as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    try:
        out = subprocess.run(
            ["curl", "-fsS", "-A", USER_AGENT, url],
            capture_output=True, timeout=90, check=True)
        return out.stdout
    except FileNotFoundError:
        pass
    except Exception as e:
        last_err = e
    raise RuntimeError(f"download failed for {url}: {last_err}")


def _house_index(year: int) -> list[dict]:
    """The Clerk's yearly filing index (cached ~12h): one entry per
    filing with member name, filing type and DocID. Type 'P' = PTR."""
    PTR_CACHE.mkdir(parents=True, exist_ok=True)
    xml_path = PTR_CACHE / f"{year}FD.xml"
    fresh = (xml_path.exists()
             and datetime.now() - datetime.fromtimestamp(
                 xml_path.stat().st_mtime) < INDEX_TTL)
    if not fresh:
        raw = _fetch_bytes(f"{HOUSE_FD_BASE}/financial-pdfs/{year}FD.zip")
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            name = next(n for n in z.namelist() if n.endswith(".xml"))
            xml_path.write_bytes(z.read(name))
    root = ET.fromstring(xml_path.read_bytes())
    out = []
    for mem in root.iter("Member"):
        def txt(tag):
            el = mem.find(tag)
            return (el.text or "").strip() if el is not None else ""
        try:
            filed = datetime.strptime(txt("FilingDate"),
                                      "%m/%d/%Y").date().isoformat()
        except ValueError:
            continue
        out.append({"last": txt("Last"), "first": txt("First"),
                    "type": txt("FilingType"), "state": txt("StateDst"),
                    "filed": filed, "docid": txt("DocID")})
    return out


def _split_name(full: str) -> tuple[str, str]:
    toks = [t for t in re.split(r"[\s.]+", full) if t]
    suffixes = {"jr", "sr", "ii", "iii", "iv", "md", "dds", "esq"}
    while toks and toks[-1].lower() in suffixes:
        toks.pop()
    if len(toks) < 2:
        return (toks[0] if toks else ""), ""
    return toks[0], toks[-1]


def _find_ptrs(first: str, last: str, years: list[int]) -> list[dict]:
    ptrs = []
    for year in years:
        try:
            index = _house_index(year)
        except Exception:
            continue
        for e in index:
            if e["type"] != "P":
                continue
            if e["last"].lower() != last.lower():
                continue
            if e["first"] and first and not (
                    e["first"].lower().startswith(first.lower())
                    or first.lower().startswith(e["first"].lower())):
                continue
            e = dict(e, year=year)
            ptrs.append(e)
    ptrs.sort(key=lambda e: e["filed"], reverse=True)
    return ptrs


def _pdf_layout_text(pdf: bytes) -> str:
    exe = shutil.which("pdftotext")
    if not exe:
        raise RuntimeError(
            "pdftotext not found (poppler-utils); it is required to "
            "parse House PTR PDFs for options data")
    proc = subprocess.run([exe, "-layout", "-", "-"], input=pdf,
                          capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("pdftotext failed on a PTR PDF")
    return proc.stdout.decode("utf-8", errors="replace")


def _mdy_to_iso(s: str) -> str:
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"unrecognized date: {s}")


def _fmt_strike(x) -> str:
    if x is None:
        return "n/a"
    return f"${x:,.0f}" if float(x) == int(float(x)) else f"${x:,.2f}"


def parse_ptr_options(text: str, member: str, filed: str,
                      docid: str) -> list[dict]:
    """Pull the [OP] transactions out of one PTR's layout text. Each
    transaction row carries type, dates and the low end of the amount;
    the ticker line and description lines follow in the same block."""
    lines = text.splitlines()
    rows, i = [], 0
    while i < len(lines):
        m = _TXN_ROW.search(lines[i])
        if not m:
            i += 1
            continue
        head = lines[i][:m.start()].strip()
        head = re.sub(r"^(JT|SP|DC)\s+", "", head)
        block = []
        j = i + 1
        while j < len(lines) and not _TXN_ROW.search(lines[j]):
            block.append(lines[j])
            j += 1
        joined = "\n".join(block)
        tm = _TICKER_ROW.search(joined)
        if tm and tm.group(2) == "OP":
            low = int(m.group(4).replace("$", "").replace(",", ""))
            high = None
            if m.group(5):  # full range on the transaction line itself
                high = int(m.group(5).replace("$", "").replace(",", ""))
            elif m.group(6):  # amount wrapped: high end sits in the block
                hm = _MONEY.search(joined)
                if hm:
                    high = int(hm.group(1).replace(",", ""))
            spec = _OPT_SPEC.search(joined)
            otype = strike = expiry = None
            if spec:
                otype = spec.group(1).lower()
                strike = float(spec.group(2).replace(",", ""))
                expiry = _mdy_to_iso(spec.group(3))
            else:  # looser fallback for differently worded filings
                cm = re.search(r"\b(call|put)\b", joined, re.I)
                sm = re.search(r"strike[^$\d]*\$?\s*([\d,]+(?:\.\d+)?)",
                               joined, re.I)
                em = re.search(r"expir\w*[^0-9]*(\d{1,2}/\d{1,2}/\d{2,4})",
                               joined, re.I)
                if cm:
                    otype = cm.group(1).lower()
                if sm:
                    strike = float(sm.group(1).replace(",", ""))
                if em:
                    expiry = _mdy_to_iso(em.group(1))
            asset_tail = joined[:tm.start()].strip().splitlines()
            asset = (head + " " + (asset_tail[-1].strip()
                     if asset_tail else "")).strip()
            rows.append({
                "member": member, "ticker": tm.group(1), "asset": asset,
                "type": "buy" if m.group(1) == "P" else "sale",
                "amount_low": low, "amount_high": high,
                "amount_range": (f"${low:,} - ${high:,}" if high
                                 else f"${low:,}"),
                "transaction_date": _mdy_to_iso(m.group(2)),
                "disclosure_date": filed,
                "option_type": otype, "strike": strike,
                "expiry": expiry, "filing_id": docid,
                "source": "house_ptr"})
        i = j
    return rows


def fetch_options(name: str, max_filings: int = 6):
    """Resolve a member and return (member_entry, options, note).
    note is 'senate' when the member is a senator (not covered yet)
    or an error string; options are newest transaction first."""
    data = api_get("/members")
    matches = [m for m in data.get("members", [])
               if member_matches(name, m)]
    if not matches:
        return None, [], f"No member matching '{name}'"
    m = matches[0]
    if m.get("chamber") == "senate":
        return m, [], "senate"
    first, last = _split_name(m["member"])
    today = date.today()
    ptrs = _find_ptrs(first, last, [today.year, today.year - 1])
    options = []
    for ptr in ptrs[:max_filings]:
        # Bump the version suffix when the parser changes, so stale
        # cached parses are not reused.
        cache = PTR_CACHE / f"{ptr['docid']}.v2.json"
        if cache.exists():
            rows = json.loads(cache.read_text())
        else:
            pdf = _fetch_bytes(
                f"{HOUSE_FD_BASE}/ptr-pdfs/{ptr['year']}/{ptr['docid']}.pdf")
            rows = parse_ptr_options(_pdf_layout_text(pdf), m["member"],
                                     ptr["filed"], ptr["docid"])
            cache.write_text(json.dumps(rows))
        options.extend(rows)
    options.sort(key=lambda o: (o["transaction_date"],
                                o["disclosure_date"]), reverse=True)
    return m, options, None


def print_options(options: list[dict]) -> None:
    if not options:
        print("No options trades found in the recent PTR filings.")
        return
    for o in options:
        print(f"{o['disclosure_date']}  {o['member']:<24} "
              f"{o['type'].upper():<4} {o['ticker']:<6} "
              f"{(o.get('option_type') or '?').upper():<4} "
              f"{_fmt_strike(o.get('strike')):>8} "
              f"exp {o.get('expiry') or 'n/a'}  "
              f"{o.get('amount_range',''):<22} "
              f"traded {o['transaction_date']} ({lag_days(o)})")
    print(f"\n{len(options)} options trade(s). Data: House Clerk PTR "
          f"filings (official). Options are not in the Bargo feed.")


def cmd_options(args):
    try:
        m, options, note = fetch_options(args.name,
                                         max_filings=args.filings)
    except RuntimeError as e:
        sys.exit(str(e))
    if m is None:
        sys.exit(f"{note}. Try: python3 tracker.py members")
    print(f"\n{m['member']} ({m['chamber']}, {m.get('state','')}) - "
          f"options trades from House PTR filings")
    if note == "senate":
        print("Options detail is parsed from House PTR PDFs; Senate "
              "eFD filings are not covered yet.")
        return
    print_options(options[: args.limit])


# ------------------------------------------------------------------ CLI ---

def main():
    p = argparse.ArgumentParser(description="Track politicians' disclosed "
                                            "stock trades (STOCK Act).")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--limit", type=int, default=25)
        sp.add_argument("--chamber", choices=["house", "senate"])
        sp.add_argument("--type", choices=["buy", "sale"], dest="type")
        sp.add_argument("--min-amount", type=int,
                        help="Only trades whose range tops out >= this $")
        sp.add_argument("--csv", help="Also write results to this CSV file")

    sp = sub.add_parser("latest", help="Newest disclosed trades")
    common(sp)
    sp.add_argument("--save", action="store_true",
                    help="Also store results in trades.db")
    sp.set_defaults(fn=cmd_latest)

    sp = sub.add_parser("ticker", help="Trades in one stock")
    sp.add_argument("symbol", help="e.g. NVDA")
    common(sp)
    sp.set_defaults(fn=cmd_ticker)

    sp = sub.add_parser("member", help="One politician's recent trades")
    sp.add_argument("--name", required=True,
                    help="Name fragment or slug, e.g. pelosi")
    sp.add_argument("--limit", type=int, default=10)
    sp.set_defaults(fn=cmd_member)

    sp = sub.add_parser("members", help="Most active members")
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(fn=cmd_members)

    sp = sub.add_parser("options", help="A House member's options trades "
                                        "(call/put, strike, expiry) from "
                                        "their official PTR filings")
    sp.add_argument("--name", required=True,
                    help="Name fragment or slug, e.g. gottheimer")
    sp.add_argument("--limit", type=int, default=25)
    sp.add_argument("--filings", type=int, default=6,
                    help="How many recent PTR filings to parse")
    sp.set_defaults(fn=cmd_options)

    sp = sub.add_parser("watch", help="Poll and alert on new disclosures")
    sp.add_argument("--tickers", help="Comma list, e.g. NVDA,MSFT")
    sp.add_argument("--members", help="Comma list of names/slugs")
    sp.add_argument("--min-amount", type=int)
    sp.add_argument("--interval", type=int, default=3600,
                    help="Seconds between polls (default 3600; mind the "
                         "free API's ~30 requests/day keyless limit)")
    sp.add_argument("--alert-on-first-run", action="store_true")
    sp.set_defaults(fn=cmd_watch)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
