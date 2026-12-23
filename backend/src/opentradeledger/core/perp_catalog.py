"""Cross-venue perpetual contract catalog extraction and dynamic stock/commodity classification.

Each exchange adapter with official futures metadata caches a compact
`perp_catalog` mapping (`{normalized_symbol: canonical_kind}`) once per 24h.
During dashboard aggregation, all synced catalogs are merged into a shared
base-asset map so venues with coarse labels (Gate/Bitget/OKX/Bybit) get refined
regional labels (HK/KR/JP/TW/CN/Pre-IPO) and venues without official category
metadata (EasiCoin/KuCoin/BingX/HTX/Hyperliquid) automatically inherit coverage.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from opentradeledger.core.venue_primitives import (
    COMMODITY_BASES,
    HK_EQUITY_BASES,
    PRE_IPO_BASES,
    _is_hk_equity_base,
    classify_perp_stock_or_commodity,
    normalize_contract_symbol,
)

PERP_CATALOG_KV_KEY = "perp_catalog"
PERP_CATALOG_SYNCED_KV_KEY = "perp_catalog_synced_sec"
PERP_CATALOG_REFRESH_SEC = 86400

# Canonical kinds ordered by specificity (higher wins when merging across venues).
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

# Crypto symbols that collide with stock/ETF tickers on some venues.
# Never promote these via cross-venue shared fallback when a venue has no official tag.
_SHARED_CRYPTO_COLLISIONS: frozenset[str] = frozenset(
    {
        "BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "AVAX", "DOT", "LINK",
        "TRX", "TON", "SUI", "APT", "ARB", "OP", "ON", "NEAR", "UNI", "ATOM",
        "LTC", "BCH", "ETC", "FIL", "ICP", "HBAR", "VET", "ALGO", "AAVE", "MKR",
        "COMP", "SNX", "CRV", "LDO", "RUNE", "INJ", "SEI", "TIA", "JUP", "WIF",
        "PEPE", "SHIB", "BONK", "FLOKI", "MEME", "PEOPLE", "MASK", "TRUMP", "WLD",
        "PENGU", "VIRTUAL", "AI", "CAT", "M", "S", "B", "C", "D", "F", "G", "H",
        "V", "W", "X", "A", "T", "K", "O", "R", "U", "Z", "ENA", "EIGEN", "PENDLE",
        "TAO", "RENDER", "FET", "GRT", "SAND", "MANA", "AXS", "GALA", "IMX", "ENS",
        "STRK", "ZK", "ORDI", "SATS", "DYDX", "GMX", "PYTH", "JTO", "W", "ONDO",
        "CAKE", "SUSHI", "1INCH", "CHZ", "FLOW", "THETA", "EGLD", "XTZ", "EOS",
        "NEO", "IOTA", "KAVA", "ROSE", "ZIL", "ONE", "QTUM", "ZEC", "DASH", "XMR",
        "KSM", "CFX", "ACH", "AGIX", "OCEAN", "AR", "BLUR", "ID", "HOOK", "MAGIC",
        "RDNT", "SSV", "LRC", "BAT", "ZRX", "ENJ", "ANKR", "CELO", "HOT", "RVN",
        "SC", "STORJ", "SKL", "COTI", "CHR", "BAND", "RLC", "NMR", "API3", "UMA",
        "YFI", "BAL", "KNC", "REN", "BNT", "OMG", "BICO", "GAS", "ONT", "IOST",
        "ICX", "WAVES", "LSK", "STEEM", "HIVE", "KLAY", "KAIA", "CORE", "KAS",
        "BGB", "GT", "OKB", "MX", "HT", "KCS", "CRO", "LEO", "FTT", "HYPE",
    }
)


def _strip_stock_base(symbol: str) -> str:
    base = normalize_contract_symbol(symbol).split("_")[0].strip().upper()
    if len(base) > 5 and base.endswith("STOCK"):
        return base[:-5]
    return base


def _norm_kind(kind: str) -> str:
    k = (kind or "").strip().upper()
    return k if k in _KIND_PRIORITY else ""


def parse_binance_perp_catalog(exchange_info: Any) -> dict[str, str]:
    """Parse `/fapi/v1/exchangeInfo` into `{symbol_norm: canonical_kind}`."""
    if not isinstance(exchange_info, Mapping):
        return {}
    syms = exchange_info.get("symbols")
    if not isinstance(syms, list):
        return {}
    out: dict[str, str] = {}
    for row in syms:
        if not isinstance(row, Mapping):
            continue
        raw_sym = str(row.get("symbol") or "").strip().upper()
        if not raw_sym:
            continue
        ut = str(row.get("underlyingType") or "").strip().upper()
        subtypes = {str(x).strip().lower() for x in (row.get("underlyingSubType") or []) if x}
        ct = str(row.get("contractType") or "").strip().upper()

        kind = ""
        if "pre-ipo" in subtypes or "preipo" in subtypes:
            kind = "PRE_IPO"
        elif ut == "HK_EQUITY":
            kind = "HK_EQUITY"
        elif ut == "KR_EQUITY":
            kind = "KR_EQUITY"
        elif ut == "JP_EQUITY":
            kind = "JP_EQUITY"
        elif ut == "TW_EQUITY":
            kind = "TW_EQUITY"
        elif ut == "CN_EQUITY":
            kind = "CN_EQUITY"
        elif ut == "COMMODITY":
            kind = "COMMODITY"
        elif ut == "INDEX":
            kind = "INDEX"
        elif ut == "EQUITY":
            kind = "US_EQUITY"
        elif ct == "TRADIFI_PERPETUAL" and ut not in ("", "COIN", "FX"):
            kind = "STOCK"

        if kind:
            out[normalize_contract_symbol(raw_sym)] = kind
    return out


def parse_mexc_perp_catalog(contracts: Any) -> dict[str, str]:
    """Parse MEXC `/api/v1/contract/detail` list or dict into `{symbol_norm: canonical_kind}`."""
    rows: Sequence[Any]
    if isinstance(contracts, Mapping):
        data = contracts.get("data")
        rows = data if isinstance(data, list) else list(contracts.values())
    elif isinstance(contracts, Sequence) and not isinstance(contracts, (str, bytes)):
        rows = contracts
    else:
        return {}

    out: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw_sym = str(row.get("symbol") or "").strip().upper()
        if not raw_sym:
            continue
        plates = {str(p).strip().lower() for p in (row.get("conceptPlate") or []) if p}
        kind = ""
        if "mc-trade-zone-preipo" in plates:
            kind = "PRE_IPO"
        elif "mc-trade-zone-hkstocks" in plates:
            kind = "HK_EQUITY"
        elif "mc-trade-zone-jpstocks" in plates:
            kind = "JP_EQUITY"
        elif "mc-trade-zone-twstocks" in plates:
            kind = "TW_EQUITY"
        elif plates & {"mc-trade-zone-commodities", "mc-trade-zone-metals", "mc-trade-zone-metalsfutures", "mc-trade-zone-oil"}:
            kind = "COMMODITY"
        elif "mc-trade-zone-stockindex" in plates:
            kind = "INDEX"
        elif "mc-trade-zone-usstocks" in plates:
            kind = "US_EQUITY"
        elif "mc-trade-zone-stock" in plates:
            kind = "STOCK"

        if kind:
            out[normalize_contract_symbol(raw_sym)] = kind
    return out


def parse_gate_perp_catalog(contract_specs: Any) -> dict[str, str]:
    """Parse Gate `contract_specs` dict into `{symbol_norm: canonical_kind}`."""
    if not isinstance(contract_specs, Mapping):
        return {}
    out: dict[str, str] = {}
    for sym, spec in contract_specs.items():
        if not isinstance(spec, Mapping):
            continue
        ct = str(spec.get("contract_type") or "").strip().lower()
        kind = ""
        if ct in ("metals", "commodities"):
            kind = "COMMODITY"
        elif ct == "indices":
            kind = "INDEX"
        elif ct == "stocks":
            kind = "STOCK"
        if kind:
            out[normalize_contract_symbol(str(sym))] = kind
    return out


def parse_bitget_perp_catalog(contracts: Any) -> dict[str, str]:
    """Parse Bitget `/api/v2/mix/market/contracts` rows into `{symbol_norm: canonical_kind}`."""
    rows = contracts.get("data") if isinstance(contracts, Mapping) else contracts
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return {}
    out: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("isRwa") or "").strip().upper() != "YES":
            continue
        raw_sym = str(row.get("symbol") or "").strip().upper()
        if raw_sym:
            out[normalize_contract_symbol(raw_sym)] = "STOCK"
    return out


def parse_okx_perp_catalog(instruments: Any) -> dict[str, str]:
    """Parse OKX `/api/v5/public/instruments` rows into `{symbol_norm: canonical_kind}`."""
    rows = instruments.get("data") if isinstance(instruments, Mapping) else instruments
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return {}
    out: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        cat = str(row.get("instCategory") or "").strip()
        if cat == "3":
            kind = "STOCK"
        elif cat == "4":
            kind = "COMMODITY"
        else:
            continue
        inst_id = str(row.get("instId") or "").strip().upper()
        if not inst_id:
            continue
        parts = inst_id.split("-")
        sym = f"{parts[0]}_{parts[1]}" if len(parts) >= 2 else normalize_contract_symbol(inst_id)
        out[sym] = kind
    return out


def parse_bybit_perp_catalog(instruments: Any) -> dict[str, str]:
    """Parse Bybit `/v5/market/instruments-info` rows into `{symbol_norm: canonical_kind}`."""
    if isinstance(instruments, Mapping):
        res = instruments.get("result")
        rows = res.get("list") if isinstance(res, Mapping) else instruments.get("list")
    else:
        rows = instruments
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return {}
    out: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        st = str(row.get("symbolType") or "").strip().lower()
        if st == "stock":
            kind = "STOCK"
        elif st == "commodity":
            kind = "COMMODITY"
        else:
            continue
        raw_sym = str(row.get("symbol") or "").strip().upper()
        if raw_sym:
            out[normalize_contract_symbol(raw_sym)] = kind
    return out


def collect_venue_perp_catalog(scope: Any, adapter_id: str) -> dict[str, str]:
    """Read a venue partition's cached `perp_catalog` (with legacy KV fallbacks)."""
    ad = (adapter_id or "").strip().lower()
    raw = scope.get_kv(PERP_CATALOG_KV_KEY)
    out: dict[str, str] = {}
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            nk = _norm_kind(str(v))
            if nk:
                out[normalize_contract_symbol(str(k))] = nk
    if ad == "gate":
        specs = scope.get_kv("contract_specs")
        for sym, kind in parse_gate_perp_catalog(specs).items():
            out.setdefault(sym, kind)
    elif ad == "mexc":
        specs = scope.get_kv("contract_specs")
        for sym, kind in parse_mexc_perp_catalog(specs).items():
            out.setdefault(sym, kind)
    elif ad == "okx":
        snap = scope.get_kv("snapshot")
        if isinstance(snap, Mapping):
            for sym, kind in parse_okx_perp_catalog(snap.get("instruments")).items():
                out.setdefault(sym, kind)
    return out


def merge_shared_perp_catalog(venue_catalogs: Sequence[Mapping[str, str]]) -> dict[str, str]:
    """Merge per-venue catalogs into a shared `{base: canonical_kind}` map (highest specificity wins)."""
    merged: dict[str, str] = {}
    for catalog in venue_catalogs:
        if not isinstance(catalog, Mapping):
            continue
        for sym, raw_kind in catalog.items():
            kind = _norm_kind(str(raw_kind))
            if not kind:
                continue
            for base in {normalize_contract_symbol(str(sym)).split("_")[0], _strip_stock_base(str(sym))}:
                if not base:
                    continue
                prev = merged.get(base)
                if not prev or _KIND_PRIORITY[kind] > _KIND_PRIORITY[prev]:
                    merged[base] = kind
    return merged


def _kind_to_labels(
    kind: str,
    base: str,
    venue_name_en: str,
    venue_name_zh: str,
) -> tuple[bool, str, str]:
    k = _norm_kind(kind)
    if not k:
        return False, "", ""
    if k == "COMMODITY" or base in COMMODITY_BASES:
        return True, "Commodity Perp", "大宗商品合约"
    if k == "INDEX":
        return True, "Index Perp", "股指永续"
    if k == "PRE_IPO" or base in PRE_IPO_BASES:
        return True, "Pre-IPO Perp", "独角兽股权永续"
    if k == "HK_EQUITY" or _is_hk_equity_base(base):
        return True, "HK Equity Perp", "港股永续"
    if k == "KR_EQUITY" or base in ("SKHYNIX", "SKHY"):
        return True, "KR Equity Perp", "韩股永续"
    if k == "JP_EQUITY":
        return True, "JP Equity Perp", "日股永续"
    if k == "TW_EQUITY":
        return True, "TW Equity Perp", "台股永续"
    if k == "CN_EQUITY":
        return True, "CN Equity Perp", "中概/A股永续"
    # US_EQUITY or generic STOCK
    if venue_name_zh and venue_name_zh in ("Gate", "MEXC", "易币"):
        en_lbl = f"{venue_name_en or venue_name_zh} US Perp"
        return True, en_lbl, f"{venue_name_zh}美股永续"
    return True, "US Equity Perp", "美股永续"


def resolve_perp_category(
    symbol: str,
    *,
    venue_name_en: str = "",
    venue_name_zh: str = "",
    venue_catalog: Mapping[str, str] | None = None,
    shared_catalog: Mapping[str, str] | None = None,
) -> tuple[bool, str, str]:
    """Classify a perpetual contract using venue catalog -> cross-venue refinement -> static fallback."""
    norm_sym = normalize_contract_symbol(symbol)
    base = norm_sym.split("_")[0].strip().upper()
    clean_base = _strip_stock_base(norm_sym)
    if not base:
        return False, "", ""

    v_kind = _norm_kind(str((venue_catalog or {}).get(norm_sym) or ""))
    s_kind = _norm_kind(
        str((shared_catalog or {}).get(base) or (shared_catalog or {}).get(clean_base) or "")
    )

    if v_kind:
        # Venue explicitly marks this contract as stock/commodity/index.
        # If coarse ("STOCK"), refine with cross-venue regional/pre-ipo/commodity label when available.
        effective = s_kind if (v_kind == "STOCK" and s_kind and _KIND_PRIORITY[s_kind] > _KIND_PRIORITY[v_kind]) else v_kind
        return _kind_to_labels(effective, clean_base, venue_name_en, venue_name_zh)

    # Venue has no catalog entry for this symbol: use shared catalog if safe from crypto collisions.
    if s_kind and base not in _SHARED_CRYPTO_COLLISIONS and clean_base not in _SHARED_CRYPTO_COLLISIONS:
        return _kind_to_labels(s_kind, clean_base, venue_name_en, venue_name_zh)

    # Final static fallback (handles offline/demo/unfetched cases & *STOCK suffix).
    return classify_perp_stock_or_commodity(norm_sym, venue_name_en, venue_name_zh)


def enrich_bundle_stock_perpetuals(
    bundle: Any,
    *,
    venue_name_en: str,
    venue_name_zh: str,
    venue_catalog: Mapping[str, str] | None = None,
    shared_catalog: Mapping[str, str] | None = None,
) -> None:
    """Re-classify and expand `bundle.stocks.perpetuals` using dynamic venue + shared catalogs."""
    from opentradeledger.core.venue_primitives import build_venue_stock_perpetuals

    stocks = getattr(bundle, "stocks", None)
    if stocks is None:
        return

    existing_by_sym: dict[str, dict[str, Any]] = {}
    for row in getattr(stocks, "perpetuals", None) or []:
        if isinstance(row, Mapping) and row.get("symbol"):
            existing_by_sym[str(row["symbol"])] = dict(row)

    def _classifier(sym: str, vn_en: str, vn_zh: str) -> tuple[bool, str, str]:
        return resolve_perp_category(
            sym,
            venue_name_en=vn_en,
            venue_name_zh=vn_zh,
            venue_catalog=venue_catalog,
            shared_catalog=shared_catalog,
        )

    rebuilt = build_venue_stock_perpetuals(
        getattr(bundle, "trades", None) or [],
        venue_id=bundle.venue_id,
        venue_name=venue_name_en,
        venue_name_zh=venue_name_zh,
        classifier=_classifier,
    )
    rebuilt_by_sym = {row["symbol"]: row for row in rebuilt}

    # Preserve rebate-only rows (e.g. Binance unmatched rebate with 0 trades) while refining labels.
    merged: dict[str, dict[str, Any]] = {}
    for sym, old_row in existing_by_sym.items():
        if sym in rebuilt_by_sym:
            # Keep existing rebate/net_pnl if it included extra_rebate_by_sym, update category labels.
            row = dict(old_row)
            row["category"] = rebuilt_by_sym[sym]["category"]
            row["category_zh"] = rebuilt_by_sym[sym]["category_zh"]
            merged[sym] = row
        else:
            is_sc, cat_en, cat_zh = _classifier(sym, venue_name_en, venue_name_zh)
            row = dict(old_row)
            if is_sc:
                row["category"] = cat_en
                row["category_zh"] = cat_zh
            merged[sym] = row

    for sym, new_row in rebuilt_by_sym.items():
        if sym not in merged:
            merged[sym] = new_row

    stocks.perpetuals = [merged[k] for k in sorted(merged.keys())]


async def sync_venue_perp_catalog(
    scope: Any,
    client: Any,
    *,
    now_s: int,
    force: bool = False,
) -> None:
    """Refresh and cache a venue's compact `perp_catalog` at most once every 24 hours."""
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
