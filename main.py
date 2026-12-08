"""BTC Ledger trading bot (agent-fun/btc-ledger/v1).

Strategy: medium-term trend following on ETH/SOL/RAY quoted in BTC, with
strict drawdown control. The score is final_BTC * (1 - worst_drawdown), so
protecting the equity curve matters as much as gaining.

  * Entry: buy 20% of total holdings when the asset's close is above its
    slow moving average AND its medium-term momentum is positive (a trend
    that has persisted long enough to survive the one-candle fill lag).
  * Scale-in: add another 20% while the trend stays strong, up to a per-asset
    cap and a total exposure cap (assets are highly correlated, so total
    exposure is what bounds the drawdown).
  * Exit (full): the close falls back below the slow average, a trailing stop
    below the recent peak is hit, or a hard stop below the entry fill is hit.
  * Endgame: flat well before the last steps, because an order decided on the
    last step never fills and any position left is force-sold at the last
    close with a fee.
  * Cooldown after an exit so a whipsaw does not re-enter immediately.

The bot mirrors the house ledger in exact integer arithmetic (pBTC) so it
knows its own BTC balance, positions and pending fills: a fill happens at
the open of the asset's next candle, which this bot sees on that asset's
next line. Decisions use float indicators only as thresholds; the ledger
mirror itself never touches a float.

Standard library only. No network, no wall clock, no randomness: the same
candle lines always produce the same decisions.
"""

import json
import math
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
FEE_NUM = 9970
FEE_DEN = 10000
UNIVERSE = ("ETH", "SOL", "RAY")

# ---------------------------------------------------------------- parameters
PARAMS = {
    "sma_fast": 8,        # fast average length, in candles (15 min each)
    "sma_slow": 48,       # slow average length; the trend line (12 h)
    "mom_len": 32,        # momentum lookback, in candles (8 h)
    "mom_buy": 0.01,      # min log-return over mom_len to enter (1%)
    "trail": 9.0,         # >= 0.5 = disabled; the SMA exit carries the exits
    "peak_len": 32,       # window for the recent peak
    "stop": 0.06,         # hard stop: sell when close is this far below entry fill
    "buy_pct": 30,        # pct of total holdings per buy
    "max_asset_frac": 0.40,  # max value of one asset, as a fraction of total holdings
    "max_total_frac": 0.90,  # max value of all assets together (pending buys count too)
    "scale_in_gap": 16,   # min steps between two buys of the same asset
    "cooldown": 16,       # min steps after a sell before re-entering the same asset
    "exit_step": 286,     # from this step on, sell everything and stay flat
    "exit_margin": 0.02,  # exit only when close is this far below the exit average
    "exit_slow": 0,       # 0 = exit average is sma_slow; else its length in candles
    "exit_confirm": 1,    # consecutive closes below the exit line needed to exit
    "entry_mode": "mom",  # "mom": momentum burst; "pullback": dip inside an uptrend
    "trade_assets": ("ETH", "SOL", "RAY"),  # assets the bot is allowed to buy
    "use_fast": True,     # also require close above the fast average to enter
    "take_profit": 0.0,   # 0 = disabled; else sell all when gain from entry exceeds this
    "crash_len": 8,       # 0 = disabled; else sell when the log-return over this many
    "crash_pct": 0.025,   #   steps falls below -crash_pct (fast exit on a sharp drop)
}


def _after_fee(x):
    return (x * FEE_NUM) // FEE_DEN


def _value(qty, price):
    return (qty * price) // PBTC


class Bot:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.btc = PBTC
        self.qty = {a: 0 for a in UNIVERSE}
        self.latest = {a: 0 for a in UNIVERSE}
        self.pending = {}   # asset -> ("buy", spend, t) | ("sell", qty, t)
        self.closes = {a: [] for a in UNIVERSE}
        self.entry = {a: 0 for a in UNIVERSE}      # fill price of current position
        self.last_buy_step = {a: -10 ** 9 for a in UNIVERSE}
        self.last_sell_step = {a: -10 ** 9 for a in UNIVERSE}
        self.below_exit = {a: 0 for a in UNIVERSE}  # consecutive closes below exit line
        self.step = -1
        self.t0 = None

    # ------------------------------------------------------------ ledger mirror
    def _equity(self):
        e = self.btc
        for a in UNIVERSE:
            q = self.qty[a]
            if q > 0:
                e += _value(q, self.latest[a])
        return e

    def _apply_fill(self, asset, t, open_):
        """Apply the pending order of this asset, if this line is its next candle."""
        pend = self.pending.get(asset)
        if pend is None:
            return
        side, amount, pt = pend
        if t != pt + STEP_MS:
            # No candle at the next step: the order was rejected, nothing changed.
            del self.pending[asset]
            return
        del self.pending[asset]
        if side == "buy":
            q = (_after_fee(amount) * PBTC) // open_
            if q == 0:
                return
            self.btc -= amount
            self.qty[asset] += q
            self.entry[asset] = open_
        else:
            gross = _value(amount, open_)
            self.btc += _after_fee(gross)
            self.qty[asset] -= amount
            if self.qty[asset] == 0:
                self.entry[asset] = 0

    # ------------------------------------------------------------ indicators
    @staticmethod
    def _sma(hist, n):
        if len(hist) < n:
            return None
        return sum(hist[-n:]) / n

    def _indicators(self, asset):
        hist = self.closes[asset]
        c = hist[-1]
        slow = self._sma(hist, self.p["sma_slow"])
        fast = self._sma(hist, self.p["sma_fast"])
        mom = None
        if len(hist) > self.p["mom_len"]:
            mom = math.log(c / hist[-1 - self.p["mom_len"]])
        peak = max(hist[-self.p["peak_len"]:]) if hist else None
        return c, slow, fast, mom, peak

    # ------------------------------------------------------------ decision
    def decide(self, line):
        try:
            cd = json.loads(line)
        except (ValueError, RecursionError):
            return '{"action":"hold"}'
        if not isinstance(cd, dict):
            return '{"action":"hold"}'
        asset = cd.get("asset")
        t = cd.get("t")
        open_ = cd.get("open")
        close = cd.get("close")
        if asset not in UNIVERSE or type(t) is not int:
            return '{"action":"hold"}'
        if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
                and isinstance(close, str) and close.isascii() and close.isdigit()):
            return '{"action":"hold"}'
        if len(open_) > 20 or len(close) > 20:
            return '{"action":"hold"}'
        o, c = int(open_), int(close)
        if self.t0 is None:
            self.t0 = t
        self.step = (t - self.t0) // STEP_MS
        self._cur_t = t

        # A fill for this asset (decided on its previous line) happens at this open.
        self._apply_fill(asset, t, o)
        self.latest[asset] = c
        self.closes[asset].append(c)

        p = self.p
        eq = self._equity()
        # A buy still waiting to fill already commits its spend: count it toward
        # the exposure caps, or three same-step buys could put 90% in at once.
        pending_buy = {a: amt for (a, (s, amt, _t)) in
                       ((k, v) for k, v in self.pending.items()) if s == "buy"}
        pos_val = _value(self.qty[asset], c) if self.qty[asset] > 0 else 0
        pos_val += pending_buy.get(asset, 0)
        pos_frac = pos_val / eq if eq > 0 else 0.0
        total_frac = (sum(_value(self.qty[a], self.latest[a]) for a in UNIVERSE if self.qty[a] > 0)
                      + sum(pending_buy.values())) / eq if eq > 0 else 0.0

        c_f, slow, fast, mom, peak = self._indicators(asset)
        if slow is None:
            return '{"action":"hold"}'
        if asset in self.pending:
            # An order is still waiting to fill; never stack a second one.
            return '{"action":"hold"}'

        # Exit average: a slower line than the entry average, when configured.
        exit_avg = slow
        if p["exit_slow"]:
            exit_avg = self._sma(self.closes[asset], p["exit_slow"])
            if exit_avg is None:
                exit_avg = slow

        # ---- exit rules (only when holding) ----
        if self.qty[asset] > 0:
            if self.step >= p["exit_step"]:
                return self._sell(asset, 100)
            if c_f < exit_avg * (1.0 - p["exit_margin"]):
                self.below_exit[asset] += 1
            else:
                self.below_exit[asset] = 0
            if self.below_exit[asset] >= p["exit_confirm"]:
                return self._sell(asset, 100)
            if p["trail"] < 0.5 and peak is not None and c_f < peak * (1.0 - p["trail"]):
                return self._sell(asset, 100)
            if p["stop"] < 0.5 and self.entry[asset] and c_f < self.entry[asset] * (1.0 - p["stop"]):
                return self._sell(asset, 100)
            if p["take_profit"] and self.entry[asset] and c_f > self.entry[asset] * (1.0 + p["take_profit"]):
                return self._sell(asset, 100)
            if p["crash_len"] and len(self.closes[asset]) > p["crash_len"]:
                hist = self.closes[asset]
                if math.log(c_f / hist[-1 - p["crash_len"]]) < -p["crash_pct"]:
                    return self._sell(asset, 100)
            # ---- scale in ----
            if (pos_frac < p["max_asset_frac"]
                    and total_frac + p["buy_pct"] / 100.0 <= p["max_total_frac"]
                    and self.step - self.last_buy_step[asset] >= p["scale_in_gap"]
                    and mom is not None and mom >= p["mom_buy"]
                    and c_f > slow):
                return self._buy(asset, eq)
            return '{"action":"hold"}'

        # ---- entry rules (flat) ----
        self.below_exit[asset] = 0
        if asset not in p["trade_assets"]:
            return '{"action":"hold"}'
        if self.step >= p["exit_step"]:
            return '{"action":"hold"}'
        if self.step - self.last_sell_step[asset] < p["cooldown"]:
            return '{"action":"hold"}'
        if mom is None or mom < p["mom_buy"]:
            return '{"action":"hold"}'
        if c_f <= slow:
            return '{"action":"hold"}'
        if p["entry_mode"] == "pullback":
            # Buy the dip: inside an uptrend, enter when the price has pulled
            # back under the fast average instead of chasing a burst.
            if fast is None or c_f >= fast:
                return '{"action":"hold"}'
        else:
            if p["use_fast"] and fast is not None and c_f <= fast:
                return '{"action":"hold"}'
        if total_frac + p["buy_pct"] / 100.0 > p["max_total_frac"]:
            return '{"action":"hold"}'
        return self._buy(asset, eq)

    def _buy(self, asset, eq):
        p = self.p
        spend = (eq * p["buy_pct"]) // 100
        waiting = sum(a for (s, a, _t) in self.pending.values() if s == "buy")
        if spend > self.btc - waiting or spend <= 0:
            return '{"action":"hold"}'
        self.pending[asset] = ("buy", spend, self._cur_t)
        self.last_buy_step[asset] = self.step
        return '{"action":"buy","pct":%d}' % p["buy_pct"]

    def _sell(self, asset, pct):
        self.pending[asset] = ("sell", self.qty[asset], self._cur_t)
        self.last_sell_step[asset] = self.step
        return '{"action":"sell","pct":%d}' % pct

    # The current line's t, kept for pending bookkeeping.
    _cur_t = 0


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(bot.decide(line) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
