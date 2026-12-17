"""Register exchange-owned adapters in a stable display order."""

from __future__ import annotations

from opentradeledger.adapters.base import (
    AdapterMeta,
    BaseExchangeAdapter,
)
from opentradeledger.adapters.binance.adapter import BinanceAdapter
from opentradeledger.adapters.bingx.adapter import BingxAdapter
from opentradeledger.adapters.bitget.adapter import BitgetAdapter
from opentradeledger.adapters.bybit.adapter import BybitAdapter
from opentradeledger.adapters.easicoin.adapter import EasiCoinAdapter
from opentradeledger.adapters.gate.adapter import GateAdapter
from opentradeledger.adapters.htx.adapter import HtxAdapter
from opentradeledger.adapters.hyperliquid.adapter import HyperliquidAdapter
from opentradeledger.adapters.kucoin.adapter import KucoinAdapter
from opentradeledger.adapters.mexc.adapter import MexcAdapter
from opentradeledger.adapters.okx.adapter import OkxAdapter


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, BaseExchangeAdapter] = {}

    def register(self, adapter: BaseExchangeAdapter) -> None:
        self._adapters[adapter.meta.venue_id.lower()] = adapter

    def get(self, venue_id: str) -> BaseExchangeAdapter | None:
        return self._adapters.get((venue_id or "").strip().lower())

    def iter_adapters(self) -> list[BaseExchangeAdapter]:
        return list(self._adapters.values())

    def list_all(self) -> list[AdapterMeta]:
        return [adapter.meta for adapter in self._adapters.values()]


def build_default_registry() -> AdapterRegistry:
    registry = AdapterRegistry()
    for adapter in (
        BinanceAdapter(),
        OkxAdapter(),
        BybitAdapter(),
        GateAdapter(),
        BitgetAdapter(),
        MexcAdapter(),
        HyperliquidAdapter(),
        KucoinAdapter(),
        BingxAdapter(),
        HtxAdapter(),
        EasiCoinAdapter(),
    ):
        registry.register(adapter)
    return registry
