"""Cross-venue perpetual contract catalog extraction and dynamic classification.

Six exchanges with official futures metadata cache a compact `perp_catalog`
(`{normalized_symbol: canonical_kind}`) every 24h. During dashboard aggregation,
catalogs are merged into a shared base-asset map so coarse venue labels get
regional refinement (HK/KR/JP/TW/CN/Pre-IPO) and venues without category tags
automatically inherit coverage.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from opentradeledger.core.venue_primitives import (
    COMMODITY_BASES,
    PRE_IPO_BASES,
    _is_hk_equity_base,
    classify_perp_stock_or_commodity,
    normalize_contract_symbol,
    perp_category_labels,
)

PERP_CATALOG_KV_KEY = "perp_catalog"
PERP_CATALOG_SYNCED_KV_KEY = "perp_catalog_synced_sec"
PERP_CATALOG_REFRESH_SEC = 86400

_KIND_PRIORITY: dict[str, int] = {
    "STOCK": 10,
    "US_EQUITY": 20,
    "INDEX": 30,
    "COMMODITY": 35,
    "CN_EQUITY": 40,
    "TW_EQUITY": 40,
    "JP_EQUITY": 40,
    "KR_EQUITY": 40,
    "HK_EQUITY": 45,
    "PRE_IPO": 50,
}

# 1-2 char tickers (e.g. ON/OP/AI/M/B/C/F/V) are always guarded; list only >=3 char crypto collisions.
_SHARED_CRYPTO_COLLISIONS: frozenset[str] = frozenset(
    (
        "BTC ETH SOL BNB XRP ADA DOGE AVAX DOT LINK TRX TON SUI APT ARB NEAR UNI ATOM LTC BCH ETC FIL ICP "
        "HBAR VET ALGO AAVE MKR COMP SNX CRV LDO RUNE INJ SEI TIA JUP WIF PEPE SHIB BONK MEME PEOPLE MASK "
        "TRUMP WLD CAT ENA TAO FET GRT SAND MANA AXS GALA IMX ENS STRK ORDI SATS DYDX GMX PYTH JTO ONDO "
        "CAKE SUSHI CHZ FLOW EOS NEO KAVA ROSE ZIL ONE ZEC DASH XMR KSM CFX ACH AR BLUR HOOK MAGIC LRC "
        "BAT ZRX ENJ CELO HOT RVN SC SKL COTI CHR BAND RLC NMR UMA YFI BAL KNC REN BNT OMG GAS ONT IOST "
        "WAVES CORE KAS BGB OKB KCS CRO LEO FTT HYPE"
    ).split()
)

_BINANCE_UNDERLYING_MAP: dict[str, str] = {
    "HK_EQUITY": "HK_EQUITY",
    "KR_EQUITY": "KR_EQUITY",
    "JP_EQUITY": "JP_EQUITY",
    "TW_EQUITY": "TW_EQUITY",
    "CN_EQUITY": "CN_EQUITY",
    "COMMODITY": "COMMODITY",
    "INDEX": "INDEX",
    "EQUITY": "US_EQUITY",
}

_MEXC_PLATE_RULES: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"mc-trade-zone-preipo"}), "PRE_IPO"),
    (frozenset({"mc-trade-zone-hkstocks"}), "HK_EQUITY"),
    (frozenset({"mc-trade-zone-jpstocks"}), "JP_EQUITY"),
    (frozenset({"mc-trade-zone-twstocks"}), "TW_EQUITY"),
    (frozenset({"mc-trade-zone-commodities", "mc-trade-zone-metals", "mc-trade-zone-metalsfutures", "mc-trade-zone-oil"}), "COMMODITY"),
    (frozenset({"mc-trade-zone-stockindex"}), "INDEX"),
    (frozenset({"mc-trade-zone-usstocks"}), "US_EQUITY"),
    (frozenset({"mc-trade-zone-stock"}), "STOCK"),
)

_GATE_TYPE_MAP: dict[str, str] = {
    "metals": "COMMODITY",
    "commodities": "COMMODITY",
    "indices": "INDEX",
    "stocks": "STOCK",
}


def _strip_stock_base(symbol: str) -> str:
    base = normalize_contract_symbol(symbol).split("_")[0]
    return base[:-5] if len(base) > 5 and base.endswith("STOCK") else base


def _norm_kind(kind: Any) -> str:
    k = str(kind or "").strip().upper()
    return k if k in _KIND_PRIORITY else ""


def _iter_rows(payload: Any, key: str = "data") -> Sequence[Any]:
    if isinstance(payload, Mapping):
        val = payload.get(key)
        if isinstance(val, list):
            return val
        return list(payload.values()) if key == "data" and val is None else ()
    if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
        return payload
    return ()


def parse_binance_perp_catalog(exchange_info: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in _iter_rows(exchange_info, "symbols"):
        if not isinstance(row, Mapping) or not row.get("symbol"):
            continue
        ut = str(row.get("underlyingType") or "").strip().upper()
        subtypes = {str(x).strip().lower() for x in (row.get("underlyingSubType") or []) if x}
        ct = str(row.get("contractType") or "").strip().upper()
        if subtypes & {"pre-ipo", "preipo"}:
            kind = "PRE_IPO"
        else:
            kind = _BINANCE_UNDERLYING_MAP.get(ut) or ("STOCK" if ct == "TRADIFI_PERPETUAL" and ut not in ("", "COIN", "FX") else "")
        if kind:
            out[normalize_contract_symbol(str(row["symbol"]))] = kind
    return out


def parse_mexc_perp_catalog(contracts: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in _iter_rows(contracts, "data"):
        if not isinstance(row, Mapping) or not row.get("symbol"):
            continue
        plates = {str(p).strip().lower() for p in (row.get("conceptPlate") or []) if p}
        for match_plates, kind in _MEXC_PLATE_RULES:
            if plates & match_plates:
                out[normalize_contract_symbol(str(row["symbol"]))] = kind
                break
    return out


def parse_gate_perp_catalog(contract_specs: Any) -> dict[str, str]:
    if not isinstance(contract_specs, Mapping):
        return {}
    return {
        normalize_contract_symbol(str(sym)): kind
        for sym, spec in contract_specs.items()
        if isinstance(spec, Mapping) and (kind := _GATE_TYPE_MAP.get(str(spec.get("contract_type") or "").strip().lower()))
    }


def parse_bitget_perp_catalog(contracts: Any) -> dict[str, str]:
    return {
        normalize_contract_symbol(str(row["symbol"])): "STOCK"
        for row in _iter_rows(contracts, "data")
        if isinstance(row, Mapping) and row.get("symbol") and str(row.get("isRwa") or "").strip().upper() == "YES"
    }


def parse_okx_perp_catalog(instruments: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in _iter_rows(instruments, "data"):
        if not isinstance(row, Mapping) or not row.get("instId"):
            continue
        kind = {"3": "STOCK", "4": "COMMODITY"}.get(str(row.get("instCategory") or "").strip())
        if not kind:
            continue
        parts = str(row["instId"]).strip().upper().split("-")
        out[f"{parts[0]}_{parts[1]}" if len(parts) >= 2 else normalize_contract_symbol(parts[0])] = kind
    return out


def parse_bybit_perp_catalog(instruments: Any) -> dict[str, str]:
    rows = instruments.get("result", {}).get("list") if isinstance(instruments, Mapping) and isinstance(instruments.get("result"), Mapping) else _iter_rows(instruments, "list")
    return {
        normalize_contract_symbol(str(row["symbol"])): kind
        for row in (rows or ())
        if isinstance(row, Mapping) and row.get("symbol") and (kind := {"stock": "STOCK", "commodity": "COMMODITY"}.get(str(row.get("symbolType") or "").strip().lower()))
    }


def collect_venue_perp_catalog(scope: Any, adapter_id: str) -> dict[str, str]:
    ad = (adapter_id or "").strip().lower()
    raw = scope.get_kv(PERP_CATALOG_KV_KEY)
    out = {
        normalize_contract_symbol(str(k)): nk
        for k, v in (raw.items() if isinstance(raw, Mapping) else ())
        if (nk := _norm_kind(v))
    }
    fallback: dict[str, str] = {}
    if ad == "gate":
        fallback = parse_gate_perp_catalog(scope.get_kv("contract_specs"))
    elif ad == "mexc":
        fallback = parse_mexc_perp_catalog(scope.get_kv("contract_specs"))
    elif ad == "okx" and isinstance(snap := scope.get_kv("snapshot"), Mapping):
        fallback = parse_okx_perp_catalog(snap.get("instruments"))
    for sym, kind in fallback.items():
        out.setdefault(sym, kind)
    return out


def merge_shared_perp_catalog(venue_catalogs: Sequence[Mapping[str, str]]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for catalog in venue_catalogs:
        if not isinstance(catalog, Mapping):
            continue
        for sym, raw_kind in catalog.items():
            if not (kind := _norm_kind(raw_kind)):
                continue
            for base in {normalize_contract_symbol(str(sym)).split("_")[0], _strip_stock_base(str(sym))}:
                if base and _KIND_PRIORITY[kind] > _KIND_PRIORITY.get(merged.get(base, ""), 0):
                    merged[base] = kind
    return merged


def _safe_shared_base(base: str) -> bool:
    return len(base) >= 3 and base not in _SHARED_CRYPTO_COLLISIONS


def _refine_kind(kind: str, base: str) -> str:
    if kind == "COMMODITY" or base in COMMODITY_BASES:
        return "COMMODITY"
    if kind == "PRE_IPO" or base in PRE_IPO_BASES:
        return "PRE_IPO"
    if kind == "HK_EQUITY" or _is_hk_equity_base(base):
        return "HK_EQUITY"
    if kind == "KR_EQUITY" or base in ("SKHYNIX", "SKHY"):
        return "KR_EQUITY"
    return kind


def resolve_perp_category(
    symbol: str,
    *,
    venue_name_en: str = "",
    venue_name_zh: str = "",
    venue_catalog: Mapping[str, str] | None = None,
    shared_catalog: Mapping[str, str] | None = None,
) -> tuple[bool, str, str]:
    norm_sym = normalize_contract_symbol(symbol)
    base = norm_sym.split("_")[0]
    clean_base = _strip_stock_base(norm_sym)
    if not base:
        return False, "", ""

    v_kind = _norm_kind((venue_catalog or {}).get(norm_sym))
    s_kind = _norm_kind((shared_catalog or {}).get(base) or (shared_catalog or {}).get(clean_base))

    if v_kind:
        effective = s_kind if (v_kind == "STOCK" and s_kind and _KIND_PRIORITY[s_kind] > _KIND_PRIORITY[v_kind]) else v_kind
        return perp_category_labels(_refine_kind(effective, clean_base), venue_name_en, venue_name_zh)

    if s_kind and _safe_shared_base(base) and _safe_shared_base(clean_base):
        return perp_category_labels(_refine_kind(s_kind, clean_base), venue_name_en, venue_name_zh)

    return classify_perp_stock_or_commodity(norm_sym, venue_name_en, venue_name_zh)


def enrich_bundle_stock_perpetuals(
    bundle: Any,
    *,
    venue_name_en: str,
    venue_name_zh: str,
    venue_catalog: Mapping[str, str] | None = None,
    shared_catalog: Mapping[str, str] | None = None,
) -> None:
    from opentradeledger.core.venue_primitives import build_venue_stock_perpetuals

    stocks = getattr(bundle, "stocks", None)
    if stocks is None:
        return

    def _classify(sym: str, vn_en: str, vn_zh: str) -> tuple[bool, str, str]:
        return resolve_perp_category(
            sym, venue_name_en=vn_en, venue_name_zh=vn_zh,
            venue_catalog=venue_catalog, shared_catalog=shared_catalog,
        )

    rebuilt = {
        row["symbol"]: row
        for row in build_venue_stock_perpetuals(
            getattr(bundle, "trades", None) or [],
            venue_id=bundle.venue_id, venue_name=venue_name_en, venue_name_zh=venue_name_zh,
            classifier=_classify,
        )
    }
    merged: dict[str, dict[str, Any]] = {}
    for row in getattr(stocks, "perpetuals", None) or []:
        if not isinstance(row, Mapping) or not row.get("symbol"):
            continue
        sym = str(row["symbol"])
        updated = dict(row)
        if sym in rebuilt:
            updated["category"], updated["category_zh"] = rebuilt[sym]["category"], rebuilt[sym]["category_zh"]
        else:
            is_sc, cat_en, cat_zh = _classify(sym, venue_name_en, venue_name_zh)
            if is_sc:
                updated["category"], updated["category_zh"] = cat_en, cat_zh
        merged[sym] = updated

    for sym, new_row in rebuilt.items():
        merged.setdefault(sym, new_row)
    stocks.perpetuals = [merged[k] for k in sorted(merged)]


async def sync_venue_perp_catalog(
    scope: Any,
    client: Any,
    *,
    now_s: int,
    force: bool = False,
) -> None:
    fetcher = getattr(client, "fetch_perp_catalog", None)
    if not callable(fetcher):
        return
    synced_sec = int(scope.get_kv(PERP_CATALOG_SYNCED_KV_KEY) or 0)
    existing = scope.get_kv(PERP_CATALOG_KV_KEY)
    if not force and isinstance(existing, Mapping) and existing and (now_s - synced_sec < PERP_CATALOG_REFRESH_SEC):
        return
    try:
        catalog = await fetcher()
    except Exception:
        return
    if isinstance(catalog, Mapping) and catalog:
        scope.set_kv(PERP_CATALOG_KV_KEY, dict(catalog))
        scope.set_kv(PERP_CATALOG_SYNCED_KV_KEY, int(now_s))


__all__ = [
    "PERP_CATALOG_KV_KEY",
    "PERP_CATALOG_REFRESH_SEC",
    "PERP_CATALOG_SYNCED_KV_KEY",
    "collect_venue_perp_catalog",
    "enrich_bundle_stock_perpetuals",
    "merge_shared_perp_catalog",
    "parse_binance_perp_catalog",
    "parse_bitget_perp_catalog",
    "parse_bybit_perp_catalog",
    "parse_gate_perp_catalog",
    "parse_mexc_perp_catalog",
    "parse_okx_perp_catalog",
    "resolve_perp_category",
    "sync_venue_perp_catalog",
]
