"""A seeded generator of trade ticks, used wherever a run must be repeatable.

Prices follow a random walk per symbol and gaps between trades are exponential. The output
is not market data. It has the shape of market data: a few symbols, irregular times,
prices that move in small steps and quantities with many digits.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import numpy as np
import numpy.typing as npt

SYMBOLS: tuple[str, ...] = (
    "BTC/USD",
    "ETH/USD",
    "SOL/USD",
    "XRP/USD",
    "ADA/USD",
    "DOGE/USD",
    "LTC/USD",
    "LINK/USD",
)
_BASE_PRICE = (47000.0, 2600.0, 140.0, 0.62, 0.41, 0.11, 78.0, 13.5)
_WEIGHT = (0.38, 0.24, 0.14, 0.08, 0.05, 0.05, 0.03, 0.03)
_DECIMALS = (1, 2, 2, 5, 6, 7, 2, 5)
_STEP_VOL = 2e-5


@dataclass(frozen=True)
class Block:
    """A run of consecutive ticks as parallel arrays, ordered by time."""

    ts_us: npt.NDArray[np.int64]  # microseconds since the Unix epoch
    symbol_idx: npt.NDArray[np.int8]
    trade_id: npt.NDArray[np.int64]
    price: npt.NDArray[np.float64]
    qty: npt.NDArray[np.float64]
    is_buy: npt.NDArray[np.bool_]

    def __len__(self) -> int:
        return int(self.ts_us.shape[0])

    def records(self) -> list[tuple[datetime, str, int, float, float, bytes]]:
        """Rows in the order of the ticks table, for asyncpg's binary copy."""
        out = []
        for i in range(len(self)):
            out.append(
                (
                    datetime.fromtimestamp(int(self.ts_us[i]) / 1e6, tz=UTC),
                    SYMBOLS[int(self.symbol_idx[i])],
                    int(self.trade_id[i]),
                    float(self.price[i]),
                    float(self.qty[i]),
                    b"b" if bool(self.is_buy[i]) else b"s",
                )
            )
        return out


class TickGenerator:
    """Produces blocks of ticks in sequence. The same seed gives the same ticks."""

    def __init__(
        self, seed: int, start: datetime, rate_per_s: float, first_trade_id: int = 1
    ) -> None:
        if rate_per_s <= 0:
            raise ValueError("rate_per_s must be positive")
        self._rng = np.random.default_rng(seed)
        self._cursor_us = int(start.timestamp() * 1_000_000)
        self._rate = rate_per_s
        self._log_price = np.log(np.array(_BASE_PRICE, dtype=np.float64))
        self._next_id = first_trade_id

    @property
    def next_trade_id(self) -> int:
        return self._next_id

    def block(self, rows: int) -> Block:
        if rows <= 0:
            raise ValueError("rows must be positive")
        rng = self._rng
        # Exponential gaps, scaled so the block spans exactly rows / rate seconds.
        gaps = rng.exponential(1.0, size=rows)
        span_us = rows / self._rate * 1_000_000
        offsets = np.cumsum(gaps) * (span_us / float(gaps.sum()))
        ts_us = self._cursor_us + offsets.astype(np.int64)
        self._cursor_us += int(span_us)

        symbol_idx = rng.choice(len(SYMBOLS), size=rows, p=_WEIGHT).astype(np.int8)
        steps = rng.normal(0.0, _STEP_VOL, size=rows)
        price = np.empty(rows, dtype=np.float64)
        for s in range(len(SYMBOLS)):
            mask = symbol_idx == s
            if not mask.any():
                continue
            walk = self._log_price[s] + np.cumsum(steps[mask])
            self._log_price[s] = float(walk[-1])
            price[mask] = np.round(np.exp(walk), _DECIMALS[s])
        qty = np.round(rng.lognormal(mean=-3.0, sigma=1.5, size=rows), 8)
        qty = np.maximum(qty, 1e-8)
        is_buy = rng.random(rows) < 0.5
        trade_id = np.arange(self._next_id, self._next_id + rows, dtype=np.int64)
        self._next_id += rows
        return Block(ts_us, symbol_idx, trade_id, price, qty, is_buy)
