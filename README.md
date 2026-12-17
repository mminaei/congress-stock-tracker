# Congress Stock Tracker

Track the stock trades that members of the U.S. Congress disclose under
the STOCK Act, from your terminal or from a Telegram bot. Pure Python
standard library, nothing to install, no API key for the data feed.

## Why the data looks the way it does

Members of Congress must publicly disclose their securities trades, but
the law gives them up to 45 days after a trade to file. In recent data
the median lag is about 14 days, amounts are disclosed as ranges
($1,001 to $15,000, $50,001 to $100,000, and so on), and the owner can
be the member, a spouse, or a dependent child. Read this data as
"what was disclosed this week," not as a real-time signal.

Data comes from the free Bargo Congress API, which is built from the
official House Clerk Financial Disclosure reports and Senate eFD
Periodic Transaction Reports. It covers roughly the last 3 months of
disclosures, keyless, with a fair-use limit of about 30 requests per
day. If you republish the data, credit Bargo with a visible link, as
their terms ask.

## Command line

```bash
python3 tracker.py latest                    # newest disclosed trades
python3 tracker.py latest --chamber senate --limit 20
python3 tracker.py latest --min-amount 50000 --csv big_trades.csv
python3 tracker.py ticker NVDA               # everyone trading NVDA
python3 tracker.py ticker NVDA --type buy
python3 tracker.py members                   # most active members
python3 tracker.py member --name pelosi      # one politician
python3 tracker.py options --name gottheimer # their options trades:
                                             # call/put, strike, expiry

# Poll hourly and print only NEW disclosures (stored in a local
# SQLite database, trades.db, so each trade is shown once)
python3 tracker.py watch --tickers NVDA,MSFT --members pelosi,khanna
```

Options note: the Bargo feed carries stock trades only. The
`options` command (and the bot's /options) parses the member's
official House Periodic Transaction Report PDFs from the House
Clerk, which is where call/put, strike and expiry are disclosed.
That needs poppler's `pdftotext` on the machine (the PDFs use a
custom font encoding). Senate eFD filings are not parsed yet, so
options coverage is House members only.

## Telegram bot

The same tracker as a chat bot. It uses long polling, so it needs no
public server, no webhook, and no open ports. It runs anywhere Python
runs: a laptop, a Raspberry Pi, a VPS.

1. In Telegram, message @BotFather, send /newbot, and follow the
   prompts. He gives you a token.
2. Copy .env.example to .env and paste the token into it. Never commit
   the .env file (it is in .gitignore).
3. Run the bot:

```bash
python3 telegram_bot.py
```

4. Open your bot in Telegram and send /start.

Bot commands. Commands that need input can be tapped on their own:
the bot asks, and you just type the name, ticker or amount as a
normal message (the typed-out form in the table works too). /cancel
stops a prompt.

| Command | What it does |
| --- | --- |
| /latest [n] | Newest disclosed trades |
| /ticker NVDA | Recent congressional trades in one stock |
| /member pelosi | One politician's recent trades; House members also get an options section |
| /options pelosi | One politician's options trades: call/put, strike, expiry |
| /members | Most active members, last 3 months |
| /watch NVDA or /watch pelosi | Add a ticker or politician to your watchlist |
| /unwatch NVDA | Remove it from your watchlist |
| /watchlist | Show your watchlist and alert status |
| /alerts on or off | Automatic alerts on new matching disclosures |
| /minamount 50000 | Only alert on trades at or above this size |
| /cancel | Cancel the current prompt |

Each chat gets its own watchlist, saved in bot_state.json. The bot
checks for new disclosures every 6 hours by default (set
CHECK_INTERVAL_HOURS in .env) and messages chats whose alerts are on.
The first check seeds the database silently, so nobody gets flooded
with old trades. An empty watchlist with alerts on means: alert on
everything.

Test the bot code without Telegram:

```bash
python3 telegram_bot.py --selftest
```

## Files

- tracker.py: data layer plus the command-line interface
- telegram_bot.py: the Telegram bot, a thin wrapper over tracker.py
- .env.example: template for the bot token and check interval

## License

MIT, see LICENSE.
