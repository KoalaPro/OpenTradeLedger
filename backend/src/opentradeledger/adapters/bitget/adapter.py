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
from opentradeledger.adapters.bitget.accounting import (
    build_bitget_fee_matrix_row,
    build_bitget_venue_ledger,
    extract_bitget_spot_prices,
)
from opentradeledger.adapters.bitget.client import BitgetReadOnlyClient
from opentradeledger.adapters.bitget.family import fetch_family as fetch_bitget_family
from opentradeledger.adapters.bitget.sync import sync_bitget_venue
from opentradeledger.adapters.compat_creds import (
    BitgetCredentials,
)
from opentradeledger.core.venue_health import IdentityProbeTransientError, is_transient_upstream_error
from opentradeledger.security.vault import ExchangeCredentialRecord

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore


class BitgetAdapter(BaseExchangeAdapter):
    family_client_type = BitgetReadOnlyClient
    fetch_family = staticmethod(fetch_bitget_family)
    meta = AdapterMeta(
        venue_id="bitget",
        display_name="Bitget",
        display_name_zh="Bitget",
        color_token="bitget",
        identity_mode="probe",
        requires_passphrase=True,
        capabilities=ExchangeCapabilities(
            futures=True, rebates=True, token_discount=True, copy_trading=True, stocks=True, tokenized_stocks=True
        ),
        api_base_url="https://api.bitget.com",
        docs_url="https://www.bitget.com/api-doc/common/intro",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> BitgetReadOnlyClient:
        return BitgetReadOnlyClient(
            BitgetCredentials(api_key=cred.api_key, api_secret=cred.api_secret, passphrase=cred.passphrase)
        )

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            try:
                assets = await client.get("/api/v3/account/assets")
                mode = "UTA"
            except Exception as uta_exc:
                uta_low = str(uta_exc).lower()
                if is_transient_upstream_error(uta_exc) or any(
                    tok in uta_low
                    for tok in (
                        "40012",
                        "40009",
                        "400172",
                        "40014",
                        "40002",
                        "40006",
                        "40008",
                        "passphrase",
                        "signature",
                        "http 401",
                    )
                ):
                    raise
                try:
                    assets = await client.get("/api/v2/spot/account/assets")
                except Exception as v2_exc:
                    if "read-only violation" in str(v2_exc).lower():
                        assets = await client.get("/api/v2/account/all-account-balance")
                    else:
                        raise
                mode = "CLASSIC"
            count = len(assets) if isinstance(assets, list) else (1 if isinstance(assets, dict) else 0)
            out: dict[str, Any] = {"ok": True, "venue_id": self.meta.venue_id, "read_only": True, "account_mode": mode, "assets": count}
            try:
                info = await client.get("/api/v2/spot/account/info")
                if isinstance(info, dict):
                    uid = _clean_uid_candidate(info.get("userId"))
                    parent_id = _clean_uid_candidate(info.get("parentId"))
                    if uid:
                        out["remote_uid"] = uid
                        out["account_role"] = "subaccount" if (parent_id and parent_id != uid) else "master"
            except Exception as info_exc:
                if is_transient_upstream_error(info_exc):
                    raise IdentityProbeTransientError(str(info_exc)) from info_exc
            if mode == "UTA" and not out.get("remote_uid"):
                settings = await client.get("/api/v3/account/settings")
                if isinstance(settings, dict):
                    uid = _clean_uid_candidate(settings.get("uid") or settings.get("userId"))
                    if uid.isdecimal() and int(uid) > 0:
                        out["remote_uid"] = uid
                        if "parentId" in settings:
                            parent = _clean_uid_candidate(settings["parentId"])
                            out["account_role"] = "subaccount" if parent and parent != uid else "master"
            return out
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()

    async def sync_venue(self, client: Any, store: "LedgerStore", *, now_s: int, force_full: bool = False) -> VenueSyncOutcome:
        return await sync_bitget_venue(client, store, now_s=now_s, force_full=force_full)

    def has_venue_data(self, store: "LedgerStore") -> bool:
        sc = store.venue_scope("bitget")
        return bool(sc.get_kv("live_bundle") or sc.count_records("positions_history") > 0 or sc.count_records("bills") > 0)

    def extract_spot_prices(self, store: "LedgerStore") -> dict[str, float]:
        return extract_bitget_spot_prices(store)

    def build_venue_ledger(self, store: "LedgerStore", *, journals: Mapping[str, Mapping[str, Any]], now_s: float, global_spot_prices: Mapping[str, float] | None = None) -> VenueLedgerBundle | None:
        return build_bitget_venue_ledger(store, self.meta, journals=journals, now_s=now_s, global_spot_prices=global_spot_prices)

    def build_fee_matrix_row(self, bundle: VenueLedgerBundle, range_trades: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        return build_bitget_fee_matrix_row(bundle, range_trades)
