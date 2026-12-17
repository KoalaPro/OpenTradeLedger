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
from opentradeledger.adapters.compat_creds import (
    MexcCredentials,
)
from opentradeledger.adapters.mexc.accounting import (
    build_mexc_fee_matrix_row,
    build_mexc_venue_ledger,
    extract_mexc_spot_prices,
)
from opentradeledger.adapters.mexc.client import MexcReadOnlyClient
from opentradeledger.adapters.mexc.family import fetch_family as fetch_mexc_family
from opentradeledger.adapters.mexc.sync import sync_mexc_venue
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class MexcAdapter(BaseExchangeAdapter):
    family_client_type = MexcReadOnlyClient
    fetch_family = staticmethod(fetch_mexc_family)
    meta = AdapterMeta(
        venue_id="mexc",
        display_name="MEXC",
        display_name_zh="MEXC",
        color_token="mexc",
        identity_mode="probe",
        requires_passphrase=False,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=True, copy_trading=True, stocks=True, tokenized_stocks=True
        ),
        api_base_url="https://api.mexc.com",
        docs_url="https://mexcdevelop.github.io/apidocs/spot_v3_en/",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> MexcReadOnlyClient:
        return MexcReadOnlyClient(MexcCredentials(api_key=cred.api_key, api_secret=cred.api_secret))

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            account = await client.spot_request("GET", "/api/v3/account", signed=True)
            balances = account.get("balances") if isinstance(account, dict) else []
            out: dict[str, Any] = {"ok": True, "venue_id": self.meta.venue_id, "read_only": True, "balances": len(balances or [])}
            uid = _clean_uid_candidate(account.get("uid")) if isinstance(account, dict) else ""
            if not uid:
                identity = await client.spot_request("GET", "/api/v3/uid", signed=True)
                if isinstance(identity, dict):
                    uid = _clean_uid_candidate(identity.get("uid") or identity.get("UID"))
            if uid.isdecimal() and int(uid) > 0:
                out["remote_uid"] = uid
            return out
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_mexc_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        sc = store.venue_scope("mexc")
        return bool(sc.get_kv("live_bundle") or sc.count_records("positions_history") > 0 or sc.count_records("transfers") > 0)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_mexc_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_mexc_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_mexc_fee_matrix_row(bundle, range_trades)
