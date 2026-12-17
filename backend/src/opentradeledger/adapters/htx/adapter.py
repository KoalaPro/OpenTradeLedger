from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Sequence

from opentradeledger.adapters.base import (
    AdapterMeta,
    BaseExchangeAdapter,
    ExchangeCapabilities,
    VenueLedgerBundle,
    VenueSyncOutcome,
    _clean_uid_candidate,
)
from opentradeledger.adapters.htx.accounting import (
    build_htx_fee_matrix_row,
    build_htx_venue_ledger,
    extract_htx_spot_prices,
)
from opentradeledger.adapters.htx.client import HtxReadOnlyClient
from opentradeledger.adapters.htx.family import fetch_family as fetch_htx_family
from opentradeledger.adapters.htx.sync import sync_htx_venue
from opentradeledger.core.venue_health import IdentityProbeTransientError, is_transient_upstream_error
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class HtxAdapter(BaseExchangeAdapter):
    family_client_type = HtxReadOnlyClient
    fetch_family = staticmethod(fetch_htx_family)
    meta = AdapterMeta(
        venue_id="htx",
        display_name="HTX",
        display_name_zh="火币 HTX",
        color_token="htx",
        identity_mode="probe",
        requires_passphrase=False,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=True, copy_trading=True, stocks=False, tokenized_stocks=True
        ),
        api_base_url="https://api.hbdm.com",
        docs_url="https://www.htx.com/en-us/opend/newApiPages/",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> HtxReadOnlyClient:
        return HtxReadOnlyClient(api_key=cred.api_key, api_secret=cred.api_secret)

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            try:
                sw = await client.get_swap_accounts()
                count = len(sw)
            except Exception as sw_exc:
                if is_transient_upstream_error(sw_exc):
                    raise
                sp = await client.get_spot_balances()
                count = len(sp)
            ident: dict[str, str] = {}
            try:
                ident = await client.get_identity()
            except Exception as id_exc:
                if is_transient_upstream_error(id_exc):
                    raise IdentityProbeTransientError(str(id_exc)) from id_exc
            out: dict[str, Any] = {"ok": True, "venue_id": self.meta.venue_id, "read_only": True, "accounts": count}
            h_uid = _clean_uid_candidate(ident.get("remote_uid"))
            if h_uid:
                out["remote_uid"] = h_uid
            if ident.get("account_role"):
                out["account_role"] = ident["account_role"]
            return out
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_htx_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        return isinstance(store.venue_scope("htx").get_kv("snapshot"), dict)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_htx_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_htx_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_htx_fee_matrix_row(bundle, range_trades)
