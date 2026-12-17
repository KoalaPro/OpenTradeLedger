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
from opentradeledger.adapters.okx.accounting import (
    build_okx_fee_matrix_row,
    build_okx_venue_ledger,
    extract_okx_spot_prices,
)
from opentradeledger.adapters.okx.client import OkxReadOnlyClient
from opentradeledger.adapters.okx.family import attach_peer_receipts as attach_okx_receipts
from opentradeledger.adapters.okx.family import fetch_family as fetch_okx_family
from opentradeledger.adapters.okx.sync import sync_okx_venue
from opentradeledger.core.venue_health import IdentityProbeTransientError, is_transient_upstream_error
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class OkxAdapter(BaseExchangeAdapter):
    reports_fiat_buys = True
    family_client_type = OkxReadOnlyClient
    fetch_family = staticmethod(fetch_okx_family)
    attach_peer_receipts = staticmethod(attach_okx_receipts)
    meta = AdapterMeta(
        venue_id="okx",
        display_name="OKX",
        display_name_zh="OKX",
        color_token="okx",
        identity_mode="probe",
        requires_passphrase=True,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=True, copy_trading=True, stocks=True, tokenized_stocks=True
        ),
        api_base_url="https://www.okx.com",
        docs_url="https://www.okx.com/docs-v5/en/",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> OkxReadOnlyClient:
        return OkxReadOnlyClient(api_key=cred.api_key, api_secret=cred.api_secret, passphrase=cred.passphrase)

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            balances = await client.get_account_balance()
            out: dict[str, Any] = {
                "ok": True,
                "venue_id": self.meta.venue_id,
                "read_only": True,
                "balances_count": len(balances),
            }
            try:
                cfg_rows = await client.request_readonly("GET", "/api/v5/account/config")
                if isinstance(cfg_rows, list) and cfg_rows and isinstance(cfg_rows[0], dict):
                    cfg = cfg_rows[0]
                    uid = _clean_uid_candidate(cfg.get("uid"))
                    main_uid = _clean_uid_candidate(cfg.get("mainUid"))
                    if uid:
                        out["remote_uid"] = uid
                        if main_uid:
                            out["account_role"] = "subaccount" if uid != main_uid else "master"
            except Exception as cfg_exc:
                if is_transient_upstream_error(cfg_exc):
                    raise IdentityProbeTransientError(str(cfg_exc)) from cfg_exc
            return out
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_okx_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        return isinstance(store.venue_scope("okx").get_kv("snapshot"), dict)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_okx_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_okx_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_okx_fee_matrix_row(bundle, range_trades)
