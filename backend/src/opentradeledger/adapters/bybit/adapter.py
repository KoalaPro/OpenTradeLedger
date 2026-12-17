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
from opentradeledger.adapters.bybit.accounting import (
    build_bybit_fee_matrix_row,
    build_bybit_venue_ledger,
    extract_bybit_spot_prices,
)
from opentradeledger.adapters.bybit.client import BybitReadOnlyClient
from opentradeledger.adapters.bybit.family import fetch_family as fetch_bybit_family
from opentradeledger.adapters.bybit.sync import sync_bybit_venue
from opentradeledger.core.venue_health import IdentityProbeTransientError, is_transient_upstream_error
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class BybitAdapter(BaseExchangeAdapter):
    family_client_type = BybitReadOnlyClient
    fetch_family = staticmethod(fetch_bybit_family)
    meta = AdapterMeta(
        venue_id="bybit",
        display_name="Bybit",
        display_name_zh="Bybit",
        color_token="bybit",
        identity_mode="probe",
        requires_passphrase=False,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=True, copy_trading=True, stocks=True, tokenized_stocks=True
        ),
        api_base_url="https://api.bybit.com",
        docs_url="https://bybit-exchange.github.io/docs/v5/intro",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> BybitReadOnlyClient:
        return BybitReadOnlyClient(api_key=cred.api_key, api_secret=cred.api_secret)

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            wallet = await client.get_wallet_balance("UNIFIED")
            out: dict[str, Any] = {
                "ok": True,
                "venue_id": self.meta.venue_id,
                "read_only": True,
                "accounts": len(wallet.get("list") or []),
            }
            try:
                key_info = await client.get_api_key_info()
                if isinstance(key_info, dict):
                    uid = _clean_uid_candidate(key_info.get("userID"))
                    if uid:
                        out["remote_uid"] = uid
                    is_master = key_info.get("isMaster")
                    if isinstance(is_master, bool):
                        out["account_role"] = "master" if is_master else "subaccount"
                    if str(key_info.get("readOnly", "1")) == "0":
                        out["read_only"] = False
                        out["permission_warning"] = (
                            "API key has Read-Write permissions on Bybit; "
                            "OpenTradeLedger enforces GET-only locally, but Read-Only keys are recommended."
                        )
                        out["permission_warning_zh"] = (
                            "检测到该 Bybit API Key 为读写权限。虽然本程序本地强制拦截一切非 GET 请求，仍建议仅开启只读权限。"
                        )
            except Exception as key_exc:
                if is_transient_upstream_error(key_exc):
                    raise IdentityProbeTransientError(str(key_exc)) from key_exc
            return out
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_bybit_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        return isinstance(store.venue_scope("bybit").get_kv("snapshot"), dict)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_bybit_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_bybit_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_bybit_fee_matrix_row(bundle, range_trades)
