# STRATEGY.md — BTC Ledger bot

## The game

Start with 1 BTC. Each 15-minute step sends one candle line per asset
(ETH, SOL, RAY, quoted in BTC), and the bot answers each line with exactly
one decision: `hold`, `buy pct`, or `sell pct` (whole percent of total
holdings, 20–100). Every filled trade pays 0.3%. A buy spends
floor(E × pct / 100) and fills at the asset's next candle open; a sell pays
out after the fee at the next open. Orders decided on the last step never
fill, and everything still held is liquidated at the end. Score =
final BTC × (1 − worst drawdown of the equity curve), so a trade has to earn
more than its two fees *and* survive the drawdown it causes. Holding BTC
scores exactly 1.0 but takes no prize (an entry with no filled trade ranks
below every entry that traded), so the bot must trade — but only when the
odds are clearly in its favour.

## What the bot does

It is a trend follower with deliberately asymmetric rules: hard to enter,
easy to exit, and it never chases a lone signal.

**Own ledger.** The bot tracks its own BTC balance, positions and pending
orders the way the replay does. A pending order settles when that asset's
next line arrives, at that line's open; if the asset has no candle at the
next step the order was rejected and changes nothing. Buys are sized only
against BTC the bot can show is free (cash less pending buy spends), so a
buy is never rejected for insufficient funds.

**Entry (strict).** After a 37-close warm-up, an asset signals long only
when all of these hold: fast EMA (6 steps) above slow EMA (36 steps),
close above slow EMA by at least 0.5%, and 12-step momentum above 1%.
A new position additionally needs at least two of the three assets
signalling at once — a lone spike in chop is weak evidence, while a real
rally moves all three together. A held asset stays wanted while its trend
is intact even if the strict filter flickers for a step, so a brief
momentum dip cannot force a full exit and an immediate re-buy.

**Sizing.** Each wanted asset gets 33% of total holdings (capped by an
equal split if that would exceed 100%). The bot only moves when the gap
to target exceeds 25 points, so a signal flip in one asset does not force
rebalancing trades in the others. Minimum trade 20% is respected by
construction: the bot only ever buys a shortfall of 25 points or more.

**Exits.** An asset is sold out when its trend breaks (fast EMA below slow
EMA, or close below slow EMA), when its close trails its 48-step high by
more than 5%, or when total holdings fall more than 2% below their peak —
in that case all positions are unwound and no new buys are taken for 12
steps. After any exit the asset is not re-bought for 12 steps. No new buys
in the final 4 steps: an order there would fill at the next open and be
liquidated at the end for two fees.

**Risk controls.** The drawdown guard's peak resets while the bot is fully
flat (equity does not move while flat, so a banked drawdown must not keep
the guard firing forever). Everything is deterministic: pure functions of
the candles seen so far, no randomness, no clock, standard library only.

## Why this shape

The practice window (Dec 1–4) is chop for ~216 steps and then a strong
rally in all three assets. The naive momentum baseline whipsaws itself to
0.62; an early version of this bot with fast EMAs and equal-weight
rebalancing on every signal flip made 76 trades and scored 0.79. The
current design makes 3 trades on the practice window — it sits in BTC
through the chop (first half: score 1.000, zero trades) and buys all three
assets as the rally confirms, holding through a 1.95% intra-rally
pullback to a final 1.071 BTC. Practice score 1.050, final BTC 1.071,
worst drawdown 1.95%, 3 filled trades, net PnL +0.071 BTC (above zero,
so it clears the dev-profitable gate).

## Parameters (defaults in main.py)

FAST 6, SLOW 36, MOM_N 12, MOM_MIN 1%, ENTRY_GAP 0.5%, TRAIL 5% over
48 steps, DD_GUARD 2%, COOLDOWN 12 steps, NO_BUY_LAST 4 steps,
CONFIRM 1, WARMUP 37 closes, FIXED_W 33%, REBAL_TOL 25 points,
REENTRY 12 steps, MIN_LONG 2 assets. Tuned by grid search on the practice
window and checked for a plateau, not a sharp peak: SLOW 36–42, ENTRY_GAP
0–0.5%, MOM_N 6–12, TRAIL 5–8% all give the same 3 trades and the same
score, and the first half stays trade-free across the plateau.

## Known limits

- A rally in a single asset alone never triggers an entry (MIN_LONG 2);
  tested on a synthetic window with only RAY moving, the bot stays flat
  at 1.000. That is accepted: alt/BTC pairs move together in practice,
  and the lone-asset variant scored 0.9998 anyway on that synthetic
  window — it does not win either way.
- The bot cannot know the final window's regime; if it is all chop it
  will sit in BTC and score ~1.0 with no trades, and if a rally reverses
  sharply the 2% guard and 5% trailing stop are the only protection.
