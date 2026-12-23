from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from opentradeledger.core.venue_health import visible_sync_warnings
from opentradeledger.core.venue_primitives import dec

_CIRCLED_NUM_RE = re.compile(r"^([①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]|\(\d+\))\s*")
_CN_NUMS = (
    "①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩",
    "⑪", "⑫", "⑬", "⑭", "⑮", "⑯", "⑰", "⑱", "⑲", "⑳",
)
_EN_RECONCILE_TITLE_BY_KEY: dict[str, str] = {
    "futures_net": "Futures Realized Net PnL (incl. Rebates & Funding)",
    "manual_futures": "Gate Manual Futures Net PnL",
    "gate_rebate_receipts": "Gate Partner Rebates Received",
    "easicoin_futures": "EasiCoin Futures Net PnL",
    "easicoin_stock": "EasiCoin Tokenized Stocks Net PnL",
    "easicoin_tokens_adj": "EasiCoin Bonus Tokens & Settlement Adj.",
    "binance_futures": "Binance Futures Net PnL",
    "binance_copy_trading": "Binance Copy Trading Combined PnL",
    "binance_stock": "Binance Equities & bStocks Net PnL",
    "binance_early_adj": "Binance Pre-UTA Classic Futures & FX Adj.",
    "binance_fx_spot_adj": "Binance BNB FX, Spot Dust & Fee Adj.",
    "bitget_futures": "Bitget Futures Net PnL",
    "bitget_copy_trading": "Bitget Copy & Bot Strategy Net PnL",
    "bitget_stock": "Bitget Stock+ & rStock Net PnL",
    "bitget_other_net": "Bitget Other Equity Changes",
    "bitget_account_rebates": "Bitget Wallet Rebates Received",
    "mexc_futures": "MEXC Futures Net PnL",
    "mexc_stock": "MEXC Equities & Tokenized Stocks Net PnL",
    "mexc_other_net": "MEXC Earn, Bonuses & Unattributed Balance Changes",
    "okx_futures": "OKX Manual Futures Net PnL",
    "okx_copy_trading": "OKX Copy Trading Net PnL",
    "okx_fee_rebates": "OKX Funding Account Fee Rebates",
    "okx_earn_spot": "OKX Earn, Tokenized Equities & Spot Valuation",
    "bybit_futures": "Bybit Manual Futures Net PnL",
    "bybit_earn_spot": "Bybit Earn, Tokenized Equities & Spot Valuation",
    "hyperliquid_futures": "Hyperliquid Perp Net PnL (incl. Maker Rebates & Funding)",
    "hyperliquid_earn_spot": "Hyperliquid Spot & HLP Valuation",
    "kucoin_futures": "KuCoin Futures Net PnL",
    "kucoin_earn_spot": "KuCoin Spot & Margin Valuation",
    "bingx_futures": "BingX Perpetual Net PnL",
    "bingx_copy_trading": "BingX Copy Trading Net PnL",
    "bingx_earn_spot": "BingX Spot & Wealth Valuation",
    "htx_futures": "HTX Linear Swap Net PnL",
    "htx_earn_spot": "HTX Spot & Earn Valuation",
    "copy_trading": "Gate Copy Trading Combined PnL",
    "stock": "Equities & Tokenized Stocks Net PnL",
    "earn": "Earn & Lending Interest",
    "airdrop_tokens": "Airdrops, Red Packets & Non-USDT Dust",
    "fx_voucher_adj": "FX Swap Spread & Voucher Adjustments",
}


def _translate_zh_phrases(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return s
    s = (
        s.replace("REAL_STOCK", "US Equity")
        .replace("TOKENIZED_STOCK", "1:1 Stock Token")
        .replace("（", " (")
        .replace("）", ")")
        .replace("→", "->")
    )
    if not re.search(r"[\u4e00-\u9fff]", s):
        return re.sub(r"\s+", " ", s).strip()
    replacements = (
        ("全历史", "All-time"),
        ("近 7 天", "7D"),
        ("近 30 天", "30D"),
        ("月度", "Monthly"),
        ("笔平仓单账面", "closed trades book"),
        ("笔平仓账面", "closed trades book"),
        ("笔账面", "trades book"),
        ("平仓及浮盈", "realized & floating"),
        ("手操实时返佣", "live rebates"),
        ("手操返佣", "manual rebates"),
        ("合伙人返佣", "partner rebates"),
        ("实时返佣", "live rebates"),
        ("赠金免佣", "bonus fee relief"),
        ("另 BNB抵扣已省", "BNB discount saved"),
        ("另 BNB 抵扣已省", "BNB discount saved"),
        ("另 MX抵扣已省", "MX discount saved"),
        ("另 OKB 抵扣已省", "OKB discount saved"),
        ("另 MNT 抵扣已省", "MNT discount saved"),
        ("跟单池浮盈", "Copy pool floating"),
        ("返佣直退统一账户", "rebates to Unified"),
        ("笔跟单返佣", "copy rebates"),
        ("跟单返佣", "copy rebates"),
        ("累计投入", "invested"),
        ("投入本金", "invested"),
        ("投入", "invested"),
        ("结清赎回", "redeemed"),
        ("当前净值", "current equity"),
        ("跟单在途净值", "Active copy equity"),
        ("池账面", "pool book"),
        ("笔", " rows "),
        ("认购净扣", "IPO net debit"),
        ("当前股票市值", "current stock value"),
        ("当前股票持仓浮盈", "open equity floating PnL"),
        ("合计净损益", "combined net PnL"),
        ("定期/新手理财利息 + 余币宝赎回收益 + 活动加息奖励", "Fixed/flexible Earn interest & bonus rewards"),
        ("统一账户内 WLFI / GT 等空投代币折合估值", "Unified account airdrop & non-USDT token valuation"),
        ("易币红包代币", "EasiCoin bonus tokens"),
        ("币安现货尾仓", "Binance spot dust"),
        ("币安 BNB 闪兑升值与提币费净差", "Binance BNB swap & withdrawal fee delta"),
        ("及体验券/结算尾差校准", "& voucher/settlement rounding"),
        ("及结算尾差校准", "& settlement rounding"),
        ("体验券与结算尾差校准", "Voucher & settlement rounding"),
        ("闪兑损耗", "swap spread"),
        ("闪兑", "swap"),
        ("持币生息", "hold-to-earn"),
        ("早期经典合约损益及汇兑/提币费校准", "Pre-UTA futures & FX/fee delta"),
        ("网格策略/早期仓位/现货代币及额外返佣闭环净额", "Grid/legacy positions, spot tokens & rebates"),
        ("划入跟单本金", "Transfer to Copy Pool"),
        ("跟单赎回", "Copy Pool Redemption"),
        ("统一账户", "Unified Account"),
        ("现货账户", "Spot Account"),
        ("合约跟单", "Copy Futures"),
        ("美股正股", "US Equity"),
        ("港股正股", "HK Equity"),
        ("1:1美股代币", "1:1 Stock Token"),
        ("1:1 美股代币", "1:1 Stock Token"),
        ("大宗商品合约", "Commodity Perp"),
        ("股指永续", "Index Perp"),
        ("港股永续", "HK Equity Perp"),
        ("日股永续", "JP Equity Perp"),
        ("台股永续", "TW Equity Perp"),
        ("中概/A股永续", "CN Equity Perp"),
        ("韩股永续", "KR Equity Perp"),
        ("独角兽股权永续", "Pre-IPO Perp"),
        ("美股永续", "US Equity Perp"),
        ("易币", "EasiCoin"),
        ("币安", "Binance"),
        ("已结清", "Settled"),
        ("跟单在途", "Active"),
        ("至今", "Present"),
    )
    for zh_tok, en_tok in replacements:
        s = s.replace(zh_tok, en_tok)
    s = re.sub(r"[\u4e00-\u9fff]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ·,;")
    return s or "Reconciled ledger component"


def _translate_reconcile_label_en(
    key: str,
    raw_label: str,
    label_zh: str,
    *,
    account_display: str = "",
    base_exchange_en: str = "",
) -> str:
    if raw_label and not re.search(r"[\u4e00-\u9fff]", raw_label):
        m_p = _CIRCLED_NUM_RE.match(label_zh or "")
        if m_p and not _CIRCLED_NUM_RE.match(raw_label):
            return f"{m_p.group(1)} {raw_label}"
        return raw_label
    m = _CIRCLED_NUM_RE.match(label_zh or "")
    prefix = f"{m.group(1)} " if m else ""
    base = _EN_RECONCILE_TITLE_BY_KEY.get(key)
    if base:
        if account_display and base_exchange_en and account_display != base_exchange_en:
            if base_exchange_en in base:
                base = base.replace(base_exchange_en, account_display, 1)
            elif account_display not in base:
                base = f"{account_display} · {base}"
        return f"{prefix}{base}"
    cleaned = _translate_zh_phrases(label_zh or raw_label)
    return cleaned or key.replace("_", " ").title()


def _format_numbered_reconcile_items(
    raw_items: list[dict[str, Any]],
    target_total_2dp: float | None = None,
) -> list[dict[str, Any]]:
    if not raw_items:
        return []
    numbered: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, it in enumerate(raw_items):
        num = _CN_NUMS[idx] if idx < len(_CN_NUMS) else f"({idx + 1})"
        k = str(it.get("key") or idx)
        acct_id = str(it.get("account_id") or "").strip().lower()
        out_key = f"{acct_id}__{k}" if (acct_id and "__" in acct_id) else k
        if out_key in seen_keys:
            out_key = f"{acct_id or idx}__{k}__{idx}"
        seen_keys.add(out_key)
        raw_zh = str(it.get("label_zh") or it.get("title_zh") or it.get("title") or k)
        clean_zh = _CIRCLED_NUM_RE.sub("", raw_zh).strip()
        lbl_zh = f"{num} {clean_zh}"
        lbl_en = _translate_reconcile_label_en(
            k,
            str(it.get("label") or ""),
            lbl_zh,
            account_display=str(it.get("account_display") or ""),
            base_exchange_en=str(it.get("base_exchange_en") or ""),
        )
        det_zh = str(it.get("detail_zh") or it.get("detail") or "")
        det_en = (
            str(it["detail"])
            if it.get("detail") and not re.search(r"[\u4e00-\u9fff]", str(it["detail"]))
            else _translate_zh_phrases(det_zh)
        )
        numbered.append(
            {
                "key": out_key,
                "label": lbl_en,
                "label_zh": lbl_zh,
                "detail": det_en,
                "detail_zh": det_zh or det_en,
                "amount_usd": round(float(it.get("amount_usd") or 0.0), 2),
            }
        )
    if target_total_2dp is not None and numbered and round(sum(dec(it.get("amount_usd") or 0) for it in raw_items), 2) == dec(target_total_2dp):
        prev_sum = round(sum(float(x["amount_usd"]) for x in numbered[:-1]), 2)
        numbered[-1]["amount_usd"] = round(round(target_total_2dp, 2) - prev_sum, 2)
    return numbered


def _collect_venue_warnings(
    raw_sc: Any,
    vh: dict[str, Any] | None,
    extra_errors: list[str] | None = None,
) -> list[str]:
    candidates: list[str] = []
    if isinstance(vh, dict) and isinstance(vh.get("warnings"), list):
        candidates.extend(str(w) for w in vh["warnings"] if w)
    snap = raw_sc.get_kv("snapshot")
    if isinstance(snap, dict):
        for wk in ("warnings", "_warnings"):
            if isinstance(snap.get(wk), list):
                candidates.extend(str(w) for w in snap[wk] if w)
    lb = raw_sc.get_kv("live_bundle")
    if isinstance(lb, dict):
        for wk in ("_warnings", "warnings"):
            if isinstance(lb.get(wk), list):
                candidates.extend(str(w) for w in lb[wk] if w)
    if extra_errors:
        candidates.extend(str(w) for w in extra_errors if w)
    return visible_sync_warnings(candidates)


def _summarize_venue_warnings(
    w_list: list[str], labels: Mapping[str, tuple[str, str]],
) -> tuple[str, str]:
    en_parts: list[str] = []
    zh_parts: list[str] = []
    fields = {w.partition(":")[0] for w in w_list}
    for field, (en, zh) in labels.items():
        if field in fields:
            en_parts.append(en)
            zh_parts.append(zh)
    remaining = [w for w in w_list if w.partition(":")[0] not in labels]
    joined_low = " ".join(remaining).lower()
    has_perm = any(
        tok in joined_low
        for tok in ("spot", "wallet", "deposit", "withdraw", "permission", "403", "unauthorized", "forbidden", "funding")
    )
    has_trunc = any(
        tok in joined_low
        for tok in ("truncated", "ceiling", "pagination", "limit reached")
    )
    has_trunc = has_trunc or bool(re.search(r"\bcap(?:ped)?\b", joined_low))
    has_crash = any("ledger computation failed" in w.lower() for w in w_list)

    invalid_wallet = "invalidwalletsnapshot" in joined_low
    if has_perm and not invalid_wallet:
        en_parts.append(
            "Some sub-account balances or deposit/withdrawal records could not be read (check Spot/Wallet read-only permissions); total equity or principal may be understated."
        )
        zh_parts.append("部分子账户或充提流水未读取（可能缺少现货/钱包只读权限），总资产或本金可能少算")
    if has_trunc:
        en_parts.append(
            "Historical records reached the exchange API pagination cap; earlier history may be truncated."
        )
        zh_parts.append("历史记录已达交易所接口分页上限，更早历史可能被截断")
    if invalid_wallet:
        en_parts.append("The saved balance is invalid. This account is excluded from totals until a successful sync.")
        zh_parts.append("余额待重新同步，该账户已暂时从总资产中排除")
    elif has_crash:
        en_parts.append(
            "Local snapshot encountered a calculation error and was isolated to protect other accounts."
        )
        zh_parts.append("该账户本地快照核算异常已自动隔离，不影响其他平台数据展示")
    if not zh_parts:
        first_w = w_list[0] if w_list else ""
        en_parts.append(first_w)
        zh_parts.append(f"同步产生数据完整性提示：{first_w}" if first_w else "")
    return "; ".join(en_parts), "；".join(zh_parts)
