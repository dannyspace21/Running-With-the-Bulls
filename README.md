# Running With the Bulls

A Docker app that day trades US stocks in your Robinhood agentic account. A team of Claude agents researches the
market and picks the trades. Limits you set are enforced by ordinary code that Claude can't override.

It is built on [FriesTrader](https://github.com/YizhiSong/FriesTrader) by Yizhi Song (MIT license).

> **You can lose money.** Nothing here has a proven profit record. In a study of Brazilian futures day traders who
> kept at it for more than 300 days, [97% lost money](https://quantpedia.com/retail-day-trading-is-an-uphill-battle/).
> Practice first, and only fund the account with money you can afford to lose. This isn't financial advice.

## Set it up

Use a computer, not a phone. You need [Docker Desktop](https://www.docker.com/products/docker-desktop/), a Claude Pro
plan or higher, and a Robinhood individual investing account.

1. **Start the app.** In a terminal:
   ```
   git clone https://github.com/dannyspace21/Running-With-the-Bulls.git
   cd Running-With-the-Bulls
   docker compose up -d --build
   ```
2. **Open <http://localhost:8000>** and create a password. Press **Start** to watch the demo, which uses made-up prices.
3. **Connect Claude.** In the same terminal:
   ```
   docker compose exec app claude auth login
   ```
   Open the link it prints, sign in, and paste the code back into the terminal.
4. **Connect Robinhood.** In the app, open **Setup** and press **Connect Robinhood**. Sign in on Robinhood's page,
   approve the connection, and accept the offer to open an agentic account.
5. **Set your limits**, then press **Switch to practice** and **Start**. Practice uses real prices and pretend money.
6. **Go live when practice convinces you.** Move money into the agentic account in Robinhood, then press
   **Switch to real money**. It unlocks after 10 practice days; you can change that number in Limits.

The computer has to stay on and awake while the market is open (9:30 AM to 4 PM New York time), starting about an hour before.

## What it does each day

| When (New York) | What happens |
|---|---|
| From 8:30 AM | A market strategist and stock researchers read news, results and price history for the strongest movers on your list. |
| 9:35 AM to 3:15 PM | Every minute, code looks for two setups: a breakout from the first five minutes on heavy volume, and a dip to the average price in a strong stock. |
| When one appears | A technical analyst, a news analyst and a skeptic each report. A head trader decides. |
| Before any order | Code re-checks the price, FriesTrader's entry rules and all your limits, then sizes the trade. |
| After a buy | A stop-loss and a profit target are placed at Robinhood, so they work even if this app goes down. |
| Every 20 minutes | The head trader reviews what you hold and can sell early. |
| 3:50 PM | Everything is sold. Nothing is meant to be held overnight. |
| After the close | A coach reviews the day and writes lessons the team reads the next morning. |

It only buys whole shares, never shorts, never borrows, and never trades options or crypto.

## What came from FriesTrader

- `app/friestrader/` holds its entry gate and ranking scripts, unmodified, and the app runs them on every buy.
- Its conviction rubric, risk flags, 200-day trend filter and signal gate guide the research. Its daily and weekly loss
  limits and practice-days rule are built in too.
- Changed for day trading: positions close the same day (FriesTrader holds for days or weeks), so price-gap, earnings
  and extension thresholds differ. They are listed at the top of `app/fries.py`.

The breakout setup follows [Zarattini, Barbon and Aziz (2024)](https://www.researchgate.net/publication/379003745_A_Profitable_Day_Trading_Strategy_For_The_US_Equity_Market).
Their strong backtest used shorting, up to 4x leverage and a much tighter stop, so don't expect their numbers.

## Limits to know about

- A loss can exceed your limit if a price gaps past the stop or trading is halted.
- If Claude's plan limit runs out, the app stops opening trades. Stops stay in place.
- If Robinhood or your internet is down, only the stops already held at Robinhood protect you.
- Frequent trading creates many short-term taxable sales.

## Security

- The dashboard is reachable only from the computer running it. Don't expose it to the internet.
- Your Robinhood password is never seen by the app. The sign-in token is stored unencrypted in the Docker volume. It
  can read all your Robinhood accounts but trade only in the agentic one. To cut access, press **Disconnect** and
  remove the agent in Robinhood.
- Claude gets market data and your open trades, never the Robinhood sign-in or any order tool.

## Handy commands

```
docker compose logs -f app       # what it's doing
docker compose down              # stop the app (Robinhood stops stay active)
git pull && docker compose up -d --build   # update; do this when the market is closed
```

If port 8000 is taken, put `APP_PORT=8010` in a file named `.env` and start it again.

**Other ways to connect Claude.** `claude auth login` expires from time to time; Setup shows the date. For a one-year
sign-in, run `docker compose exec app claude setup-token` and put the result in `.env` as `CLAUDE_CODE_OAUTH_TOKEN=...`.
Keep that file private.

## Development

`pip install -r requirements-dev.txt && python -m pytest`. Tests use a stand-in for Robinhood and never place orders.
