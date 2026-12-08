from datetime import UTC, datetime

import numpy as np
import pytest

from coldrestore.generator import SYMBOLS, TickGenerator

START = datetime(2026, 11, 11, tzinfo=UTC)


def test_same_seed_gives_same_ticks() -> None:
    a = TickGenerator(7, START, 100.0).block(1000)
    b = TickGenerator(7, START, 100.0).block(1000)
    assert np.array_equal(a.ts_us, b.ts_us)
    assert np.array_equal(a.price, b.price)
    assert np.array_equal(a.qty, b.qty)


def test_different_seed_gives_different_ticks() -> None:
    a = TickGenerator(7, START, 100.0).block(1000)
    b = TickGenerator(8, START, 100.0).block(1000)
    assert not np.array_equal(a.price, b.price)


def test_blocks_are_consecutive_in_time_and_id() -> None:
    gen = TickGenerator(7, START, 100.0)
    a, b = gen.block(500), gen.block(500)
    assert np.all(np.diff(a.ts_us) >= 0)
    assert a.ts_us[-1] <= b.ts_us[0]
    assert a.trade_id[-1] + 1 == b.trade_id[0]
    assert gen.next_trade_id == 1001


def test_block_spans_rows_over_rate_seconds() -> None:
    gen = TickGenerator(7, START, 100.0)
    block = gen.block(1000)
    start_us = int(START.timestamp() * 1_000_000)
    assert block.ts_us[0] >= start_us
    assert block.ts_us[-1] <= start_us + 10_000_000


def test_values_are_valid() -> None:
    block = TickGenerator(7, START, 100.0).block(5000)
    assert np.all(block.price > 0)
    assert np.all(block.qty > 0)
    assert set(np.unique(block.symbol_idx)) <= set(range(len(SYMBOLS)))


def test_records_match_table_order() -> None:
    row = TickGenerator(7, START, 100.0).block(3).records()[0]
    ts, symbol, trade_id, price, qty, side = row
    assert ts.tzinfo is not None
    assert symbol in SYMBOLS
    assert trade_id == 1
    assert isinstance(price, float) and isinstance(qty, float)
    assert side in (b"b", b"s")


@pytest.mark.parametrize("rows,rate", [(0, 1.0), (10, 0.0)])
def test_rejects_bad_arguments(rows: int, rate: float) -> None:
    with pytest.raises(ValueError):
        TickGenerator(7, START, rate).block(rows)
