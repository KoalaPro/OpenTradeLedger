from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    BaseExchangeAdapter,
    ExchangeCapabilities,
    VenueLedgerBundle,
    VenueSyncOutcome,
)
from opentradeledger.adapters.hyperliquid.accounting import (
    build_hyperliquid_fee_matrix_row,
    build_hyperliquid_venue_ledger,
    extract_hyperliquid_spot_prices,
)
from opentradeledger.adapters.hyperliquid.client import HyperliquidReadOnlyClient
from opentradeledger.adapters.hyperliquid.family import fetch_family as fetch_hyperliquid_family
from opentradeledger.adapters.hyperliquid.sync import sync_hyperliquid_venue
from opentradeledger.core.venue_health import IdentityProbeTransientError, is_transient_upstream_error
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class HyperliquidAdapter(BaseExchangeAdapter):
    family_client_type = HyperliquidReadOnlyClient
    fetch_family = staticmethod(fetch_hyperliquid_family)
    meta = AdapterMeta(
        venue_id="hyperliquid",
        display_name="Hyperliquid",
        display_name_zh="Hyperliquid",
        color_token="hyperliquid",
        auth_mode="wallet_address",
        identity_mode="probe",
        requires_passphrase=False,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=False, copy_trading=False, stocks=True, tokenized_stocks=True
        ),
        api_base_url="https://api.hyperliquid.xyz",
        docs_url="https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> HyperliquidReadOnlyClient:
        return HyperliquidReadOnlyClient(wallet_address=cred.api_key)

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            ch = await client.get_clearinghouse_state()
            ms = ch.get("marginSummary") if isinstance(ch, dict) and isinstance(ch.get("marginSummary"), dict) else {}
            subs: list[dict[str, str]] = []
            try:
                subs = await client.get_subaccounts()
            except Exception as sub_exc:
                if is_transient_upstream_error(sub_exc):
                    raise IdentityProbeTransientError(str(sub_exc)) from sub_exc
            return {
                "ok": True,
                "venue_id": self.meta.venue_id,
                "read_only": True,
                "remote_uid": client.wallet_address,
                "account_role": cred.account_role or ("master" if subs else "wallet"),
                "account_value": float(ms.get("accountValue") or 0.0),
                "subaccounts": subs,
            }
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_hyperliquid_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        return isinstance(store.venue_scope("hyperliquid").get_kv("snapshot"), dict)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_hyperliquid_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_hyperliquid_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_hyperliquid_fee_matrix_row(bundle, range_trades)
