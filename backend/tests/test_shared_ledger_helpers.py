import pytest

from opentradeledger.adapters.read_transport import optional_reader
from opentradeledger.core.file_importer import _build_venue_record
from opentradeledger.core.venue_primitives import coin_usd, snapshot_spot_prices


@pytest.mark.asyncio
async def test_optional_read_only_falls_back_for_recoverable_errors():
    warnings, failed = [], []
    read = optional_reader(lambda exc: isinstance(exc, PermissionError), warnings, failed)

    async def fail(error):
        raise error

    assert await read("orders", fail(ValueError("missing")), []) == []
    with pytest.raises(PermissionError):
        await read("balances", fail(PermissionError("denied")), {})
    assert warnings == ["orders: missing"]
    assert failed == ["orders"]


def test_spot_quotes_keep_local_overrides_and_missing_asset_behavior():
    quotes = snapshot_spot_prices({"tickers": {" btc ": "12.3", "x": "bad", "y": 0, "Z": -1}})
    assert quotes == {"BTC": 12.3}
    prices = {"BTC": 9.0, **quotes}
    assert coin_usd(prices, "btc", -2) == -24.6
    assert coin_usd(prices, "USDT", 3) == 3
    assert coin_usd(prices, "UNKNOWN", 5) == 0


@pytest.mark.parametrize("venue,with_filename", [("bitget", True), ("gate", False)])
def test_import_metadata_keeps_original_fields_and_order(venue, with_filename):
    record = _build_venue_record(
        venue, "positions", {"symbol": "BTCUSDT", "side": "Buy", "qty": "2", "time": "2026-10-10 20:01:02"},
        tz_offset_hours=8, batch_id="sample", source_file="data.csv", row_idx=3,
    )
    assert record is not None
    metadata = [(k, v) for k, v in record.payload.items() if k.startswith("_import_")]
    expected = [("_import_source", "file"), ("_import_batch_id", "sample")]
    if with_filename:
        expected.append(("_import_file", "data.csv"))
    assert metadata == expected
