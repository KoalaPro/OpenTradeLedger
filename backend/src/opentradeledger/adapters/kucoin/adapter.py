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
from opentradeledger.adapters.kucoin.accounting import (
    build_kucoin_fee_matrix_row,
    build_kucoin_venue_ledger,
    extract_kucoin_spot_prices,
)
from opentradeledger.adapters.kucoin.client import KucoinReadOnlyClient
from opentradeledger.adapters.kucoin.family import fetch_family as fetch_kucoin_family
from opentradeledger.adapters.kucoin.sync import sync_kucoin_venue
from opentradeledger.core.venue_health import IdentityProbeTransientError, is_transient_upstream_error
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class KucoinAdapter(BaseExchangeAdapter):
    family_client_type = KucoinReadOnlyClient
    fetch_family = staticmethod(fetch_kucoin_family)
    meta = AdapterMeta(
        venue_id="kucoin",
        display_name="KuCoin",
        display_name_zh="KuCoin",
        color_token="kucoin",
        identity_mode="probe",
        requires_passphrase=True,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=True, copy_trading=False, stocks=False, tokenized_stocks=True
        ),
        api_base_url="https://api-futures.kucoin.com",
        docs_url="https://www.kucoin.com/docs-new/introduction",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> KucoinReadOnlyClient:
        return KucoinReadOnlyClient(api_key=cred.api_key, api_secret=cred.api_secret, passphrase=cred.passphrase)

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            try:
                ov = await client.get_futures_overview("USDT")
                has_eq = ov.get("accountEquity") is not None
            except Exception as fut_exc:
                fut_low = str(fut_exc).lower()
                if is_transient_upstream_error(fut_exc) or any(
                    c in fut_low for c in ("400001", "400003", "400004", "400005", "400006", "400007", "http 401")
                ):
                    raise
                accts = await client.get_spot_accounts()
                has_eq = isinstance(accts, list)
            out: dict[str, Any] = {"ok": True, "venue_id": self.meta.venue_id, "read_only": True, "has_balance": has_eq}
            key_info: dict[str, Any] = {}
            try:
                key_info = await client.get_api_key_info()
            except Exception as k_exc:
                if is_transient_upstream_error(k_exc):
                    raise IdentityProbeTransientError(str(k_exc)) from k_exc
            uinfo: dict[str, Any] = {}
            try:
                uinfo = await client.get_user_info()
            except Exception as u_exc:
                if is_transient_upstream_error(u_exc):
                    raise IdentityProbeTransientError(str(u_exc)) from u_exc
            raw_uid = (
                _clean_uid_candidate(key_info.get("uid"))
                or _clean_uid_candidate(key_info.get("userId"))
                or _clean_uid_candidate(uinfo.get("uid"))
                or _clean_uid_candidate(uinfo.get("userId"))
            )
            if raw_uid:
                out["remote_uid"] = raw_uid
                if isinstance(key_info.get("isMaster"), bool):
                    out["account_role"] = "master" if key_info["isMaster"] else "subaccount"
                elif key_info.get("subName") or uinfo.get("isSub") or uinfo.get("parentUid"):
                    out["account_role"] = "subaccount"
                else:
                    out["account_role"] = "master"
            perms = str(key_info.get("permission") or "")
            if any(tok in perms for tok in ("Trade", "Transfer", "Withdraw", "Earn")):
                out["read_only"] = False
                out["permission_warning"] = (
                    f"API key has write permissions enabled ({perms}); "
                    "OpenTradeLedger enforces GET-only locally, but restricting to General/Read-Only on KuCoin is recommended."
                )
                out["permission_warning_zh"] = (
                    f"检测到该 KuCoin API Key 含非只读权限（{perms}）。"
                    "虽然本程序本地强制拦截一切非 GET 请求，仍建议仅保留 General 查询权限。"
                )
            return out
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_kucoin_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        return isinstance(store.venue_scope("kucoin").get_kv("snapshot"), dict)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_kucoin_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_kucoin_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_kucoin_fee_matrix_row(bundle, range_trades)
