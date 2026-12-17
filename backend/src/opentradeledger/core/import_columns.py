from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

# Skip hints for non-ledger export files (earn, on-chain DEX, dust convert, etc.)
_SKIP_FILENAME_TOKENS = (
    "理财",
    "赚币",
    "双币",
    "鲨鱼鳍",
    "链上",
    "小额兑换",
    "兑换记录",
    "earn",
    "staking",
    "convert",
    "dual-investment",
    "shark-fin",
)
# Header alias normalization helpers (lowercase stripped, with trailing (UTC...)/(USDT)/(张) auto-stripped)
_HEADER_PARENS_RE = re.compile(r"\s*[\(（]\s*(?:utc[^\)）]*|usdt|usdc|usd|张|币|contracts?)\s*[\)）]\s*$", re.IGNORECASE)


def _norm_header_key(h: str) -> str:
    s = h.strip().lower()
    s = _HEADER_PARENS_RE.sub("", s).strip()
    return s


_H_UID = ("uid", "用户 id", "用户id", "user id", "userid")
_H_SYMBOL = (
    "交易对", "币对", "合约", "合约代码", "交易品种", "代币名称/币种名称/币对",
    "symbol", "instid", "instrument", "contract", "contracts", "contract code",
    "market", "pair", "futures",
)
_H_SIDE = (
    "持仓方向", "方向", "买卖方向", "平仓方向",
    "posside", "holdside", "side", "direction", "dir", "position side", "closing direction",
)
_H_OFFSET = ("开平", "开平方向", "offset", "close type")
_H_OPEN_TIME = (
    "开仓时间", "创建时间",
    "open time", "created time", "creation time", "ctime", "entry time",
)
_H_CLOSE_TIME = (
    "平仓时间", "全部平仓时间", "更新时间",
    "close time", "updated time", "utime", "exit time",
)
_H_TIME = (
    "时间", "成交时间", "下单时间", "交易时间", "日期",
    "time", "timestamp", "date", "createdtime", "create time", "created time",
    "creation time", "fill time", "exec time", "trade time",
)
_H_OPEN_PX = (
    "开仓均价", "开仓价",
    "entry price", "open price", "avg entry price", "average open price", "openpriceavg",
)
_H_CLOSE_PX = (
    "平仓均价", "平仓价",
    "exit price", "close price", "avg close price", "average close price", "closepriceavg",
)
_H_EXEC_PX = (
    "成交价", "成交价格", "成交均价",
    "price", "px", "exec price", "fill price", "filled price", "deal price",
    "trade price", "avg price", "avgprice", "average price",
)
_H_ORDER_PX = ("价格", "委托价", "委托价格", "order price", "limit price")
_H_QTY = (
    "平仓数量", "累计平均量", "累计平仓量", "最大持仓量", "成交量", "成交数量", "数量",
    "qty", "quantity", "size", "sz", "amount", "filled", "filled amount", "filled size",
    "executed", "closed qty", "close qty", "closed volume", "trade volume", "volume",
)
_H_ORDER_QTY = ("委托量", "委托数量", "order qty", "order quantity", "origqty")
_H_VALUE = (
    "平仓价值", "成交额", "成交金额", "金额",
    "notional", "ntl", "value", "quote qty", "total", "turnover", "execvalue", "funds",
)
_H_PNL = (
    "仓位盈亏", "已实现盈亏", "已实现收益", "已实现利润", "实现盈亏", "收益", "盈亏", "净盈亏",
    "realized pnl", "realised pnl", "realized profit and loss", "closed pnl", "closed p&l",
    "closedpnl", "pnl", "net profit", "profit",
)
_H_FUNDING = ("资金费用", "资金费", "funding", "funding fee", "totalfunding")
_H_OPEN_FEE = ("开仓手续费", "open fee", "openfeetotal")
_H_CLOSE_FEE = ("平仓手续费", "close fee", "closefeetotal")
_H_FEE = ("手续费", "交易手续费", "fee", "commission", "trading fee", "transaction fee")
_H_FEE_COIN = ("手续费币种", "手续费单位", "佣金币种", "fee currency", "fee unit", "fee coin", "commission asset")
_H_ORDER_ID = ("订单号", "订单id", "订单编号", "委托号", "委托id", "order id", "orderid", "ordid", "order no")
_H_EXEC_ID = ("成交号", "成交id", "交易 id", "交易id", "trade id", "tradeid", "exec id", "execid", "fill id", "match id")
_H_POS_ID = ("仓位id", "position id", "positionid", "posid")
_H_STATUS = ("状态", "订单状态", "status", "state")
_H_TYPE = (
    "流水类型", "账单类型", "类型", "业务", "操作",
    "operation", "type", "bill type", "business type", "category", "action",
)
_H_TRADE_TYPE = ("交易类型", "产品类型", "product type", "trade type", "account type")
_H_ORDER_TYPE = ("委托类型", "订单类型", "order type", "exec type", "exit type")
_H_COIN = ("币种", "资产", "currency", "coin", "asset", "ccy")
_H_BALANCE = ("账户余额", "余额", "balance", "bal")
_H_CHANGE = ("余额变动", "变动", "变更", "change", "cashflow", "delta", "payment")
_H_TX_ID = ("txid", "tx id", "txhash", "hash", "transaction id")
_H_MARGIN_MODE = ("保证金模式", "margin mode", "mgnmode")
_H_ROLE = ("角色", "maker/taker", "role", "liquidity", "tradescope", "execscope")
_H_MAKER = ("做市商", "is maker", "ismaker", "maker")
_H_BUYER = ("买家", "is buyer", "isbuyer", "buyer")
_H_ACCOUNT = ("账户", "account", "钱包", "wallet")
_H_REMARK = ("备注", "remark", "note", "memo")
_KNOWN_HEADER_SET = frozenset(
    _norm_header_key(h)
    for group in (
        _H_UID, _H_SYMBOL, _H_SIDE, _H_OFFSET, _H_OPEN_TIME, _H_CLOSE_TIME, _H_TIME,
        _H_OPEN_PX, _H_CLOSE_PX, _H_EXEC_PX, _H_ORDER_PX, _H_QTY, _H_ORDER_QTY,
        _H_VALUE, _H_PNL, _H_FUNDING, _H_OPEN_FEE, _H_CLOSE_FEE, _H_FEE, _H_FEE_COIN,
        _H_ORDER_ID, _H_EXEC_ID, _H_POS_ID, _H_STATUS, _H_TYPE, _H_TRADE_TYPE,
        _H_ORDER_TYPE, _H_COIN, _H_BALANCE, _H_CHANGE, _H_TX_ID, _H_MARGIN_MODE,
        _H_ROLE, _H_MAKER, _H_BUYER, _H_ACCOUNT, _H_REMARK,
    )
    for h in group
)


@dataclass
class ExtractedTable:
    source_name: str
    headers: list[str]
    rows: list[dict[str, str]]
    detected_uid: str = ""
    raw_row_count: int = 0


_UNIT_NUM_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*([A-Za-z0-9_\-\u4e00-\u9fff]*)\s*$")
_UID_RE = re.compile(r"(?:^|[\s_-])(\d{7,14})(?:[\s_-]20\d{2}-\d{2}-\d{2}|$)")


def _clean_cell(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.startswith("\t"):
        s = s.lstrip("\t").strip()
    if s in ("--", "-", "N/A", "null", "None"):
        return ""
    return s


def _parse_amount_unit(raw: Any, default_coin: str = "USDT") -> tuple[Decimal, str]:
    s = _clean_cell(raw).replace(",", "")
    if not s:
        return Decimal("0"), default_coin
    m = _UNIT_NUM_RE.match(s)
    if m:
        num_s, unit = m.group(1), m.group(2).upper()
        try:
            return Decimal(num_s), (unit or default_coin)
        except InvalidOperation:
            return Decimal("0"), default_coin
    try:
        return Decimal(s), default_coin
    except InvalidOperation:
        return Decimal("0"), default_coin


def _dec_str(d: Decimal) -> str:
    s = format(d.normalize(), "f") if d != 0 else "0"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _parse_timestamp_ms(raw: Any, tz_offset_hours: int) -> int:
    s = _clean_cell(raw)
    if not s:
        return 0
    # Numeric epoch (seconds or milliseconds)
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        val = float(s)
        if val > 1e12:
            return int(val)
        if val > 1e9:
            return int(val * 1000)
        return 0
    # ISO 8601 with explicit Z or offset
    iso_cand = s.replace(" ", "T")
    if iso_cand.endswith("Z"):
        iso_cand = iso_cand[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso_cand)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=tz_offset_hours)))
        return int(dt.timestamp() * 1000)
    except ValueError:
        pass
    tz = timezone(timedelta(hours=tz_offset_hours))
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
    ):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=tz)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return 0


def _fmt_bj_ms(ms: int) -> str:
    if ms <= 0:
        return ""
    tz = timezone(timedelta(hours=8))
    return datetime.fromtimestamp(ms / 1000.0, tz).strftime("%Y-%m-%d %H:%M")


_DATE_8_RE = re.compile(r"^20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])$")


def _pick(row: Mapping[str, str], aliases: Sequence[str]) -> str:
    lower_map: dict[str, str] = {}
    for k, v in row.items():
        if v == "":
            continue
        kl = k.strip().lower()
        lower_map.setdefault(kl, v)
        kn = _norm_header_key(k)
        lower_map.setdefault(kn, v)
    for a in aliases:
        al = a.lower()
        if al in lower_map:
            return lower_map[al]
    return ""


def _has_any_header(headers: Sequence[str], aliases: Sequence[str]) -> bool:
    hset = {h.strip().lower() for h in headers} | {_norm_header_key(h) for h in headers}
    return any(a.lower() in hset for a in aliases)


def _normalize_symbol(raw: str) -> str:
    s = raw.strip().upper().replace("/", "").replace("-", "").replace("_", "")
    for suffix in ("PERP", "SWAP", "UMCBL", "DMCBL", "CMCBL"):
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
    if s.endswith("USDTM") and len(s) > 5:
        s = s[:-1]
    if s.startswith("XBT") and len(s) > 3:
        s = "BTC" + s[3:]
    return s


def _fingerprint_symbol(raw: str) -> str:
    """Canonical symbol used only for cross-source dedup fingerprints (e.g. SPCXSTOCK_USDT == SPCXUSDT)."""
    s = _normalize_symbol(raw)
    return re.sub(r"STOCK(USDT|USDC)$", r"\1", s)


def _normalize_side_and_action(raw_side: str) -> tuple[str, str, str]:
    """Return (pos_side: 'long'|'short', order_side: 'buy'|'sell', trade_side: str)."""
    s = raw_side.strip().lower()
    if "close long" in s or "平多" in s or s == "close_long":
        return "long", "sell", "close_long"
    if "open long" in s or "开多" in s or s == "open_long":
        return "long", "buy", "open_long"
    if "close short" in s or "平空" in s or s == "close_short":
        return "short", "buy", "close_short"
    if "open short" in s or "开空" in s or s == "open_short":
        return "short", "sell", "open_short"
    if "short" in s or "空" in s:
        return "short", "sell", "short"
    if "long" in s or "多" in s:
        return "long", "buy", "long"
    if "sell" in s or "卖" in s:
        return "short", "sell", "sell"
    return "long", "buy", "buy"


def _is_futures_trade_type(trade_type: str) -> bool:
    s = trade_type.strip().lower()
    if not s:
        return True
    if any(k in s for k in ("spot", "现货", "margin", "杠杆", "other", "其他")):
        return False
    return any(k in s for k in ("contract", "future", "swap", "perp", "合约", "永续", "交割", "usdt", "usdc", "coin"))


def _classify_table(table: ExtractedTable) -> tuple[str, str]:
    """Classify an ExtractedTable into one of the 5 core categories or 'skipped'."""
    name_l = table.source_name.lower()
    if not table.rows:
        return "skipped", "空文件（无数据行）"
    if any(tok in name_l for tok in _SKIP_FILENAME_TOKENS):
        return "skipped", "非核账导出表（理财/链上/兑换等）"
    if any(k in name_l for k in ("现货资金流水", "现货历史委托", "现货成交明细", "杠杆")):
        return "skipped", "非合约/非外部充提表"

    # 1. External deposits & withdrawals
    if (
        any(k in name_l for k in ("充提", "充值", "提现", "提币", "deposit", "withdraw"))
        or (
            _has_any_header(table.headers, ("充提账户", "txid", "tx id", "address", "地址"))
            and _has_any_header(table.headers, _H_COIN)
            and not _has_any_header(table.headers, _H_PNL)
        )
    ):
        return "transfers", ""

    # 2. Futures historical positions (including Bybit Closed P&L: Contracts + Entry Price + Exit Price + Closed P&L)
    if (
        _has_any_header(table.headers, _H_OPEN_TIME)
        and _has_any_header(table.headers, _H_CLOSE_TIME)
        and _has_any_header(table.headers, _H_PNL)
    ) or (
        _has_any_header(table.headers, _H_OPEN_PX)
        and _has_any_header(table.headers, _H_CLOSE_PX)
        and _has_any_header(table.headers, _H_PNL)
    ) or (
        any(k in name_l for k in ("历史仓位", "position history", "closed_pnl", "closed-pnl", "closedpnl", "closed p&l"))
        and _has_any_header(table.headers, _H_PNL)
    ):
        return "positions", ""

    # 3. Orders history (must check before fills because orders often have both order qty & filled qty)
    if (
        _has_any_header(table.headers, _H_ORDER_QTY)
        and _has_any_header(table.headers, _H_STATUS)
        and _has_any_header(table.headers, _H_SYMBOL)
    ):
        return "orders", ""

    # 4. Trade fills / executions (also covers Hyperliquid: time, coin, dir, px, sz, ntl, fee, closedPnl)
    if (
        (_has_any_header(table.headers, _H_SYMBOL) or (_has_any_header(table.headers, _H_COIN) and _has_any_header(table.headers, ("px", "sz", "ntl", "closedpnl"))))
        and (_has_any_header(table.headers, _H_EXEC_PX) or _has_any_header(table.headers, _H_ORDER_PX))
        and _has_any_header(table.headers, _H_QTY)
        and _has_any_header(table.headers, _H_TIME)
        and not _has_any_header(table.headers, ("流水类型", "余额变动", "账户余额", "操作"))
    ):
        return "fills", ""

    # 5. Financial bills / ledger cashflows
    if (
        _has_any_header(table.headers, _H_TYPE)
        and _has_any_header(table.headers, _H_COIN)
        and (_has_any_header(table.headers, _H_BALANCE) or _has_any_header(table.headers, _H_CHANGE) or "流水" in name_l or "bill" in name_l or "income" in name_l)
    ):
        return "bills", ""

    return "skipped", "未识别的表头格式"
