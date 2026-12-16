"""Universal read-only-safe historical file importer for all 11 OpenTradeLedger exchanges.

Supports CSV, TSV, XLSX, and nested ZIP archives (including Bitget's full multi-file
export bundle), automatic UID ownership verification, two-layer deduplication
(exact ID + semantic fingerprint with API-records-first priority), preview before
commit, and one-click per-batch rollback without touching API-synced data.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
from pathlib import Path
import re
import time
from typing import Any, Mapping, Sequence
import uuid
import xml.etree.ElementTree as ET
import zipfile

from opentradeledger.core.account_partition import parse_adapter_id
from opentradeledger.core.store import LedgerStore

MAX_ARCHIVE_DEPTH = 3
MAX_EXTRACTED_FILES = 200
MAX_EXTRACTED_BYTES = 100 * 1024 * 1024  # 100 MB safety guard
IMPORT_BATCHES_KV_KEY = "file_import_batches_v1"

STREAM_VENUES = frozenset({"bitget", "binance", "gate", "mexc", "easicoin"})
SNAPSHOT_VENUES = frozenset({"okx", "bybit", "hyperliquid", "kucoin", "bingx", "htx"})

# Canonical stream / snapshot field names for each of the 11 exchanges.
_VENUE_TARGET_BUCKETS: dict[str, dict[str, str]] = {
    "bitget": {
        "positions": "positions_history",
        "fills": "fills",
        "orders": "orders",
        "bills": "bills",
        "transfers": "bills",
    },
    "binance": {
        "positions": "fills",
        "fills": "fills",
        "orders": "orders",
        "bills": "income",
        "transfers": "cashflows",
    },
    "gate": {
        "positions": "futures_closes",
        "fills": "futures_trades",
        "orders": "futures_orders",
        "bills": "spot_account_book",
        "transfers": "spot_account_book",
    },
    "mexc": {
        "positions": "positions_history",
        "fills": "deals",
        "orders": "orders",
        "bills": "funding",
        "transfers": "transfers",
    },
    "easicoin": {
        "positions": "closed_pnl",
        "fills": "fills",
        "orders": "orders",
        "bills": "transfers",
        "transfers": "transfers",
    },
    "okx": {
        "positions": "positions_history",
        "fills": "fills",
        "orders": "fills",
        "bills": "bills",
        "transfers": "deposits",  # split dynamically to deposits / withdrawals
    },
    "bybit": {
        "positions": "closed_pnl",
        "fills": "executions",
        "orders": "executions",
        "bills": "tx_logs",
        "transfers": "deposits",  # split dynamically to deposits / withdrawals
    },
    "hyperliquid": {
        "positions": "fills",
        "fills": "fills",
        "orders": "fills",
        "bills": "ledger_updates",
        "transfers": "ledger_updates",
    },
    "kucoin": {
        "positions": "history_positions",
        "fills": "fills",
        "orders": "fills",
        "bills": "tx_history",
        "transfers": "deposits",  # split dynamically to deposits / withdrawals
    },
    "bingx": {
        "positions": "fills",
        "fills": "fills",
        "orders": "orders",
        "bills": "income",
        "transfers": "deposits",  # split dynamically to deposits / withdrawals
    },
    "htx": {
        "positions": "closed_positions",
        "fills": "match_results",
        "orders": "match_results",
        "bills": "financial_records",
        "transfers": "transfers",
    },
}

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


@dataclass
class ParsedRecord:
    category: str  # positions | fills | orders | bills | transfers
    target_bucket: str
    record_id: str
    sort_ts: float
    payload: dict[str, Any]
    fingerprint: tuple[Any, ...] | None = None
    source_file: str = ""


@dataclass
class FilePreviewSummary:
    filename: str
    status: str  # parsed | skipped | error
    category: str = ""
    category_zh: str = ""
    total_rows: int = 0
    parsed_rows: int = 0
    new_rows: int = 0
    duplicate_rows: int = 0
    skipped_rows: int = 0
    reason: str = ""
    detected_uid: str = ""
    min_time_bj: str = ""
    max_time_bj: str = ""


_CATEGORY_ZH = {
    "positions": "合约历史仓位",
    "fills": "合约逐笔成交",
    "orders": "合约历史委托",
    "bills": "资金与账单流水",
    "transfers": "外部充提记录",
}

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
_TS_MS_RE = re.compile(r"^1[6-9]\d{11}$")


def _detect_uid_from_filename(filename: str) -> str:
    stem = Path(filename).stem
    m = _UID_RE.search(stem)
    if m:
        cand = m.group(1)
        if _DATE_8_RE.match(cand) or _TS_MS_RE.match(cand):
            return ""
        return cand
    return ""


def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_csv_bytes(raw: bytes, source_name: str, detected_uid: str = "") -> ExtractedTable:
    text = _decode_text(raw)
    lines = text.splitlines()
    # Skip leading banner/metadata lines before the actual header if any
    header_idx = 0
    for idx, line in enumerate(lines[:6]):
        if line.count(",") >= 3 or line.count("\t") >= 3:
            header_idx = idx
            break
    sliced = "\n".join(lines[header_idx:])
    delimiter = "\t" if (lines and lines[header_idx].count("\t") > lines[header_idx].count(",")) else ","
    reader = csv.reader(io.StringIO(sliced), delimiter=delimiter)
    all_rows = list(reader)
    if not all_rows:
        return ExtractedTable(source_name=source_name, headers=[], rows=[], detected_uid=detected_uid)
    headers = [_clean_cell(h) for h in all_rows[0]]
    dict_rows: list[dict[str, str]] = []
    for raw_r in all_rows[1:]:
        if not any(_clean_cell(c) for c in raw_r):
            continue
        row_obj = {headers[i]: _clean_cell(raw_r[i]) if i < len(raw_r) else "" for i in range(len(headers)) if headers[i]}
        if row_obj:
            dict_rows.append(row_obj)
    in_file_uid = ""
    if dict_rows:
        uid_cand = _pick(dict_rows[0], _H_UID)
        if re.fullmatch(r"\d{6,15}", uid_cand):
            in_file_uid = uid_cand
    uid_found = in_file_uid or detected_uid or _detect_uid_from_filename(source_name)
    return ExtractedTable(
        source_name=source_name,
        headers=[h for h in headers if h],
        rows=dict_rows,
        detected_uid=uid_found,
        raw_row_count=len(dict_rows),
    )


_XLSX_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XLSX_COL_RE = re.compile(r"^([A-Za-z]+)")


def _xlsx_col_to_index(cell_ref: str) -> int:
    m = _XLSX_COL_RE.match(cell_ref)
    if not m:
        return -1
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _xlsx_read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    ns = f"{{{_XLSX_MAIN_NS}}}"
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except ET.ParseError:
        return []
    out: list[str] = []
    for si in root.findall(f"{ns}si"):
        out.append("".join(t.text or "" for t in si.iter(f"{ns}t")))
    return out


def _xlsx_list_sheets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    """Return list of (sheet_name, xml_path_in_zip) without third-party dependencies."""
    names = set(zf.namelist())
    ns = f"{{{_XLSX_MAIN_NS}}}"
    rel_attr = f"{{{_XLSX_REL_NS}}}id"
    rels_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        try:
            rroot = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rroot:
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    if target.startswith("/"):
                        rels_map[rid] = target.lstrip("/")
                    elif target.startswith("xl/"):
                        rels_map[rid] = target
                    else:
                        rels_map[rid] = f"xl/{target.lstrip('./')}"
        except ET.ParseError:
            pass
    sheets: list[tuple[str, str]] = []
    if "xl/workbook.xml" in names:
        try:
            wroot = ET.fromstring(zf.read("xl/workbook.xml"))
            for sh in wroot.findall(f".//{ns}sheets/{ns}sheet"):
                sname = sh.attrib.get("name") or "Sheet1"
                rid = sh.attrib.get(rel_attr, "")
                path = rels_map.get(rid, "")
                if path in names:
                    sheets.append((sname, path))
        except ET.ParseError:
            pass
    if not sheets:
        for p in sorted(names):
            if p.startswith("xl/worksheets/sheet") and p.endswith(".xml"):
                sheets.append((Path(p).stem, p))
    return sheets


def _xlsx_extract_rows(xml_bytes: bytes, shared_strings: Sequence[str]) -> list[list[str]]:
    """Parse a worksheet XML into a list of dense string rows preserving column indices."""
    ns = f"{{{_XLSX_MAIN_NS}}}"
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []
    rows_out: list[list[str]] = []
    for row_el in root.findall(f".//{ns}sheetData/{ns}row"):
        cells: dict[int, str] = {}
        fallback_col = 0
        for c_el in row_el.findall(f"{ns}c"):
            ref = c_el.attrib.get("r", "")
            col_idx = _xlsx_col_to_index(ref) if ref else fallback_col
            if col_idx < 0:
                col_idx = fallback_col
            fallback_col = col_idx + 1
            ctype = c_el.attrib.get("t", "")
            if ctype == "s":
                v_el = c_el.find(f"{ns}v")
                if v_el is not None and v_el.text:
                    try:
                        val = shared_strings[int(v_el.text)]
                    except (ValueError, IndexError):
                        val = ""
                else:
                    val = ""
            elif ctype == "inlineStr":
                val = "".join(t.text or "" for t in c_el.iter(f"{ns}t"))
            elif ctype == "b":
                v_el = c_el.find(f"{ns}v")
                val = "true" if (v_el is not None and v_el.text == "1") else "false"
            else:
                v_el = c_el.find(f"{ns}v")
                val = v_el.text if (v_el is not None and v_el.text is not None) else ""
            cleaned = _clean_cell(val)
            if cleaned:
                cells[col_idx] = cleaned
        if not cells:
            continue
        max_col = max(cells.keys())
        dense = [cells.get(i, "") for i in range(max_col + 1)]
        rows_out.append(dense)
    return rows_out


def _find_header_and_uid_in_rows(rows: Sequence[Sequence[str]]) -> tuple[int, str]:
    """Locate the real table header row (skipping multi-row banners) and extract UID if present."""
    detected_uid = ""
    best_idx = -1
    best_score = 0
    fallback_idx = -1

    for idx, row in enumerate(rows[:25]):
        non_empty = [c for c in row if c]
        # Look for metadata UID pairs like ("用户 ID", "1253220893")
        if not detected_uid:
            for ci, cell in enumerate(non_empty):
                if cell.lower() in _H_UID and ci + 1 < len(non_empty):
                    cand = non_empty[ci + 1]
                    if re.fullmatch(r"\d{6,15}", cand):
                        detected_uid = cand
                        break
        if len(non_empty) < 3:
            continue
        if fallback_idx < 0:
            fallback_idx = idx
        score = sum(1 for c in non_empty if _norm_header_key(c) in _KNOWN_HEADER_SET)
        if score >= 2 and score > best_score:
            best_score = score
            best_idx = idx

    header_idx = best_idx if best_idx >= 0 else fallback_idx
    return header_idx, detected_uid


def _parse_xlsx_bytes(raw: bytes, source_name: str, detected_uid: str = "") -> list[ExtractedTable]:
    """Zero-dependency pure-stdlib XLSX parser supporting multi-row headers & merged spacer cells."""
    tables: list[ExtractedTable] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return []
    with zf:
        shared_strings = _xlsx_read_shared_strings(zf)
        sheets = _xlsx_list_sheets(zf)
        for sheet_name, sheet_path in sheets:
            raw_rows = _xlsx_extract_rows(zf.read(sheet_path), shared_strings)
            if not raw_rows:
                continue
            header_idx, meta_uid = _find_header_and_uid_in_rows(raw_rows)
            if header_idx < 0 or header_idx >= len(raw_rows):
                continue
            header_raw = raw_rows[header_idx]
            col_indices = [i for i, h in enumerate(header_raw) if h]
            if not col_indices:
                continue
            dict_rows: list[dict[str, str]] = []
            for r in raw_rows[header_idx + 1 :]:
                row_obj = {
                    header_raw[i]: (r[i] if i < len(r) else "")
                    for i in col_indices
                }
                if any(row_obj.values()):
                    dict_rows.append(row_obj)
            row_uid = ""
            if dict_rows:
                uid_cand = _pick(dict_rows[0], _H_UID)
                if re.fullmatch(r"\d{6,15}", uid_cand):
                    row_uid = uid_cand
            uid_found = row_uid or meta_uid or detected_uid or _detect_uid_from_filename(source_name)
            label = f"{source_name}::{sheet_name}" if len(sheets) > 1 else source_name
            tables.append(
                ExtractedTable(
                    source_name=label,
                    headers=[header_raw[i] for i in col_indices],
                    rows=dict_rows,
                    detected_uid=uid_found,
                    raw_row_count=len(dict_rows),
                )
            )
    return tables


def extract_tabular_files(
    files: Sequence[tuple[str, bytes]],
    *,
    _depth: int = 0,
    _budget: dict[str, int] | None = None,
    _parent_uid: str = "",
) -> list[ExtractedTable]:
    """Recursively unpack CSV/TSV/XLSX/ZIP uploads with zip-bomb protection."""
    budget = _budget if _budget is not None else {"files": 0, "bytes": 0}
    out: list[ExtractedTable] = []
    if _depth > MAX_ARCHIVE_DEPTH:
        return out
    for raw_name, payload in files:
        name = Path(raw_name).name
        if not name or name.startswith(".") or name.startswith("__MACOSX"):
            continue
        budget["files"] += 1
        budget["bytes"] += len(payload)
        if budget["files"] > MAX_EXTRACTED_FILES or budget["bytes"] > MAX_EXTRACTED_BYTES:
            break
        lower = name.lower()
        uid_here = _detect_uid_from_filename(name) or _parent_uid
        if lower.endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                    inner_items: list[tuple[str, bytes]] = []
                    for info in zf.infolist():
                        if info.is_dir() or info.filename.startswith("__MACOSX"):
                            continue
                        if info.file_size > MAX_EXTRACTED_BYTES:
                            continue
                        inner_name = Path(info.filename).name
                        if not inner_name or inner_name.startswith("."):
                            continue
                        inner_bytes = zf.read(info)
                        inner_items.append((f"{name}/{inner_name}", inner_bytes))
                    # Preserve full parent/inner display name
                    for disp_name, ib in inner_items:
                        sub_lower = disp_name.lower()
                        if sub_lower.endswith(".zip"):
                            out.extend(
                                extract_tabular_files(
                                    [(disp_name, ib)],
                                    _depth=_depth + 1,
                                    _budget=budget,
                                    _parent_uid=uid_here,
                                )
                            )
                        elif sub_lower.endswith((".csv", ".tsv", ".txt")):
                            out.append(_parse_csv_bytes(ib, disp_name, detected_uid=uid_here))
                        elif sub_lower.endswith(".xlsx"):
                            out.extend(_parse_xlsx_bytes(ib, disp_name, detected_uid=uid_here))
            except zipfile.BadZipFile:
                continue
        elif lower.endswith((".csv", ".tsv", ".txt")):
            out.append(_parse_csv_bytes(payload, name, detected_uid=uid_here))
        elif lower.endswith(".xlsx"):
            out.extend(_parse_xlsx_bytes(payload, name, detected_uid=uid_here))
    return out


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


def _stable_hash(*parts: Any) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _build_venue_record(
    adapter_id: str,
    category: str,
    row: Mapping[str, str],
    *,
    tz_offset_hours: int,
    batch_id: str,
    source_file: str,
    row_idx: int,
) -> ParsedRecord | None:
    """Convert a raw CSV row into the target exchange's native record payload."""
    buckets = _VENUE_TARGET_BUCKETS.get(adapter_id)
    if not buckets:
        return None
    trade_type = _pick(row, _H_TRADE_TYPE)

    if category == "positions":
        if trade_type and not _is_futures_trade_type(trade_type):
            return None
        raw_sym = _pick(row, _H_SYMBOL)
        sym = _normalize_symbol(raw_sym)
        if not sym:
            return None
        raw_side_str = _pick(row, _H_SIDE)
        offset_str = _pick(row, _H_OFFSET)
        combined_side = f"{offset_str} {raw_side_str}".strip() if offset_str else raw_side_str
        # Bybit "Closing Direction": Sell closes a Long position, Buy closes a Short position
        if _has_any_header(list(row.keys()), ("closing direction", "平仓方向")):
            cs = raw_side_str.strip().lower()
            pos_side = "long" if ("sell" in cs or "卖" in cs) else "short"
        else:
            pos_side, _, _ = _normalize_side_and_action(combined_side)
        t_open_ms = _parse_timestamp_ms(_pick(row, _H_OPEN_TIME) or _pick(row, _H_TIME), tz_offset_hours)
        t_close_ms = _parse_timestamp_ms(_pick(row, _H_CLOSE_TIME) or _pick(row, _H_TIME), tz_offset_hours)
        if t_close_ms <= 0:
            t_close_ms = t_open_ms
        if t_open_ms <= 0:
            t_open_ms = t_close_ms
        if t_close_ms <= 0:
            return None
        open_px, _ = _parse_amount_unit(_pick(row, _H_OPEN_PX))
        close_px, _ = _parse_amount_unit(_pick(row, _H_CLOSE_PX) or _pick(row, _H_EXEC_PX))
        qty, _ = _parse_amount_unit(_pick(row, _H_QTY))
        qty = abs(qty)
        pnl_raw, _ = _parse_amount_unit(_pick(row, _H_PNL))
        funding, _ = _parse_amount_unit(_pick(row, _H_FUNDING))
        open_fee, _ = _parse_amount_unit(_pick(row, _H_OPEN_FEE))
        close_fee, _ = _parse_amount_unit(_pick(row, _H_CLOSE_FEE))
        if open_fee == 0 and close_fee == 0:
            tot_fee, _ = _parse_amount_unit(_pick(row, _H_FEE))
            close_fee = -abs(tot_fee)
        abs_open_fee = abs(open_fee)
        abs_close_fee = abs(close_fee)
        pos_id = _pick(row, _H_POS_ID) or _pick(row, _H_ORDER_ID)
        rec_id = pos_id or f"imp_pos_{sym}_{pos_side}_{t_close_ms}_{_stable_hash(t_open_ms, t_close_ms, qty, pnl_raw, row_idx)}"
        fp = ("pos", _fingerprint_symbol(sym), pos_side, int(t_close_ms // 1000), round(float(qty), 6))

        if adapter_id == "bitget":
            # Verified against live Bitget API:
            # CSV "仓位盈亏" = gross_pnl - abs(open_fee) - abs(close_fee)
            # API netProfit = CSV "仓位盈亏" + funding
            # API cumRealisedPnl = CSV "仓位盈亏" + abs(open_fee) + abs(close_fee)
            gross_pnl = pnl_raw + abs_open_fee + abs_close_fee
            net_profit = pnl_raw + funding
            payload = {
                "positionId": rec_id,
                "symbol": sym,
                "posSide": pos_side,
                "holdSide": pos_side,
                "marginMode": (_pick(row, _H_MARGIN_MODE) or "crossed").lower(),
                "createdTime": str(t_open_ms),
                "updatedTime": str(t_close_ms),
                "openPriceAvg": _dec_str(open_px),
                "closePriceAvg": _dec_str(close_px),
                "openTotalPos": _dec_str(qty),
                "closeTotalPos": _dec_str(qty),
                "cumRealisedPnl": _dec_str(gross_pnl),
                "netProfit": _dec_str(net_profit),
                "totalFunding": _dec_str(funding),
                "openFeeTotal": _dec_str(-abs_open_fee),
                "closeFeeTotal": _dec_str(-abs_close_fee),
                "_import_source": "file",
                "_import_batch_id": batch_id,
                "_import_file": source_file,
            }
            return ParsedRecord("positions", "positions_history", rec_id, float(t_close_ms), payload, fp, source_file)

        if adapter_id == "gate":
            contract = f"{sym[:-4]}_USDT" if sym.endswith("USDT") and "_" not in raw_sym else raw_sym.upper().replace("-", "_").replace("/", "_")
            net_p = pnl_raw + funding
            payload = {
                "contract": contract,
                "side": pos_side,
                "first_open_time": int(t_open_ms // 1000),
                "time": int(t_close_ms // 1000),
                "accum_size": _dec_str(qty),
                "max_size": _dec_str(qty if pos_side == "long" else -qty),
                "long_price": _dec_str(open_px if pos_side == "long" else close_px),
                "short_price": _dec_str(close_px if pos_side == "long" else open_px),
                "pnl_pnl": _dec_str(pnl_raw + abs_open_fee + abs_close_fee),
                "pnl_fee": _dec_str(-(abs_open_fee + abs_close_fee)),
                "pnl_fund": _dec_str(funding),
                "pnl": _dec_str(net_p),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            rec_id = f"{contract}_{payload['first_open_time']}_{payload['time']}_{pos_side}"
            return ParsedRecord("positions", "futures_closes", rec_id, float(payload["time"]), payload, fp, source_file)

        if adapter_id == "okx":
            inst_id = raw_sym.upper() if "-" in raw_sym else (f"{sym[:-4]}-USDT-SWAP" if sym.endswith("USDT") else sym)
            payload = {
                "posId": rec_id,
                "instId": inst_id,
                "posSide": pos_side,
                "cTime": str(t_open_ms),
                "uTime": str(t_close_ms),
                "openAvgPx": _dec_str(open_px),
                "closeAvgPx": _dec_str(close_px),
                "closeTotalPos": _dec_str(qty),
                "realizedPnl": _dec_str(pnl_raw + funding),
                "pnl": _dec_str(pnl_raw + abs_open_fee + abs_close_fee),
                "fee": _dec_str(-(abs_open_fee + abs_close_fee)),
                "fundingFee": _dec_str(funding),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("positions", "positions_history", rec_id, float(t_close_ms), payload, fp, source_file)

        if adapter_id == "bybit":
            payload = {
                "orderId": rec_id,
                "symbol": sym,
                "side": "Sell" if pos_side == "long" else "Buy",
                "createdTime": str(t_open_ms),
                "updatedTime": str(t_close_ms),
                "avgEntryPrice": _dec_str(open_px),
                "avgExitPrice": _dec_str(close_px),
                "closedSize": _dec_str(qty),
                "closedPnl": _dec_str(pnl_raw + funding),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("positions", "closed_pnl", rec_id, float(t_close_ms), payload, fp, source_file)

        if adapter_id == "mexc":
            if "_" in raw_sym:
                mexc_sym = raw_sym.strip().upper()
            elif sym.endswith("USDT") and len(sym) > 4:
                mexc_sym = f"{sym[:-4]}_USDT"
            elif sym.endswith("USDC") and len(sym) > 4:
                mexc_sym = f"{sym[:-4]}_USDC"
            else:
                mexc_sym = sym
            m_mode = _pick(row, _H_MARGIN_MODE).lower()
            open_type = 1 if ("逐仓" in m_mode or "isolated" in m_mode) else 2
            payload = {
                "positionId": rec_id,
                "symbol": mexc_sym,
                "positionType": 1 if pos_side == "long" else 2,
                "openType": open_type,
                "state": 3,
                "posSide": pos_side,
                "createTime": t_open_ms,
                "updateTime": t_close_ms,
                "openAvgPrice": _dec_str(open_px),
                "closeAvgPrice": _dec_str(close_px),
                "closeVol": float(qty),
                "realised": _dec_str(pnl_raw + funding),
                "fee": _dec_str(-(abs_open_fee + abs_close_fee)),
                "holdFee": _dec_str(funding),
                "_import_source": "file",
                "_import_batch_id": batch_id,
                "_import_file": source_file,
            }
            return ParsedRecord("positions", "positions_history", rec_id, float(t_close_ms), payload, fp, source_file)

        if adapter_id in ("easicoin", "kucoin", "htx"):
            payload = {
                "positionId": rec_id,
                "order_id": rec_id,
                "closeId": rec_id,
                "symbol": sym,
                "posSide": pos_side,
                "side": "Sell" if pos_side == "long" else "Buy",
                "createTime": t_open_ms,
                "updateTime": t_close_ms,
                "closeTime": t_close_ms,
                "openAvgPrice": _dec_str(open_px),
                "closeAvgPrice": _dec_str(close_px),
                "avg_entry_price": _dec_str(open_px),
                "avg_exit_price": _dec_str(close_px),
                "closeVol": _dec_str(qty),
                "closed_size": _dec_str(qty),
                "realised": _dec_str(pnl_raw + funding),
                "closed_pnl": _dec_str(pnl_raw + funding),
                "fee": _dec_str(-(abs_open_fee + abs_close_fee)),
                "funding": _dec_str(funding),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("positions", buckets["positions"], rec_id, float(t_close_ms), payload, fp, source_file)

        # Binance / Hyperliquid / BingX reconstruct positions from fills; store summary fill record
        payload = {
            "id": rec_id,
            "symbol": sym,
            "side": "SELL" if pos_side == "long" else "BUY",
            "positionSide": pos_side.upper(),
            "time": t_close_ms,
            "price": _dec_str(close_px),
            "qty": _dec_str(qty),
            "quoteQty": _dec_str(qty * close_px),
            "realizedPnl": _dec_str(pnl_raw + funding),
            "commission": _dec_str(abs_open_fee + abs_close_fee),
            "commissionAsset": "USDT",
            "_import_source": "file",
            "_import_batch_id": batch_id,
        }
        return ParsedRecord("positions", buckets["positions"], rec_id, float(t_close_ms), payload, fp, source_file)

    if category == "fills":
        if trade_type and not _is_futures_trade_type(trade_type):
            return None
        raw_sym = _pick(row, _H_SYMBOL) or _pick(row, _H_COIN)
        sym = _normalize_symbol(raw_sym)
        if not sym:
            return None
        ts_ms = _parse_timestamp_ms(_pick(row, _H_TIME), tz_offset_hours)
        if ts_ms <= 0:
            return None
        raw_side_str = _pick(row, _H_SIDE)
        offset_str = _pick(row, _H_OFFSET)
        combined_side = f"{offset_str} {raw_side_str}".strip() if offset_str else raw_side_str
        pos_side, ord_side, trade_side = _normalize_side_and_action(combined_side)
        px, _ = _parse_amount_unit(_pick(row, _H_EXEC_PX) or _pick(row, _H_ORDER_PX))
        qty, _ = _parse_amount_unit(_pick(row, _H_QTY))
        qty = abs(qty)
        if qty <= 0:
            return None
        val, _ = _parse_amount_unit(_pick(row, _H_VALUE))
        if val <= 0 and px > 0:
            val = qty * px
        fee_coin_col = _pick(row, _H_FEE_COIN).upper()
        fee, fee_coin = _parse_amount_unit(_pick(row, _H_FEE), fee_coin_col or "USDT")
        fee_abs = abs(fee)
        pnl, _ = _parse_amount_unit(_pick(row, _H_PNL))
        order_id = _pick(row, _H_ORDER_ID)
        exec_id = _pick(row, _H_EXEC_ID)
        role_raw = _pick(row, _H_ROLE).lower()
        maker_raw = _pick(row, _H_MAKER).lower()
        buyer_raw = _pick(row, _H_BUYER).lower()
        order_type_raw = _pick(row, _H_ORDER_TYPE).lower()
        if maker_raw in ("true", "1", "yes", "是"):
            is_maker = True
        elif maker_raw in ("false", "0", "no", "否"):
            is_maker = False
        else:
            is_maker = "maker" in role_raw or ("limit" in order_type_raw and "taker" not in role_raw)
        is_buyer = (
            buyer_raw in ("true", "1", "yes", "是")
            if buyer_raw in ("true", "false", "1", "0", "yes", "no", "是", "否")
            else (ord_side == "buy")
        )
        rec_id = exec_id or f"imp_fill_{order_id or sym}_{ts_ms}_{_stable_hash(sym, ord_side, ts_ms, qty, px, fee_abs, row_idx)}"
        fp = ("fill", order_id or _fingerprint_symbol(sym), _fingerprint_symbol(sym), ord_side, int(ts_ms // 1000), round(float(qty), 6), round(float(px), 6))

        if adapter_id == "bitget":
            payload = {
                "execId": rec_id,
                "orderId": order_id,
                "symbol": sym,
                "side": ord_side,
                "tradeSide": trade_side,
                "posSide": pos_side,
                "execPrice": _dec_str(px),
                "execQty": _dec_str(qty),
                "execValue": _dec_str(val),
                "execPnl": _dec_str(pnl) if _pick(row, _H_PNL) else None,
                "tradeScope": "maker" if is_maker else "taker",
                "feeDetail": [{"feeCoin": fee_coin, "fee": _dec_str(fee_abs)}],
                "createdTime": str(ts_ms),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("fills", "fills", rec_id, float(ts_ms), payload, fp, source_file)

        if adapter_id == "binance":
            bn_rec_id = f"{sym}_{exec_id}" if exec_id else rec_id
            bn_pos_side = pos_side.upper() if trade_side in ("open_long", "close_long", "open_short", "close_short") else "BOTH"
            payload = {
                "id": int(exec_id) if exec_id.isdigit() else bn_rec_id,
                "orderId": int(order_id) if order_id.isdigit() else order_id,
                "symbol": sym,
                "side": ord_side.upper(),
                "positionSide": bn_pos_side,
                "price": _dec_str(px),
                "qty": _dec_str(qty),
                "quoteQty": _dec_str(val),
                "commission": _dec_str(fee_abs),
                "commissionAsset": fee_coin,
                "realizedPnl": _dec_str(pnl),
                "maker": is_maker,
                "buyer": is_buyer,
                "time": ts_ms,
                "_import_source": "file",
                "_import_batch_id": batch_id,
                "_import_file": source_file,
            }
            return ParsedRecord("fills", "fills", bn_rec_id, float(ts_ms), payload, fp, source_file)

        if adapter_id == "gate":
            contract = f"{sym[:-4]}_USDT" if sym.endswith("USDT") and "_" not in raw_sym else raw_sym.upper().replace("-", "_")
            payload = {
                "id": rec_id,
                "order_id": order_id,
                "contract": contract,
                "size": float(qty if ord_side == "buy" else -qty),
                "price": _dec_str(px),
                "fee": _dec_str(fee_abs),
                "role": "maker" if is_maker else "taker",
                "create_time": ts_ms / 1000.0,
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("fills", "futures_trades", rec_id, float(ts_ms / 1000.0), payload, fp, source_file)

        if adapter_id == "okx":
            inst_id = raw_sym.upper() if "-" in raw_sym else (f"{sym[:-4]}-USDT-SWAP" if sym.endswith("USDT") else sym)
            payload = {
                "tradeId": rec_id,
                "ordId": order_id,
                "instId": inst_id,
                "side": ord_side,
                "posSide": pos_side,
                "fillPx": _dec_str(px),
                "fillSz": _dec_str(qty),
                "fee": _dec_str(-fee_abs),
                "feeCcy": fee_coin,
                "fillPnl": _dec_str(pnl),
                "execType": "M" if is_maker else "T",
                "ts": str(ts_ms),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("fills", "fills", rec_id, float(ts_ms), payload, fp, source_file)

        if adapter_id == "bybit":
            payload = {
                "execId": rec_id,
                "orderId": order_id,
                "symbol": sym,
                "side": "Buy" if ord_side == "buy" else "Sell",
                "execPrice": _dec_str(px),
                "execQty": _dec_str(qty),
                "execValue": _dec_str(val),
                "execFee": _dec_str(fee_abs),
                "isMaker": is_maker,
                "execTime": str(ts_ms),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("fills", "executions", rec_id, float(ts_ms), payload, fp, source_file)

        if adapter_id == "hyperliquid":
            hl_coin = raw_sym.strip().upper().replace("USDT", "").replace("USDC", "").replace("-PERP", "") or sym
            payload = {
                "tid": rec_id,
                "oid": order_id,
                "coin": hl_coin,
                "symbol": hl_coin,
                "side": "B" if ord_side == "buy" else "A",
                "dir": raw_side_str or trade_side,
                "px": _dec_str(px),
                "sz": _dec_str(qty),
                "closedPnl": _dec_str(pnl),
                "fee": _dec_str(fee_abs),
                "feeToken": fee_coin,
                "time": ts_ms,
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("fills", "fills", rec_id, float(ts_ms), payload, fp, source_file)

        payload = {
            "id": rec_id,
            "execId": rec_id,
            "tradeId": rec_id,
            "orderId": order_id,
            "symbol": sym,
            "side": ord_side,
            "posSide": pos_side,
            "price": _dec_str(px),
            "qty": _dec_str(qty),
            "size": _dec_str(qty),
            "fee": _dec_str(fee_abs),
            "feeCoin": fee_coin,
            "realizedPnl": _dec_str(pnl),
            "isMaker": is_maker,
            "time": ts_ms,
            "ts": ts_ms,
            "_import_source": "file",
            "_import_batch_id": batch_id,
        }
        return ParsedRecord("fills", buckets["fills"], rec_id, float(ts_ms), payload, fp, source_file)

    if category == "orders":
        if trade_type and not _is_futures_trade_type(trade_type):
            return None
        raw_sym = _pick(row, _H_SYMBOL)
        sym = _normalize_symbol(raw_sym)
        if not sym:
            return None
        ts_ms = _parse_timestamp_ms(_pick(row, _H_TIME), tz_offset_hours)
        if ts_ms <= 0:
            return None
        pos_side, ord_side, trade_side = _normalize_side_and_action(_pick(row, _H_SIDE))
        order_id = _pick(row, _H_ORDER_ID) or f"imp_ord_{sym}_{ts_ms}_{row_idx}"
        px, _ = _parse_amount_unit(_pick(row, _H_ORDER_PX))
        avg_px, _ = _parse_amount_unit(_pick(row, _H_EXEC_PX))
        orig_qty, _ = _parse_amount_unit(_pick(row, _H_ORDER_QTY))
        exec_qty, _ = _parse_amount_unit(_pick(row, _H_QTY))
        fee, fee_coin = _parse_amount_unit(_pick(row, _H_FEE))
        status = _pick(row, _H_STATUS) or "filled"
        order_type = _pick(row, _H_ORDER_TYPE) or "market"
        fp = ("order", order_id)
        payload = {
            "orderId": order_id,
            "symbol": sym,
            "side": ord_side,
            "tradeSide": trade_side,
            "posSide": pos_side,
            "orderType": order_type,
            "status": status,
            "orderStatus": status,
            "price": _dec_str(px),
            "avgPrice": _dec_str(avg_px),
            "size": _dec_str(abs(orig_qty)),
            "cumExecQty": _dec_str(abs(exec_qty)),
            "fee": _dec_str(abs(fee)),
            "feeCoin": fee_coin,
            "createdTime": str(ts_ms),
            "updatedTime": str(ts_ms),
            "_import_source": "file",
            "_import_batch_id": batch_id,
        }
        return ParsedRecord("orders", buckets["orders"], order_id, float(ts_ms), payload, fp, source_file)

    if category == "transfers":
        ts_ms = _parse_timestamp_ms(_pick(row, _H_TIME), tz_offset_hours)
        if ts_ms <= 0:
            return None
        coin = (_pick(row, _H_COIN) or "USDT").upper()
        amt, _ = _parse_amount_unit(_pick(row, _H_QTY), coin)
        amt = abs(amt)
        if amt <= 0:
            return None
        t_raw = _pick(row, _H_TYPE).lower()
        is_deposit = any(k in t_raw for k in ("deposit", "充", "入金"))
        is_withdraw = any(k in t_raw for k in ("withdraw", "提", "出金"))
        if not is_deposit and not is_withdraw:
            return None
        status_raw = (_pick(row, _H_STATUS) or "success").lower()
        status_norm = "success" if any(k in status_raw for k in ("succ", "comp", "done", "成功", "完成")) else status_raw
        tx_id = _pick(row, _H_TX_ID)
        order_id = _pick(row, _H_ORDER_ID)
        direction = "deposit" if is_deposit else "withdraw"
        base_id = order_id or tx_id or f"imp_tx_{direction}_{coin}_{ts_ms}_{_stable_hash(amt, row_idx)}"
        fp = ("transfer", direction, coin, int(ts_ms // 60000), round(float(amt), 6))

        if adapter_id == "bitget":
            src = "v3_deposit" if is_deposit else "v3_withdraw"
            rec_id = f"{src}_{base_id}"
            payload = {
                "_source": src,
                "orderId": base_id,
                "txId": tx_id,
                "coin": coin,
                "size": _dec_str(amt),
                "amount": _dec_str(amt),
                "status": status_norm,
                "createdTime": str(ts_ms),
                "ts": str(ts_ms),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("transfers", "bills", rec_id, float(ts_ms), payload, fp, source_file)

        if adapter_id in ("okx", "bybit", "kucoin", "bingx"):
            bucket = "deposits" if is_deposit else "withdrawals"
            payload = {
                "id": base_id,
                "txId": tx_id,
                "txID": tx_id,
                "walletTxId": tx_id or base_id,
                "ccy": coin,
                "coin": coin,
                "currency": coin,
                "amt": _dec_str(amt),
                "amount": _dec_str(amt),
                "status": status_norm,
                "state": "2" if status_norm == "success" else "0",
                "ts": str(ts_ms),
                "createdAt": ts_ms,
                "createTime": str(ts_ms),
                "successAt": str(ts_ms),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("transfers", bucket, base_id, float(ts_ms), payload, fp, source_file)

        payload = {
            "id": base_id,
            "txId": tx_id,
            "coin": coin,
            "currency": coin,
            "type": direction,
            "amount": _dec_str(amt if is_deposit else -amt),
            "change": _dec_str(amt if is_deposit else -amt),
            "status": status_norm,
            "time": int(ts_ms // 1000),
            "ts": ts_ms,
            "_import_source": "file",
            "_import_batch_id": batch_id,
        }
        return ParsedRecord("transfers", buckets["transfers"], base_id, float(ts_ms), payload, fp, source_file)

    if category == "bills":
        ts_ms = _parse_timestamp_ms(_pick(row, _H_TIME), tz_offset_hours)
        if ts_ms <= 0:
            return None
        coin = (_pick(row, _H_COIN) or "USDT").upper()
        amt, _ = _parse_amount_unit(_pick(row, _H_QTY) or _pick(row, _H_CHANGE), coin)
        fee, _ = _parse_amount_unit(_pick(row, _H_FEE), coin)
        bal, _ = _parse_amount_unit(_pick(row, _H_BALANCE), coin)
        b_type = _pick(row, _H_TYPE)
        sym = _normalize_symbol(_pick(row, _H_SYMBOL))
        bill_id = _pick(row, _H_ORDER_ID) or f"imp_bill_{coin}_{ts_ms}_{_stable_hash(b_type, amt, fee, row_idx)}"
        fp = ("bill", coin, int(ts_ms // 1000), round(float(amt), 6), b_type.lower())
        if adapter_id == "bitget":
            src = "v3_uta_fin"
            rec_id = f"{src}_{bill_id}"
            payload = {
                "_source": src,
                "id": bill_id,
                "coin": coin,
                "symbol": sym,
                "type": b_type,
                "businessType": b_type,
                "amount": _dec_str(amt),
                "fee": _dec_str(fee),
                "balance": _dec_str(bal),
                "ts": str(ts_ms),
                "_import_source": "file",
                "_import_batch_id": batch_id,
            }
            return ParsedRecord("bills", "bills", rec_id, float(ts_ms), payload, fp, source_file)

        if adapter_id == "binance":
            op_l = b_type.strip().lower()
            remark = _pick(row, _H_REMARK)
            # Binance「交易流水」contains external cashflows + futures income + internal transfers
            if "p2p" in op_l:
                cf_type = "C2C_BUY" if amt > 0 else "C2C_SELL"
                m_p2p = re.search(r"(\d{15,24})", remark)
                cf_key = f"c2c_{m_p2p.group(1)}" if m_p2p else f"imp_c2c_{coin}_{ts_ms}_{_stable_hash(amt, row_idx)}"
                cf_fp = ("bn_cf", cf_type, coin, int(ts_ms // 60000), round(float(abs(amt)), 6))
                payload = {
                    "cf_key": cf_key,
                    "cf_type": cf_type,
                    "time_ms": ts_ms,
                    "asset": coin,
                    "amount": _dec_str(abs(amt)),
                    "fee": "0",
                    "raw": {"remark": remark, "account": _pick(row, _H_ACCOUNT)},
                    "_import_source": "file",
                    "_import_batch_id": batch_id,
                    "_import_file": source_file,
                }
                return ParsedRecord("transfers", "cashflows", cf_key, float(ts_ms), payload, cf_fp, source_file)

            if op_l in ("deposit", "withdraw", "充值", "提现", "提币"):
                cf_type = "DEPOSIT" if (op_l in ("deposit", "充值") or amt > 0) else "WITHDRAW"
                cf_key = f"imp_{cf_type.lower()}_{coin}_{ts_ms}_{_stable_hash(cf_type, coin, ts_ms, _dec_str(abs(amt)))}"
                cf_fp = ("bn_cf", cf_type, coin, int(ts_ms // 60000), round(float(abs(amt)), 6))
                payload = {
                    "cf_key": cf_key,
                    "cf_type": cf_type,
                    "time_ms": ts_ms,
                    "asset": coin,
                    "amount": _dec_str(abs(amt)),
                    "fee": "0",
                    "raw": {"remark": remark, "account": _pick(row, _H_ACCOUNT)},
                    "_import_source": "file",
                    "_import_batch_id": batch_id,
                    "_import_file": source_file,
                }
                return ParsedRecord("transfers", "cashflows", cf_key, float(ts_ms), payload, cf_fp, source_file)

            if "merchant acquiring" in op_l or "binance pay" in remark.lower():
                if "crypto box" in op_l:
                    return None
                m_pay = re.search(r"(P_[A-Za-z0-9]+)", remark)
                cf_key = f"pay_{m_pay.group(1)}" if m_pay else f"imp_pay_{coin}_{ts_ms}_{_stable_hash(amt, row_idx)}"
                cf_fp = ("bn_cf", "PAY", coin, int(ts_ms // 60000), round(float(abs(amt)), 6))
                payload = {
                    "cf_key": cf_key,
                    "cf_type": "PAY",
                    "time_ms": ts_ms,
                    "asset": coin,
                    "amount": _dec_str(amt),
                    "fee": "0",
                    "raw": {"remark": remark, "account": _pick(row, _H_ACCOUNT)},
                    "_import_source": "file",
                    "_import_batch_id": batch_id,
                    "_import_file": source_file,
                }
                return ParsedRecord("transfers", "cashflows", cf_key, float(ts_ms), payload, cf_fp, source_file)

            inc_map = {
                "realized profit and loss": "REALIZED_PNL",
                "fee": "COMMISSION",
                "funding fee": "FUNDING_FEE",
                "referee commission": "COMMISSION_REBATE",
            }
            inc_type = inc_map.get(op_l)
            if inc_type:
                m_tid = re.search(r"TradeID\s*-\s*(\d+)", remark, flags=re.IGNORECASE)
                trade_id = m_tid.group(1) if m_tid else ""
                inc_key = f"imp_{inc_type}_{ts_ms}_{coin}_{_dec_str(amt)}_{trade_id or _stable_hash(inc_type, ts_ms, coin, _dec_str(amt), remark)}"
                inc_fp = ("bn_inc", inc_type, coin, int(ts_ms // 1000), round(float(amt), 6))
                payload = {
                    "symbol": sym,
                    "incomeType": inc_type,
                    "income": _dec_str(amt),
                    "asset": coin,
                    "time": ts_ms,
                    "info": b_type,
                    "tradeId": trade_id,
                    "_import_source": "file",
                    "_import_batch_id": batch_id,
                    "_import_file": source_file,
                }
                return ParsedRecord("bills", "income", inc_key, float(ts_ms), payload, inc_fp, source_file)

            # Skip internal wallet transfers / copy portfolio / convert / crypto box to avoid double-counting
            if any(
                k in op_l
                for k in ("transfer", "copy portfolio", "binance convert", "crypto box", "small assets", "划转", "闪兑")
            ):
                return None

        payload = {
            "id": bill_id,
            "billId": bill_id,
            "coin": coin,
            "currency": coin,
            "symbol": sym,
            "type": b_type,
            "amount": _dec_str(amt),
            "fee": _dec_str(fee),
            "balance": _dec_str(bal),
            "ts": str(ts_ms),
            "time": ts_ms,
            "_import_source": "file",
            "_import_batch_id": batch_id,
        }
        return ParsedRecord("bills", buckets["bills"], bill_id, float(ts_ms), payload, fp, source_file)

    return None


def _extract_existing_index(
    store: LedgerStore,
    account_id: str,
    adapter_id: str,
) -> tuple[dict[str, set[str]], set[tuple[Any, ...]]]:
    """Build exact-ID index and semantic-fingerprint index of existing records (API + prior imports)."""
    existing_ids: dict[str, set[str]] = {}
    fingerprints: set[tuple[Any, ...]] = set()

    if adapter_id in STREAM_VENUES:
        scope = store.venue_scope(account_id)
        buckets = set(_VENUE_TARGET_BUCKETS[adapter_id].values())
        with store._connect() as conn:
            for stream in buckets:
                rows = conn.execute(
                    "SELECT record_id, payload_json FROM otl_venue_records WHERE venue_id = ? AND stream = ?",
                    (account_id, stream),
                ).fetchall()
                id_set: set[str] = set()
                for r in rows:
                    id_set.add(str(r["record_id"]))
                    try:
                        payload = json.loads(r["payload_json"])
                    except Exception:
                        continue
                    _index_payload_fingerprints(stream, payload, fingerprints, id_set)
                existing_ids[stream] = id_set
        return existing_ids, fingerprints

    # Snapshot venues
    snap = store.venue_scope(account_id).get_kv("snapshot") or {}
    if isinstance(snap, dict):
        specs = store._default_snapshot_merge_specs(account_id)
        for field_name, rows in snap.items():
            if not isinstance(rows, list):
                continue
            id_set = existing_ids.setdefault(field_name, set())
            kfn = specs.get(field_name)
            for item in rows:
                if not isinstance(item, dict):
                    continue
                if kfn:
                    try:
                        id_set.add(str(kfn(item)))
                    except Exception:
                        pass
                for key_cand in ("id", "positionId", "posId", "execId", "tradeId", "orderId", "ordId", "closeId", "txId", "txID"):
                    if item.get(key_cand):
                        id_set.add(str(item[key_cand]))
                _index_payload_fingerprints(field_name, item, fingerprints, id_set)
    return existing_ids, fingerprints


def _index_payload_fingerprints(
    bucket: str,
    p: Mapping[str, Any],
    fingerprints: set[tuple[Any, ...]],
    id_set: set[str],
) -> None:
    """Register fuzzy/semantic fingerprints so CSV/XLSX rows matching existing API rows are skipped."""
    is_fill_bucket = bucket in ("fills", "futures_trades", "executions", "deals", "match_results")
    id_keys = (
        ("execId", "tradeId", "id")
        if is_fill_bucket
        else ("positionId", "posId", "execId", "tradeId", "orderId", "ordId", "billId", "cf_key", "id", "txId", "txID")
    )
    for id_k in id_keys:
        v = p.get(id_k)
        if v:
            id_set.add(str(v))
    sym = _fingerprint_symbol(str(p.get("symbol") or p.get("contract") or p.get("instId") or ""))

    if bucket in ("positions_history", "futures_closes", "closed_pnl", "history_positions", "closed_positions"):
        raw_side = p.get("posSide") or p.get("holdSide") or p.get("side")
        if raw_side is not None and str(raw_side).strip():
            pos_side, _, _ = _normalize_side_and_action(str(raw_side))
        elif p.get("positionType") is not None:
            try:
                pos_side = "short" if int(float(p["positionType"])) == 2 else "long"
            except (TypeError, ValueError):
                pos_side = "long"
        else:
            pos_side = "long"
        ts_raw = p.get("updatedTime") or p.get("uTime") or p.get("utime") or p.get("closeTime") or p.get("time") or p.get("updateTime") or 0
        try:
            t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
        except (TypeError, ValueError):
            t_sec = 0
        qty_raw = p.get("closeTotalPos") or p.get("openTotalPos") or p.get("closedSize") or p.get("closed_size") or p.get("accum_size") or p.get("max_size") or p.get("closeVol") or p.get("size") or 0
        try:
            qty = round(abs(float(qty_raw)), 6)
        except (TypeError, ValueError):
            qty = 0.0
        if sym and t_sec > 0:
            # Allow +/- 3 seconds skew between API ms timestamp and CSV second timestamp
            for dt in (-3, -2, -1, 0, 1, 2, 3):
                fingerprints.add(("pos", sym, pos_side, t_sec + dt, qty))
        return

    if is_fill_bucket:
        ord_id = str(p.get("orderId") or p.get("ordId") or p.get("order_id") or "")
        side_raw = str(p.get("side") or "buy").lower()
        ord_side = "sell" if "sell" in side_raw else "buy"
        ts_raw = p.get("createdTime") or p.get("execTime") or p.get("cTime") or p.get("ts") or p.get("time") or p.get("create_time") or 0
        try:
            t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
        except (TypeError, ValueError):
            t_sec = 0
        qty_raw = p.get("execQty") or p.get("baseVolume") or p.get("fillSz") or p.get("qty") or p.get("size") or 0
        px_raw = p.get("execPrice") or p.get("fillPx") or p.get("price") or 0
        try:
            qty = round(abs(float(qty_raw)), 6)
            px = round(abs(float(px_raw)), 6)
        except (TypeError, ValueError):
            qty, px = 0.0, 0.0
        if sym and t_sec > 0 and qty > 0:
            for dt in (-2, -1, 0, 1, 2):
                fingerprints.add(("fill", ord_id or sym, sym, ord_side, t_sec + dt, qty, px))
        return

    if bucket in ("orders", "futures_orders"):
        oid = str(p.get("orderId") or p.get("ordId") or p.get("id") or "")
        if oid:
            fingerprints.add(("order", oid))
        return

    # Binance cashflows & income
    if bucket == "cashflows" or p.get("cf_type"):
        cf_type = str(p.get("cf_type") or "").upper()
        asset = str(p.get("asset") or p.get("coin") or "USDT").upper()
        ts_raw = p.get("time_ms") or p.get("ts") or p.get("time") or 0
        try:
            t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
        except (TypeError, ValueError):
            t_sec = 0
        try:
            amt = round(abs(float(p.get("amount") or 0)), 6)
        except (TypeError, ValueError):
            amt = 0.0
        if cf_type and t_sec > 0:
            t_min = t_sec // 60
            for dm in (-2, -1, 0, 1, 2):
                fingerprints.add(("bn_cf", cf_type, asset, t_min + dm, amt))
        return

    if bucket == "income" or p.get("incomeType"):
        inc_type = str(p.get("incomeType") or "").upper()
        asset = str(p.get("asset") or "USDT").upper()
        ts_raw = p.get("time") or p.get("ts") or 0
        try:
            t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
        except (TypeError, ValueError):
            t_sec = 0
        try:
            amt = round(float(p.get("income") or p.get("amount") or 0), 6)
        except (TypeError, ValueError):
            amt = 0.0
        if inc_type and t_sec > 0:
            for dt in (-2, -1, 0, 1, 2):
                fingerprints.add(("bn_inc", inc_type, asset, t_sec + dt, amt))
        return

    # Transfers & bills
    src = str(p.get("_source") or "")
    coin = str(p.get("coin") or p.get("currency") or p.get("ccy") or p.get("asset") or "USDT").upper()
    ts_raw = p.get("createdTime") or p.get("ts") or p.get("cTime") or p.get("time") or p.get("time_ms") or p.get("createTime") or p.get("successAt") or 0
    try:
        t_sec = int(float(ts_raw) / 1000.0) if float(ts_raw) > 1e11 else int(float(ts_raw))
    except (TypeError, ValueError):
        t_sec = 0
    amt_raw = p.get("size") or p.get("amount") or p.get("amt") or p.get("change") or 0
    try:
        amt = round(float(amt_raw), 6)
    except (TypeError, ValueError):
        amt = 0.0
    if src in ("v3_deposit", "v3_withdraw") or bucket in ("deposits", "withdrawals"):
        direction = "deposit" if (src == "v3_deposit" or bucket == "deposits") else "withdraw"
        t_min = t_sec // 60
        for dm in (-1, 0, 1):
            fingerprints.add(("transfer", direction, coin, t_min + dm, abs(amt)))
    elif t_sec > 0:
        b_type = str(p.get("type") or p.get("businessType") or "").lower()
        for dt in (-1, 0, 1):
            fingerprints.add(("bill", coin, t_sec + dt, amt, b_type))


def _resolve_account_uid(store: LedgerStore, account_id: str) -> str:
    scope = store.venue_scope(account_id)
    uid = str(scope.get_kv("account_uid") or "").strip()
    if uid:
        return uid
    lb = scope.get_kv("live_bundle")
    if isinstance(lb, dict):
        uid = str(lb.get("uid") or "").strip()
        if uid:
            return uid
    snap = scope.get_kv("snapshot")
    if isinstance(snap, dict):
        uid = str(snap.get("uid") or "").strip()
    return uid


def _analyze_import(
    store: LedgerStore,
    account_id: str,
    files: Sequence[tuple[str, bytes]],
    *,
    tz_offset_hours: int = 8,
    batch_id: str = "",
) -> dict[str, Any]:
    adapter_id = parse_adapter_id(account_id)
    if adapter_id not in _VENUE_TARGET_BUCKETS:
        raise ValueError(f"Unsupported exchange adapter: {adapter_id}")

    tables = extract_tabular_files(files)
    account_uid = _resolve_account_uid(store, account_id)
    detected_uids = sorted({t.detected_uid for t in tables if t.detected_uid})
    uid_mismatch = bool(account_uid and detected_uids and any(u != account_uid for u in detected_uids))

    existing_ids, existing_fps = _extract_existing_index(store, account_id, adapter_id)
    seen_batch_ids: dict[str, set[str]] = {}
    seen_batch_fps: set[tuple[Any, ...]] = set()

    file_summaries: list[FilePreviewSummary] = []
    new_records: list[ParsedRecord] = []
    totals = {"files": len(tables), "parsed": 0, "new": 0, "duplicates": 0, "skipped_files": 0}
    category_counts: dict[str, dict[str, int]] = {}

    for table in tables:
        cat, skip_reason = _classify_table(table)
        if cat == "skipped":
            totals["skipped_files"] += 1
            file_summaries.append(
                FilePreviewSummary(
                    filename=table.source_name,
                    status="skipped",
                    total_rows=table.raw_row_count,
                    reason=skip_reason,
                    detected_uid=table.detected_uid,
                )
            )
            continue

        f_parsed = 0
        f_new = 0
        f_dup = 0
        f_skipped = 0
        min_ms = 0
        max_ms = 0

        for idx, row in enumerate(table.rows):
            rec = _build_venue_record(
                adapter_id,
                cat,
                row,
                tz_offset_hours=tz_offset_hours,
                batch_id=batch_id,
                source_file=table.source_name,
                row_idx=idx,
            )
            if rec is None:
                f_skipped += 1
                continue
            f_parsed += 1
            ms_val = int(rec.sort_ts * 1000) if rec.sort_ts < 1e11 else int(rec.sort_ts)
            if ms_val > 0:
                min_ms = ms_val if min_ms == 0 else min(min_ms, ms_val)
                max_ms = max(max_ms, ms_val)

            bucket_existing = existing_ids.get(rec.target_bucket, set())
            bucket_seen = seen_batch_ids.setdefault(rec.target_bucket, set())
            if rec.category == "fills":
                raw_inner_id = str(
                    rec.payload.get("execId")
                    or rec.payload.get("tradeId")
                    or rec.payload.get("id")
                    or ""
                )
            elif rec.category == "orders":
                raw_inner_id = str(rec.payload.get("orderId") or rec.payload.get("ordId") or "")
            elif rec.category == "positions":
                raw_inner_id = str(rec.payload.get("positionId") or rec.payload.get("posId") or "")
            else:
                raw_inner_id = str(
                    rec.payload.get("cf_key")
                    or rec.payload.get("txId")
                    or rec.payload.get("billId")
                    or ""
                )

            is_dup = (
                rec.record_id in bucket_existing
                or rec.record_id in bucket_seen
                or (bool(raw_inner_id) and raw_inner_id in bucket_existing)
                or (rec.fingerprint is not None and rec.fingerprint in existing_fps)
            )
            if is_dup:
                f_dup += 1
                continue

            f_new += 1
            bucket_seen.add(rec.record_id)
            new_records.append(rec)

        totals["parsed"] += f_parsed
        totals["new"] += f_new
        totals["duplicates"] += f_dup
        # Note: mixed files (e.g. Binance 交易流水) may emit both bills and transfers
        cat_stat = category_counts.setdefault(cat, {"label_zh": _CATEGORY_ZH.get(cat, cat), "new": 0, "duplicates": 0})
        cat_stat["new"] += f_new
        cat_stat["duplicates"] += f_dup

        file_summaries.append(
            FilePreviewSummary(
                filename=table.source_name,
                status="parsed",
                category=cat,
                category_zh=_CATEGORY_ZH.get(cat, cat),
                total_rows=table.raw_row_count,
                parsed_rows=f_parsed,
                new_rows=f_new,
                duplicate_rows=f_dup,
                skipped_rows=f_skipped,
                detected_uid=table.detected_uid,
                min_time_bj=_fmt_bj_ms(min_ms),
                max_time_bj=_fmt_bj_ms(max_ms),
            )
        )

    return {
        "account_id": account_id,
        "adapter_id": adapter_id,
        "account_uid": account_uid,
        "detected_uids": detected_uids,
        "uid_mismatch": uid_mismatch,
        "uid_error": (
            f"检测到导出文件 UID（{', '.join(detected_uids)}）与当前账号 UID（{account_uid}）不一致，已拦截导入以防串账。"
            if uid_mismatch
            else ""
        ),
        "tz_offset_hours": tz_offset_hours,
        "totals": totals,
        "categories": category_counts,
        "files": [vars(s) for s in file_summaries],
        "_new_records": new_records,
    }


def preview_venue_import(
    store: LedgerStore,
    account_id: str,
    files: Sequence[tuple[str, bytes]],
    *,
    tz_offset_hours: int = 8,
) -> dict[str, Any]:
    res = _analyze_import(store, account_id, files, tz_offset_hours=tz_offset_hours)
    res.pop("_new_records", None)
    return res


def commit_venue_import(
    store: LedgerStore,
    account_id: str,
    files: Sequence[tuple[str, bytes]],
    *,
    tz_offset_hours: int = 8,
) -> dict[str, Any]:
    batch_id = f"imp_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    res = _analyze_import(store, account_id, files, tz_offset_hours=tz_offset_hours, batch_id=batch_id)
    if res["uid_mismatch"]:
        raise ValueError(res["uid_error"])

    new_records: list[ParsedRecord] = res.pop("_new_records")
    adapter_id = res["adapter_id"]
    written_by_bucket: dict[str, list[str]] = {}

    if new_records:
        if adapter_id in STREAM_VENUES:
            scope = store.venue_scope(account_id)
            grouped: dict[str, list[ParsedRecord]] = {}
            for rec in new_records:
                grouped.setdefault(rec.target_bucket, []).append(rec)
            for stream, recs in grouped.items():
                scope.upsert_records(
                    stream,
                    [r.payload for r in recs],
                    key_fn=lambda _payload, idx, _recs=recs: _recs[idx].record_id,
                    ts_fn=lambda _payload, _map={id(r.payload): r.sort_ts for r in recs}: _map.get(id(_payload), 0.0),
                    keep_existing=True,
                )
                written_by_bucket[stream] = [r.record_id for r in recs]
        else:
            # Snapshot venues: append deduplicated records to snapshot arrays without overwriting API data
            scope = store.venue_scope(account_id)
            snap = scope.get_kv("snapshot")
            snap_dict = dict(snap) if isinstance(snap, dict) else {"_imported_only": True}
            for rec in new_records:
                arr = list(snap_dict.get(rec.target_bucket) or [])
                arr.append(rec.payload)
                snap_dict[rec.target_bucket] = arr
                written_by_bucket.setdefault(rec.target_bucket, []).append(rec.record_id)
            store.upsert_plugin_snapshot(account_id, snap_dict, merge_history=False)

        batch_meta = {
            "batch_id": batch_id,
            "created_at_sec": int(time.time()),
            "created_at_bj": _fmt_bj_ms(int(time.time() * 1000)),
            "tz_offset_hours": tz_offset_hours,
            "file_count": res["totals"]["files"],
            "new_count": len(new_records),
            "duplicate_count": res["totals"]["duplicates"],
            "categories": res["categories"],
            "source_files": sorted({r.source_file for r in new_records})[:20],
            "written_by_bucket": written_by_bucket,
        }
        scope = store.venue_scope(account_id)
        batches = list(scope.get_kv(IMPORT_BATCHES_KV_KEY, []) or [])
        batches.insert(0, batch_meta)
        scope.set_kv(IMPORT_BATCHES_KV_KEY, batches[:50])

    res["batch_id"] = batch_id if new_records else ""
    res["committed"] = True
    return res


def list_import_batches(store: LedgerStore, account_id: str) -> list[dict[str, Any]]:
    batches = store.venue_scope(account_id).get_kv(IMPORT_BATCHES_KV_KEY, []) or []
    out: list[dict[str, Any]] = []
    for b in batches:
        if not isinstance(b, dict):
            continue
        out.append(
            {
                "batch_id": b.get("batch_id", ""),
                "created_at_sec": b.get("created_at_sec", 0),
                "created_at_bj": b.get("created_at_bj", ""),
                "file_count": b.get("file_count", 0),
                "new_count": b.get("new_count", 0),
                "duplicate_count": b.get("duplicate_count", 0),
                "categories": b.get("categories") or {},
                "source_files": b.get("source_files") or [],
            }
        )
    return out


def rollback_import_batch(store: LedgerStore, account_id: str, batch_id: str) -> dict[str, Any]:
    adapter_id = parse_adapter_id(account_id)
    scope = store.venue_scope(account_id)
    batches = list(scope.get_kv(IMPORT_BATCHES_KV_KEY, []) or [])
    target = next((b for b in batches if isinstance(b, dict) and b.get("batch_id") == batch_id), None)
    if target is None:
        raise KeyError(f"Import batch not found: {batch_id}")

    deleted_total = 0
    written_by_bucket: Mapping[str, list[str]] = target.get("written_by_bucket") or {}
    if adapter_id in STREAM_VENUES:
        for stream, rec_ids in written_by_bucket.items():
            deleted_total += scope.delete_records(stream, rec_ids)
    else:
        snap = scope.get_kv("snapshot")
        if isinstance(snap, dict):
            snap_dict = dict(snap)
            for field_name in written_by_bucket:
                old_arr = snap_dict.get(field_name)
                if isinstance(old_arr, list):
                    kept = [x for x in old_arr if not (isinstance(x, dict) and x.get("_import_batch_id") == batch_id)]
                    deleted_total += len(old_arr) - len(kept)
                    snap_dict[field_name] = kept
            store.upsert_plugin_snapshot(account_id, snap_dict, merge_history=False)

    remaining = [b for b in batches if not (isinstance(b, dict) and b.get("batch_id") == batch_id)]
    scope.set_kv(IMPORT_BATCHES_KV_KEY, remaining)
    return {"batch_id": batch_id, "deleted_count": deleted_total, "remaining_batches": len(remaining)}
