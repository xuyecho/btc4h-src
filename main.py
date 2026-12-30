"""btc4h-bot: cbBTC/USDC scalp bot for make.fun btc-race-4h-20261129-1500.

Strategy (original, written from scratch for this bounty): lot-based dip buying.
The 1-minute cbBTC pool price is steppy (about 30% of bars are flat) and 1-minute
moves are tiny (stdev ~6 bps) against a ~20 bps round-trip cost, so frequent
scalping loses money. What works on the dev window is buying sharp dips and
holding long enough for mean reversion plus drift to pay the costs:

- S lots (profit engine): buy $300 when the 3-bar return is <= -18 bps.
  At most 2 S lots open at once. Each S lot exits on take-profit +180 bps,
  stop-loss -50 bps, trailing stop -40 bps from its peak, or max hold 90 bars.
- M lots (frequency engine): buy $110 when the 10-bar return is <= -12 bps.
  At most 3 M lots open at once. Each M lot exits by max hold 30 bars, or
  take-profit +100 bps, or a wide stop-loss -80 bps (crash protection only:
  no trailing stop — micromanaging the exit loses money).
- Total exposure is capped at $1,000. Buys and sells never share a reply:
  on a bar where lots exit, no new lot is opened (keeps the accounting exact).
- Everything is a deterministic function of the closes seen so far: no wall
  clock, no randomness, no environment reads. Entry prices, peaks and ages
  come from the fills and bars the harness sends, never from local files.

Protocol: agent-fun/bars-replay/v1 via the kit SDK shim in vendor/ (copied
byte-for-byte from the kit; the shim owns the wire, this file only decides).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

# Amounts are micro-USDC (quote units). $300 / $110 / $1,000 cap.
S_SIZE = 300_000_000
M_SIZE = 110_000_000
MAX_POS_VALUE = 1_000_000_000
MIN_NOTIONAL = 100_000_000
MAX_SLIPPAGE_BPS = 300

# S-lot rules (bps, bars).
S_DIP_K = 3
S_DIP_BPS = -18
S_MAX_LOTS = 2
S_HOLD = 90
S_TP_BPS = 180
S_SL_BPS = -50
S_TRAIL_BPS = 40

# M-lot rules (bps, bars). Wide stop only; no trailing stop.
M_DIP_K = 10
M_DIP_BPS = -12
M_MAX_LOTS = 3
M_HOLD = 30
M_TP_BPS = 100
M_SL_BPS = -80


def _ret_bps(closes, k):
    """Return over the last k bars in bps, integer math, floor division."""
    if len(closes) <= k:
        return 0
    now = closes[-1]
    then = closes[-1 - k]
    if then <= 0:
        return 0
    return (now - then) * 10000 // then


class Bot:
    def __init__(self):
        self.closes = []
        # Open lots, in opening order. Each lot is a dict:
        # qty (int, qty_scale units), entry (int fill price), entry_seq,
        # peak (int, highest close since entry), kind ("S" or "M").
        self.lots = []
        # client_id -> (kind, size) for buys decided but not yet filled.
        self.pending_buys = {}
        # client_id -> lot dict for sells decided but not yet filled.
        self.pending_sells = {}

    def _apply_fills(self, batch):
        for fill in batch.get("fills", []):
            cid = fill.get("client_id")
            if cid in self.pending_buys:
                kind, _size = self.pending_buys.pop(cid)
                if fill.get("status") == "filled":
                    qty = int(fill["qty"])
                    price = int(fill["price"])
                    if qty > 0:
                        cfg = self._cfg(kind)
                        self.lots.append(
                            {
                                "qty": qty,
                                "entry": price,
                                "entry_seq": batch["seq"],
                                "peak": price,
                                "kind": kind,
                                "hold": cfg["hold"],
                                "tp": cfg["tp"],
                                "sl": cfg["sl"],
                                "trail": cfg["trail"],
                            }
                        )
            elif cid in self.pending_sells:
                lot = self.pending_sells.pop(cid)
                if fill.get("status") == "filled" and lot in self.lots:
                    self.lots.remove(lot)
                # A rejected sell leaves the lot open; it is retried later.

    @staticmethod
    def _cfg(kind):
        if kind == "S":
            return {"hold": S_HOLD, "tp": S_TP_BPS, "sl": S_SL_BPS, "trail": S_TRAIL_BPS}
        return {"hold": M_HOLD, "tp": M_TP_BPS, "sl": M_SL_BPS, "trail": 10 ** 9}

    def on_batch(self, state, batch):
        self._apply_fills(batch)
        if state.warming_up:
            return []
        bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
        if not bars:
            # Gap minute: no fresh close, so no signal and no exit this bar.
            return []
        close = int(bars[-1]["c"])
        self.closes.append(close)
        for lot in self.lots:
            if close > lot["peak"]:
                lot["peak"] = close

        # --- exits, one sell order per exiting lot ---
        exiting = []
        for lot in self.lots:
            age = state.seq - lot["entry_seq"]
            gain_bps = (close - lot["entry"]) * 10000 // lot["entry"] if lot["entry"] > 0 else 0
            trail_bps = (lot["peak"] - close) * 10000 // lot["peak"] if lot["peak"] > 0 else 0
            if (
                gain_bps >= lot["tp"]
                or gain_bps <= lot["sl"]
                or trail_bps >= lot["trail"]
                or age >= lot["hold"]
            ):
                exiting.append(lot)
        if exiting:
            orders = []
            total_qty = sum(lot["qty"] for lot in self.lots)
            for lot in exiting:
                value = state.value(SYMBOL, lot["qty"], close)
                if value < MIN_NOTIONAL and lot["qty"] != total_qty:
                    # Below the minimum sell notional and not emptying the
                    # position: defer this lot's exit to a later bar.
                    continue
                cid = state.client_id()
                self.pending_sells[cid] = lot
                orders.append(
                    {
                        "side": "sell",
                        "symbol": SYMBOL,
                        "qty": lot["qty"],
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        "client_id": cid,
                    }
                )
            if orders:
                return orders
            # Every exiting lot was deferred; fall through to entries.

        # --- entries (only when nothing is exiting this bar) ---
        if len(self.closes) < 13:
            return []
        pos_value = 0
        for lot in self.lots:
            pos_value += state.value(SYMBOL, lot["qty"], close)
        n_s = sum(1 for lot in self.lots if lot["kind"] == "S")
        n_m = sum(1 for lot in self.lots if lot["kind"] == "M")
        kind = None
        size = 0
        if (
            _ret_bps(self.closes, S_DIP_K) <= S_DIP_BPS
            and n_s < S_MAX_LOTS
            and state.cash >= S_SIZE
            and pos_value + S_SIZE <= MAX_POS_VALUE
        ):
            kind, size = "S", S_SIZE
        elif (
            _ret_bps(self.closes, M_DIP_K) <= M_DIP_BPS
            and n_m < M_MAX_LOTS
            and state.cash >= M_SIZE
            and pos_value + M_SIZE <= MAX_POS_VALUE
        ):
            kind, size = "M", M_SIZE
        if kind is None:
            return []
        cid = state.client_id()
        self.pending_buys[cid] = (kind, size)
        return [
            {
                "side": "buy",
                "symbol": SYMBOL,
                "notional_quote_units": size,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                "client_id": cid,
            }
        ]


BOT = Bot()
makefun_bars.run(BOT.on_batch)
