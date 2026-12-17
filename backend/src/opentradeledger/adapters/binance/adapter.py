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
from opentradeledger.adapters.binance.accounting import (
    build_binance_fee_matrix_row,
    build_binance_venue_ledger,
    extract_binance_spot_prices,
)
from opentradeledger.adapters.binance.client import BinanceReadOnlyClient
from opentradeledger.adapters.binance.family import fetch_family as fetch_binance_family
from opentradeledger.adapters.binance.family_rebates import prepare_binance_family_rebate_context
from opentradeledger.adapters.binance.sync import sync_binance_venue
from opentradeledger.adapters.compat_creds import (
    BinanceCredentials,
)
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class BinanceAdapter(BaseExchangeAdapter):
    reports_fiat_buys = True
    prepare_family_rebate_context = staticmethod(prepare_binance_family_rebate_context)
    family_client_type = BinanceReadOnlyClient
    fetch_family = staticmethod(fetch_binance_family)
    meta = AdapterMeta(
        venue_id="binance",
        display_name="Binance",
        display_name_zh="币安",
        color_token="binance",
        identity_mode="probe",
        requires_passphrase=False,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=True, copy_trading=True, stocks=True, tokenized_stocks=True
        ),
        api_base_url="https://papi.binance.com",
        docs_url="https://developers.binance.com/",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> BinanceReadOnlyClient:
        return BinanceReadOnlyClient(BinanceCredentials(api_key=cred.api_key, api_secret=cred.api_secret))

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            account = await client.raw_get("/api/v3/account", [("omitZeroBalances", "true")])
            acct_type = account.get("accountType", "SPOT") if isinstance(account, dict) else "SPOT"
            non_readonly_perms: list[str] = []
            try:
                restr = await client.raw_get("/sapi/v1/account/apiRestrictions")
                if isinstance(restr, dict):
                    if restr.get("enableWithdrawals"):
                        non_readonly_perms.append("withdrawals")
                    if restr.get("enableFutures"):
                        non_readonly_perms.append("futures_trading")
                    if restr.get("enableSpotAndMarginTrading"):
                        non_readonly_perms.append("spot_trading")
            except Exception:
                pass
            out: dict[str, Any] = {
                "ok": True,
                "venue_id": self.meta.venue_id,
                "read_only": len(non_readonly_perms) == 0,
                "account_type": acct_type,
            }
            if isinstance(account, dict):
                uid = _clean_uid_candidate(account.get("uid"))
                if uid:
                    out["remote_uid"] = uid
            if non_readonly_perms:
                out["permission_warning"] = (
                    f"API key has write permissions enabled ({', '.join(non_readonly_perms)}); "
                    "OpenTradeLedger enforces GET-only locally, but restricting the key to Read-Only on Binance is recommended."
                )
                out["permission_warning_zh"] = (
                    f"检测到该 API Key 开启了非只读权限（{', '.join(non_readonly_perms)}）。"
                    "虽然本程序本地强制拦截一切非 GET 请求，仍建议在交易所后台仅勾选「只读」权限。"
                )
            return out
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_binance_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        sc = store.venue_scope("binance")
        return bool(sc.get_kv("live_bundle") or sc.count_records("fills") > 0 or sc.count_records("income") > 0)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_binance_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_binance_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_binance_fee_matrix_row(bundle, range_trades)
