from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    BaseExchangeAdapter,
    ExchangeCapabilities,
    VenueLedgerBundle,
    VenueSyncOutcome,
)
from opentradeledger.adapters.compat_creds import (
    EasiCoinCredentials,
)
from opentradeledger.adapters.easicoin.accounting import (
    build_easicoin_fee_matrix_row,
    build_easicoin_venue_ledger,
    extract_easicoin_spot_prices,
)
from opentradeledger.adapters.easicoin.client import EasiCoinReadOnlyClient
from opentradeledger.adapters.easicoin.sync import sync_easicoin_venue
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class EasiCoinAdapter(BaseExchangeAdapter):
    meta = AdapterMeta(
        venue_id="easicoin",
        display_name="EasiCoin",
        display_name_zh="易币",
        color_token="easicoin",
        identity_mode="sync_bound",
        requires_passphrase=False,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=False, copy_trading=True, stocks=False, tokenized_stocks=True
        ),
        api_base_url="https://api.easicoin.io",
        docs_url="https://www.easicoin.io/",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> EasiCoinReadOnlyClient:
        return EasiCoinReadOnlyClient(EasiCoinCredentials(api_key=cred.api_key, api_secret=cred.api_secret))

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            bal = await client.raw_get("/futures/private/v1/account/balance")
            return {"ok": True, "venue_id": self.meta.venue_id, "read_only": True, "status": "ok" if bal is not None else "empty"}
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_easicoin_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        sc = store.venue_scope("easicoin")
        return bool(
            sc.get_kv("live_bundle") or sc.get_kv("account_uid")
            or any(sc.count_records(stream) for stream in ("closed_pnl", "fills", "orders", "transfers"))
        )

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_easicoin_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_easicoin_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_easicoin_fee_matrix_row(bundle, range_trades)
