import json
from datetime import UTC, datetime

from coldrestore.events import rows_affected
from coldrestore.ingest import parse_kraken

TRADE = {
    "channel": "trade",
    "type": "update",
    "data": [
        {
            "symbol": "BTC/USD",
            "side": "buy",
            "price": 47416.5,
            "qty": 0.00102043,
            "ord_type": "limit",
            "trade_id": 120781900,
            "timestamp": "2026-12-08T18:17:30.019505Z",
        },
        {
            "symbol": "ETH/USD",
            "side": "sell",
            "price": 2601.11,
            "qty": 1.5,
            "ord_type": "market",
            "trade_id": 55,
            "timestamp": "2026-12-08T18:17:31.000000Z",
        },
    ],
}


def test_trade_message_becomes_rows() -> None:
    rows = parse_kraken(json.dumps(TRADE))
    assert len(rows) == 2
    assert rows[0] == (
        datetime(2026, 12, 8, 18, 17, 30, 19505, tzinfo=UTC),
        "BTC/USD",
        120781900,
        47416.5,
        0.00102043,
        b"b",
    )
    assert rows[1][5] == b"s"


def test_other_messages_give_no_rows() -> None:
    assert parse_kraken(json.dumps({"channel": "heartbeat"})) == []
    assert parse_kraken(json.dumps({"method": "subscribe", "success": True})) == []
    assert parse_kraken(json.dumps([1, 2])) == []


def test_rows_affected_reads_command_tag() -> None:
    assert rows_affected("INSERT 0 12") == 12
    assert rows_affected("SELECT") == 0
    assert rows_affected("") == 0
