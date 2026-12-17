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
    GateManualCredentials,
)
from opentradeledger.adapters.gate.accounting import (
    build_gate_fee_matrix_row,
    build_gate_venue_ledger,
    extract_gate_spot_prices,
)
from opentradeledger.adapters.gate.client import GateReadOnlyClient
from opentradeledger.adapters.gate.family_capital import gate_family_capital_flows
from opentradeledger.adapters.gate.family_rebates import prepare_gate_family_rebate_context
from opentradeledger.adapters.gate.subaccounts import is_gate_subaccount_only_error, synced_gate_role
from opentradeledger.adapters.gate.sync import sync_gate_venue
from opentradeledger.core.venue_health import IdentityProbeTransientError, is_transient_upstream_error
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class GateAdapter(BaseExchangeAdapter):
    reports_fiat_buys = True
    subaccounts_alias = "gate_subaccounts"
    subaccount_equity_alias = "gate_subaccount_equity_usd"
    prepare_family_capital_context = gate_family_capital_flows
    prepare_family_rebate_context = staticmethod(prepare_gate_family_rebate_context)
    sync_warning_labels = {
        "copy_trading_probe": ("Gate copy-trading positions could not be read.", "Gate 跟单持仓明细未读取"),
        "wallet_total": (
            "Gate wallet total is unavailable. Equity uses the available account data.",
            "Gate 钱包总余额未读取，总资产按现有账户数据汇总",
        ),
        "spot_account_book": (
            "Gate spot account history could not be read. Deposit, withdrawal and principal records may be incomplete.",
            "Gate 现货资金流水未读取，入金、出金和本金记录可能不完整",
        ),
    }
    meta = AdapterMeta(
        venue_id="gate",
        display_name="Gate",
        display_name_zh="Gate",
        color_token="gate",
        identity_mode="probe",
        requires_passphrase=False,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=False, copy_trading=True, stocks=True, tokenized_stocks=True
        ),
        api_base_url="https://api.gateio.ws/api/v4",
        docs_url="https://www.gate.io/docs/developers/apiv4/",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> GateReadOnlyClient:
        return GateReadOnlyClient(GateManualCredentials(api_key=cred.api_key, api_secret=cred.api_secret))

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            wt = await client.raw_get("/wallet/total_balance")
            total_amt = ((wt or {}).get("total") or {}).get("amount") if isinstance(wt, dict) else None
            out: dict[str, Any] = {"ok": True, "venue_id": self.meta.venue_id, "read_only": True, "has_balance": total_amt is not None}
            try:
                det = await client.raw_get("/account/detail")
                if isinstance(det, dict):
                    uid = _clean_uid_candidate(det.get("user_id"))
                    if uid:
                        out["remote_uid"] = uid
            except Exception as det_exc:
                if is_transient_upstream_error(det_exc):
                    raise IdentityProbeTransientError(str(det_exc)) from det_exc
            if not out.get("remote_uid"):
                try:
                    fut = await client.raw_get("/futures/usdt/accounts")
                    if isinstance(fut, dict):
                        f_uid = _clean_uid_candidate(fut.get("user"))
                        if f_uid:
                            out["remote_uid"] = f_uid
                except Exception as fut_exc:
                    if is_transient_upstream_error(fut_exc):
                        raise IdentityProbeTransientError(str(fut_exc)) from fut_exc
            try:
                subs = await client.raw_get("/sub_accounts")
                if isinstance(subs, list) and any(isinstance(s, dict) and _clean_uid_candidate(s.get("user_id")) for s in subs):
                    out["account_role"] = "master"
            except Exception as sub_exc:
                if is_transient_upstream_error(sub_exc):
                    raise IdentityProbeTransientError(str(sub_exc)) from sub_exc
                if is_gate_subaccount_only_error(sub_exc):
                    out["account_role"] = "subaccount"
            return out
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_gate_venue(client, store, now_s=now_s, force_full=force_full)

    def synced_account_role(self, scope: Any, uid: str, now_s: int) -> str:
        return synced_gate_role(scope, uid, now_s)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        sc = store.venue_scope("gate")
        return bool(sc.get_kv("live_bundle") or sc.count_records("futures_closes") > 0 or sc.count_records("spot_account_book") > 0)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_gate_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None, family_capital: Mapping[str, Any] | None = None) -> VenueLedgerBundle | None:
        return build_gate_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices, family_capital=family_capital)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_gate_fee_matrix_row(bundle, range_trades)
