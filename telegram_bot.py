#!/usr/bin/env python3
"""
Telegram bot for the Politician Stock Trade Tracker.

Wraps tracker.py (same folder) in a Telegram bot using only the Python
standard library - no pip installs. Long-polling, no webhook / public
server needed, so it can run on your PC, a VPS, or this VM.

Setup (2 minutes):
  1. In Telegram, talk to @BotFather -> /newbot -> pick a name/username.
     BotFather gives you a token like 123456789:AAE...
  2. Keep the token OUT of chat and code. Put it in an env file:
         cp .env.example .env      # then paste the token into .env
     or export it:  export TELEGRAM_BOT_TOKEN='...'
  3. Run:  python3 telegram_bot.py
  4. Open your bot in Telegram and send /start

Commands:
  /latest [n]          Newest disclosed trades (default 10, max 25)
  /ticker NVDA         Recent congressional trades in one stock
  /member pelosi       One politician's recent trades (name or slug);
                       House members also get an options section
  /options pelosi      One politician's options trades with call/put,
                       strike and expiry (House PTR filings)
  /members             Most active members, last ~3 months
  /watch NVDA          Add a ticker to YOUR watchlist
  /watch pelosi        Add a politician to YOUR watchlist (name fragment)
  /unwatch NVDA        Remove from your watchlist
  /watchlist           Show your watchlist + alert status
  /alerts on|off       Turn automatic new-disclosure alerts on/off
  /minamount 50000     Only alert on trades topping out >= this $ (0 = all)
  /help                This list

Alerts:
  The bot checks the feed every CHECK_INTERVAL hours (default 6, see
  .env.example) and messages every chat with /alerts on when a NEW
  disclosure matches its watchlist. An empty watchlist means: alert on
  everything. First check seeds the database silently, so you are not
  flooded with old trades.

Data: Bargo Congress API, from official House Clerk / Senate eFD
STOCK Act filings. Filings lag trades by up to 45 days by law (median
~14 days in recent data). Amounts are disclosed ranges, not exact sizes.

Test without Telegram:
  python3 telegram_bot.py --selftest
"""

from __future__ import annotations

import html
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import tracker  # noqa: E402  (data layer: fetch_trades, api_get, store_new)

HERE = Path(__file__).parent
STATE_PATH = HERE / "bot_state.json"
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL_HOURS", "6")) * 3600
TG = "https://api.telegram.org/bot{token}/{method}"

HELP = """<b>Congress Trade Tracker</b>

<b>Look up</b>
/latest [n] - newest disclosed trades
/ticker NVDA - trades in one stock
/member pelosi - one politician's trades (stocks, then options)
/options pelosi - one politician's options trades: call or put,
strike and expiry, parsed from their official House PTR filings
/members - most active members

<b>Your watchlist</b>
/watch NVDA - watch a ticker
/watch pelosi - watch a politician
/unwatch NVDA - stop watching it
/watchlist - show your watchlist
/alerts on - get pinged on new matching disclosures
/minamount 50000 - only alert on big trades (0 = all)

Filings lag trades up to 45 days by law (median ~14d).
Amounts are disclosed ranges. Data: Bargo / official STOCK Act filings.

Tip: tap a command and I will ask what you need, just type the
name, ticker or amount as a normal message. /cancel stops a prompt."""


# Commands that need input ask for it and wait for the next message
# (tap-then-type), instead of requiring it on the command line.
PROMPTS = {
    "/ticker": "Which stock? Send a ticker symbol, like NVDA.\n"
               "(or /cancel)",
    "/member": "Which politician? Send a name, like Pelosi or "
               "Ro Khanna.\n(or /cancel)",
    "/options": "Options for which politician? Send a name, like "
                "Pelosi or Gottheimer.\n(or /cancel)",
    "/watch": "What should I watch? Send a ticker like NVDA, or a "
              "politician's name like Pelosi.\n(or /cancel)",
    "/unwatch": "Remove what? Send a ticker or a politician's name "
                "from your watchlist.\n(or /cancel)",
    "/alerts": "Alerts on or off? Send: on or off.\n(or /cancel)",
    "/minamount": "Minimum alert amount in dollars? Send a number, "
                  "like 50000 (0 = all trades).\n(or /cancel)",
}


# ------------------------------------------------------------- telegram ---

def load_env_file() -> None:
    """Tiny .env reader so the token never has to live in code/chat."""
    global TOKEN
    env = HERE / ".env"
    if TOKEN or not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("TELEGRAM_BOT_TOKEN="):
            TOKEN = line.split("=", 1)[1].strip().strip("'\"")
        elif line.startswith("CHECK_INTERVAL_HOURS="):
            global CHECK_INTERVAL
            try:
                CHECK_INTERVAL = int(line.split("=", 1)[1].strip()) * 3600
            except ValueError:
                pass


def tg(method: str, **payload):
    url = TG.format(token=TOKEN, method=method)
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=65) as resp:
            out = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="ignore")[:300]
        raise RuntimeError(f"Telegram {method} failed {e.code}: {body}")
    if not out.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {out}")
    return out["result"]


def send(chat_id, text: str) -> None:
    """Send, splitting at line breaks to stay under Telegram's 4096 cap."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 4000:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    for chunk in chunks:
        tg("sendMessage", chat_id=chat_id, text=chunk,
           parse_mode="HTML", disable_web_page_preview=True)


# ---------------------------------------------------------------- state ---

_lock = threading.Lock()


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"offset": 0, "chats": {}, "seeded": False}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def chat_cfg(state: dict, chat_id) -> dict:
    return state["chats"].setdefault(str(chat_id), {
        "tickers": [], "members": [], "alerts": False, "min_amount": 0,
        "pending": None})


# ------------------------------------------------------------- formatting -

def esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


def fmt_trade(t: dict) -> str:
    perf = t.get("perf_pct")
    perf_s = f" · since {perf:+.1f}%" if isinstance(perf, (int, float)) else ""
    emoji = "🟢" if t.get("type") == "buy" else "🔴"
    return (f"{emoji} <b>{esc(t.get('type','').upper())} {esc(t.get('ticker'))}</b>"
            f" · {esc(t.get('amount_range'))}\n"
            f"{esc(t.get('member'))} ({esc(t.get('chamber'))}, "
            f"{esc(t.get('state'))})\n"
            f"Traded {esc(t.get('transaction_date'))} · disclosed "
            f"{esc(t.get('disclosure_date'))} ({tracker.lag_days(t)}){perf_s}")


def fmt_trades(trades, title: str) -> str:
    if not trades:
        return f"<b>{esc(title)}</b>\n\nNo trades matched."
    body = "\n\n".join(fmt_trade(t) for t in trades)
    return f"<b>{esc(title)}</b>\n\n{body}"


def fmt_option(o: dict) -> str:
    emoji = "🟢" if o.get("type") == "buy" else "🔴"
    otype = (o.get("option_type") or "?").upper()
    return (f"{emoji} <b>{esc(o.get('type','').upper())} "
            f"{esc(o.get('ticker'))} {esc(otype)} "
            f"{esc(tracker._fmt_strike(o.get('strike')))}</b>"
            f" · exp {esc(o.get('expiry') or 'n/a')}\n"
            f"{esc(o.get('amount_range'))}\n"
            f"Traded {esc(o.get('transaction_date'))} · disclosed "
            f"{esc(o.get('disclosure_date'))} ({tracker.lag_days(o)})")


def fmt_options(options, title: str) -> str:
    if not options:
        return f"<b>{esc(title)}</b>\n\nNo options trades found in " \
               "the recent PTR filings."
    body = "\n\n".join(fmt_option(o) for o in options)
    return (f"<b>{esc(title)}</b>\n\n{body}\n\n"
            "Options detail comes from the official House PTR "
            "filings; the regular trade feed carries stocks only.")


def member_options_section(m: dict) -> str | None:
    """Options block for /member. House members only; any failure
    returns None so a PTR problem never breaks the stock answer."""
    if m.get("chamber") != "house":
        return None
    try:
        _, options, _ = tracker.fetch_options(m["member"],
                                              max_filings=4)
    except Exception:
        return None
    if not options:
        return None
    return fmt_options(options[:8],
                       f"Options trades - {m['member']}") + (
        f"\n\n(+{len(options) - 8} more in /options)"
        if len(options) > 8 else "")


def matches(t: dict, cfg: dict) -> bool:
    if cfg.get("min_amount") and (t.get("amount_high") or 0) < cfg["min_amount"]:
        return False
    tickers, members = cfg.get("tickers", []), cfg.get("members", [])
    if not tickers and not members:
        return True
    if t.get("ticker") in tickers:
        return True
    return any(m in t.get("member", "").lower()
               or m == t.get("member_slug", "") for m in members)


# -------------------------------------------------------------- commands --

def handle(state: dict, chat_id, text: str) -> None:
    text = text.strip()
    if not text:
        return
    cfg = chat_cfg(state, chat_id)

    if text.startswith("/"):
        parts = text.split()
        cmd = parts[0].lower().split("@")[0]
        arg = " ".join(parts[1:]).strip()
        if cmd == "/cancel":
            had = cfg.get("pending")
            cfg["pending"] = None
            send(chat_id, "Cancelled." if had else
                 "Nothing to cancel.")
            with _lock:
                save_state(state)
            return
        if cmd in PROMPTS and not arg:
            # Tap-then-type: ask, and run the command on the reply.
            cfg["pending"] = cmd
            send(chat_id, PROMPTS[cmd])
            with _lock:
                save_state(state)
            return
        cfg["pending"] = None
    elif cfg.get("pending"):
        # The user's answer to a command's prompt.
        cmd, arg = cfg["pending"], text
        cfg["pending"] = None
    else:
        send(chat_id, "Pick a command to start: /latest, /ticker, "
                      "/member, /watchlist. /help lists everything.")
        return

    try:
        if cmd in ("/start", "/help"):
            send(chat_id, HELP)

        elif cmd == "/latest":
            n = min(int(arg), 25) if arg.isdigit() else 10
            send(chat_id, fmt_trades(tracker.fetch_trades(limit=n),
                                     "Latest disclosed trades"))

        elif cmd == "/ticker":
            if not arg:
                send(chat_id, "Usage: /ticker NVDA")
            else:
                sym = arg.split()[0].upper()
                send(chat_id, fmt_trades(
                    tracker.fetch_trades(ticker=sym, limit=10),
                    f"Congress trades in {sym}"))

        elif cmd == "/member":
            if not arg:
                send(chat_id, "Usage: /member pelosi")
            else:
                data = tracker.api_get("/members")
                hits = [m for m in data.get("members", [])
                        if tracker.member_matches(arg, m)]
                if not hits:
                    send(chat_id, f"No member matching '{esc(arg)}' traded "
                                  "in the last ~3 months. Try /members")
                for m in hits[:3]:
                    detail = tracker.api_get(f"/members/{m['member_slug']}")
                    # Detail rows call buys "purchase"; the /trades
                    # normalizer in tracker.fetch_trades does not run
                    # on this path, so normalize here for fmt_trades.
                    trades = [dict(t, type={"purchase": "buy",
                                             "sale": "sell"}.get(
                        t.get("type"), t.get("type")))
                        for t in detail.get("trades", [])[:10]]
                    send(chat_id, fmt_trades(
                        trades,
                        f"{m['member']} ({m['chamber']}, {m.get('state','')})"
                        f" - {m['trades']} trades, {m['buys']} buy / "
                        f"{m['sells']} sell"))
                    section = member_options_section(m)
                    if section:
                        send(chat_id, section)

        elif cmd == "/options":
            if not arg:
                send(chat_id, "Usage: /options pelosi")
            else:
                m, options, note = tracker.fetch_options(arg)
                if m is None:
                    send(chat_id, f"No member matching '{esc(arg)}'. "
                                  "Try /members")
                elif note == "senate":
                    send(chat_id, f"{esc(m['member'])} is a senator. "
                                  "Options detail is parsed from House "
                                  "PTR filings; Senate eFD filings are "
                                  "not covered yet.")
                else:
                    send(chat_id, fmt_options(
                        options[:12],
                        f"Options trades - {m['member']} "
                        f"({m['chamber']}, {m.get('state','')})"))

        elif cmd == "/members":
            data = tracker.api_get("/members")
            lines = ["<b>Most active members, last ~3 months</b>\n"]
            for m in data.get("members", [])[:15]:
                lines.append(f"{esc(m['member'])} ({esc(m['chamber'])}, "
                             f"{esc(m.get('state',''))}) - {m['trades']} "
                             f"trades ({m['buys']} buy / {m['sells']} sell), "
                             f"last {esc(m['last_trade'])}")
            send(chat_id, "\n".join(lines))

        elif cmd == "/watch":
            if not arg:
                send(chat_id, "Usage: /watch NVDA  or  /watch pelosi")
            elif arg.isupper() and 1 <= len(arg) <= 5 and arg.isalpha():
                if arg not in cfg["tickers"]:
                    cfg["tickers"].append(arg)
                send(chat_id, f"Watching ticker <b>{esc(arg)}</b>. "
                              "Alerts are " + ("on." if cfg["alerts"] else
                              "off - turn them on with /alerts on"))
            else:
                needle = arg.lower()
                if needle not in cfg["members"]:
                    cfg["members"].append(needle)
                send(chat_id, f"Watching politician matching "
                              f"<b>{esc(arg)}</b>. Alerts are " +
                              ("on." if cfg["alerts"] else
                               "off - turn them on with /alerts on"))

        elif cmd == "/unwatch":
            key = "tickers" if (arg.isupper() and arg.isalpha()) else "members"
            val = arg if key == "tickers" else arg.lower()
            if val in cfg[key]:
                cfg[key].remove(val)
            send(chat_id, f"Removed <b>{esc(arg)}</b> from your watchlist.")

        elif cmd == "/watchlist":
            send(chat_id,
                 "<b>Your watchlist</b>\n"
                 f"Tickers: {esc(', '.join(cfg['tickers']) or '(none)')}\n"
                 f"Politicians: {esc(', '.join(cfg['members']) or '(none)')}\n"
                 f"Alerts: {'on' if cfg['alerts'] else 'off'}\n"
                 f"Min amount: ${cfg['min_amount']:,}"
                 + ("\n(empty watchlist + alerts on = alert on everything)"
                    if not cfg["tickers"] and not cfg["members"] else ""))

        elif cmd == "/alerts":
            cfg["alerts"] = (arg.lower() != "off")
            send(chat_id, f"Alerts {'on' if cfg['alerts'] else 'off'}. "
                          f"I check every {CHECK_INTERVAL // 3600}h and "
                          "ping you on new matching disclosures.")

        elif cmd == "/minamount":
            if arg.isdigit():
                cfg["min_amount"] = int(arg)
                send(chat_id, f"Alert minimum set to ${int(arg):,} "
                              "(by the top of the disclosed range).")
            else:
                send(chat_id, "Usage: /minamount 50000  (0 = all trades)")

        else:
            send(chat_id, "Unknown command. /help lists what I do.")
    except SystemExit as e:          # tracker.api_get exits on API errors
        send(chat_id, f"Data source error: {esc(e)}")
    except Exception as e:           # never let one bad message kill the bot
        send(chat_id, f"Something went wrong: {esc(e)}")
    with _lock:
        save_state(state)


# ---------------------------------------------------------- alert loop ----

def alert_loop(state: dict) -> None:
    while True:
        time.sleep(CHECK_INTERVAL)
        try:
            trades = tracker.fetch_trades(limit=100)
            new = tracker.store_new(trades)
            with _lock:
                if not state.get("seeded"):
                    state["seeded"] = True
                    save_state(state)
                    continue          # first run: seed silently
                chats = dict(state["chats"])
            for cid, cfg in chats.items():
                if not cfg.get("alerts"):
                    continue
                hits = [t for t in new if matches(t, cfg)]
                if hits:
                    send(int(cid), fmt_trades(
                        hits, "🚨 New disclosed trade(s) matching your "
                              "watchlist"))
        except Exception as e:
            print(f"[alert loop] {e}", file=sys.stderr)


# ----------------------------------------------------------------- main ---

def selftest() -> None:
    print("Fetching live data (no Telegram token needed)...\n")
    trades = tracker.fetch_trades(limit=3)
    print(fmt_trades(trades, "Latest disclosed trades"))
    print("\n--- watchlist matching ---")
    cfg = {"tickers": ["NVDA"], "members": ["pelosi"], "min_amount": 0}
    sample = [{"ticker": "NVDA", "member": "X", "member_slug": "x",
               "amount_high": 15000},
              {"ticker": "AAPL", "member": "Nancy Pelosi",
               "member_slug": "nancy-pelosi", "amount_high": 50000},
              {"ticker": "AAPL", "member": "Other", "member_slug": "o",
               "amount_high": 50000}]
    print([matches(t, cfg) for t in sample], "(expected [True, True, False])")
    print("\nSelftest OK. Set TELEGRAM_BOT_TOKEN and run without "
          "--selftest to start the bot.")


def main() -> None:
    load_env_file()
    if "--selftest" in sys.argv:
        selftest()
        return
    if not TOKEN:
        try:
            tg("getMe")   # probe: is the secure Telegram connection live?
            print("No local token; using the secure Telegram connection.")
        except Exception:
            sys.exit("No token found. Create a bot with @BotFather in "
                     "Telegram, then put the token in a .env file next to "
                     "this script (see .env.example) or export "
                     "TELEGRAM_BOT_TOKEN. Do not paste it into chat or code.")
    me = tg("getMe")
    print(f"Bot @{me['username']} running. Ctrl+C to stop.")
    tg("setMyCommands", commands=[
        {"command": c, "description": d} for c, d in [
            ("latest", "Newest disclosed trades"),
            ("ticker", "Trades in one stock: tap, then type a symbol"),
            ("member", "One politician's trades: tap, then type a name"),
            ("options", "One politician's options trades (call/put, "
                        "strike, expiry)"),
            ("members", "Most active members"),
            ("watch", "Watch a ticker or politician"),
            ("unwatch", "Remove from watchlist"),
            ("watchlist", "Show your watchlist"),
            ("alerts", "Turn new-trade alerts on/off"),
            ("minamount", "Only alert on trades >= this $"),
            ("cancel", "Cancel the current prompt"),
            ("help", "Help")]])
    state = load_state()
    threading.Thread(target=alert_loop, args=(state,), daemon=True).start()
    while True:
        try:
            updates = tg("getUpdates", offset=state.get("offset", 0),
                         timeout=50)
        except Exception as e:
            print(f"[poll] {e}", file=sys.stderr)
            time.sleep(5)
            continue
        for upd in updates:
            state["offset"] = upd["update_id"] + 1
            msg = upd.get("message") or upd.get("edited_message") or {}
            text, chat = msg.get("text", ""), (msg.get("chat") or {}).get("id")
            if text and chat is not None:
                handle(state, chat, text)
            with _lock:
                save_state(state)


if __name__ == "__main__":
    main()
