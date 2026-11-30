from copy import deepcopy

import pytest

from opentradeledger.adapters.kucoin.client import normalize_kucoin_closed_trades


START = 1_790_000_000_000
POSITION = {
    "closeId": "401", "positionId": "99", "symbol": "ETHUSDTM", "side": "long",
    "closeSize": 10, "multiplier": ".1", "openPrice": "100", "closePrice": "110",
    "openTime": START, "closeTime": START + 1300, "realisedGrossPnl": "10",
}


def fill(uid, side, size, fee, offset):
    return {"tradeId": str(uid), "orderId": "400" if side == "buy" else "401",
            "symbol": "ETHUSDTM", "side": side, "size": size, "feeCurrency": "USDT",
            "price": "100" if side == "buy" else "110", "fee": fee, "createdAt": START + offset}


FILLS = [fill(10, "buy", 10, ".05", 0), fill(11, "sell", 4, ".022", 1000), fill(12, "sell", 6, ".033", 1250)]


def normalize(fills, **fields):
    row, = normalize_kucoin_closed_trades([{**POSITION, **fields}], fills)
    return row


def test_partial_fees_need_quantity_coverage_on_both_legs():
    partial = normalize(FILLS[:2])
    assert partial["entry_leg"]["fee_known"] and not partial["exit_leg"]["fee_known"]
    assert not partial["total_fee_known"] and not partial["net_pnl_known"]
    assert partial["entry_leg"]["gross_fee_usd"] == .05
    assert partial["exit_leg"]["gross_fee_usd"] == .022
    for opens in ([], [fill(10, "buy", 4, ".02", 0)]):
        row = normalize(opens + FILLS[1:])
        assert not row["entry_leg"]["fee_known"] and row["exit_leg"]["fee_known"]
        assert not row["total_fee_known"] and not row["net_pnl_known"]

    complete = normalize(FILLS)
    assert complete["total_fee_known"] and complete["net_pnl_known"]
    assert (complete["total_fee_usd"], complete["net_pnl_usd"]) == (.105, 9.895)


@pytest.mark.parametrize("fee", [".105", "0"])
def test_native_fee_and_net_remain_available_when_a_fill_is_missing(fee):
    row = normalize(FILLS[:2], tradeFee=fee, pnl="9.875")
    assert row["total_fee_known"] and row["total_fee_usd"] == float(fee)
    assert row["net_pnl_known"] and row["net_pnl_usd"] == 9.875
    assert row["entry_leg"]["gross_fee_usd"] == .05
    assert not row["exit_leg"]["fee_known"]


def test_incomplete_batch_keeps_its_own_fees():
    first = {**POSITION, "closeId": "4001", "closeSize": 4, "closeTime": START + 1000}
    second = {**POSITION, "closeSize": 6}
    fills = deepcopy(FILLS)
    fills[2]["size"] = 2
    row, = normalize_kucoin_closed_trades([first, second], fills)
    assert not row["total_fee_known"] and not row["net_pnl_known"]
    assert [batch["fee_known"] for batch in row["exit_batches"]] == [True, False]

    row, = normalize_kucoin_closed_trades([first, second], [FILLS[0], FILLS[2]])
    assert [batch["fee_known"] for batch in row["exit_batches"]] == [False, True]
    assert [batch["gross_fee_usd"] for batch in row["exit_batches"]] == [0, .033]


def test_repeated_execution_does_not_complete_the_missing_contracts():
    half = {**FILLS[1], "size": 5}
    row = normalize([FILLS[0], half, dict(half)])
    assert not row["total_fee_known"] and not row["exit_leg"]["fee_known"]
    assert row["exit_leg"]["gross_fee_usd"] == .022
