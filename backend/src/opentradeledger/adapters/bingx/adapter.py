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
from opentradeledger.adapters.bingx.accounting import (
    build_bingx_fee_matrix_row,
    build_bingx_venue_ledger,
    extract_bingx_spot_prices,
)
from opentradeledger.adapters.bingx.client import BingxReadOnlyClient
from opentradeledger.adapters.bingx.family import fetch_family as fetch_bingx_family
from opentradeledger.adapters.bingx.sync import sync_bingx_venue
from opentradeledger.core.venue_health import IdentityProbeTransientError, is_transient_upstream_error
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class BingxAdapter(BaseExchangeAdapter):
    family_client_type = BingxReadOnlyClient
    fetch_family = staticmethod(fetch_bingx_family)
    meta = AdapterMeta(
        venue_id="bingx",
        display_name="BingX",
        display_name_zh="BingX",
        color_token="bingx",
        identity_mode="probe",
        requires_passphrase=False,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=False, copy_trading=True, stocks=True, tokenized_stocks=True
        ),
        api_base_url="https://open-api.bingx.com",
        docs_url="https://bingx-api.github.io/docs/",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> BingxReadOnlyClient:
        return BingxReadOnlyClient(api_key=cred.api_key, api_secret=cred.api_secret)

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            bals = await client.get_swap_balance()
            out: dict[str, Any] = {"ok": True, "venue_id": self.meta.venue_id, "read_only": True, "accounts": len(bals)}
            try:
                uid = _clean_uid_candidate(await client.get_uid())
                if uid:
                    out["remote_uid"] = uid
            except Exception as uid_exc:
                if is_transient_upstream_error(uid_exc):
                    raise IdentityProbeTransientError(str(uid_exc)) from uid_exc
            try:
                subs = await client.request_readonly("GET", "/openApi/subAccount/v1/list", {"page": 1, "limit": 1})
                if isinstance(subs, (dict, list)):
                    out["account_role"] = "master"
            except Exception as sub_exc:
                if is_transient_upstream_error(sub_exc):
                    raise IdentityProbeTransientError(str(sub_exc)) from sub_exc
                msg = str(sub_exc).lower()
                if any(tok in msg for tok in ("sub", "master", "parent", "permission")):
                    out["account_role"] = "subaccount"
            return out
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_bingx_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        return isinstance(store.venue_scope("bingx").get_kv("snapshot"), dict)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_bingx_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_bingx_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_bingx_fee_matrix_row(bundle, range_trades)
