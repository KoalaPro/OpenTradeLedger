from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Mapping
from urllib.parse import urljoin, urlparse

import httpx

from opentradeledger.core.copy_watcher_alerts import (
    ORDER_HISTORY_WINDOW_MS,
    fmt_bj_ms,
)
from opentradeledger.core.copy_watcher_closes import close_summary
from opentradeledger.core.network_errors import HTTP_CLIENT_ERRORS
from opentradeledger.security.readonly_guard import ReadOnlyGuardError

DEFAULT_BINANCE_WEB_BASE_URL = "https://www.binance.com"
DEFAULT_BINANCE_FAPI_BASE_URL = "https://fapi.binance.com"
BINANCE_COPY_DETAIL_PATH = "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/detail"
BINANCE_OPEN_POSITIONS_PATH = "/bapi/futures/v1/friendly/future/copy-trade/lead-data/positions"
BINANCE_ORDER_HISTORY_PATH = "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history"
BINANCE_POSITION_HISTORY_PATH = "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/position-history"
_ALLOWED_PUBLIC_QUERY_POST_PATHS = frozenset(
    {
        BINANCE_ORDER_HISTORY_PATH,
        BINANCE_POSITION_HISTORY_PATH,
    }
)
_FORBIDDEN_AUTH_HEADERS = frozenset({"x-mbx-apikey", "authorization", "apikey"})
_PORTFOLIO_ID_RE = re.compile(r"(?<!\d)(\d{15,22})(?!\d)")
_BINANCE_PAGE = r"(?i:https://(?:www\.)?binance\.com)/(?:[a-zA-Z]{2}(?:-[a-zA-Z]{2,4})?/)?"
_SHARE_URL_RE = re.compile(_BINANCE_PAGE + r"qr/dplk[a-zA-Z0-9]+/?")
_LEAD_URL_RE = re.compile(_BINANCE_PAGE + r"copy-trading/lead-details/([0-9]{15,22})/?")
_PASTED_URL_RE = re.compile(r"https?://[^\s<>\[\]()\u3000-\u9fff，；（）]+", re.IGNORECASE)
WATCHER_META_KEY = "copy_watcher_state_v1"
_HISTORY_POST_MIN_INTERVAL_SEC = 2.6
_HISTORY_BUSY_BACKOFF_SECS = (2.8, 4.5, 6.5)
DEFAULT_HTTP_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
}


class CopyWatcherError(RuntimeError):
    """Raised when public copy-trading probing fails."""


class SharePageRequired(ValueError):
    def __init__(self, share_url: str):
        super().__init__("请用浏览器打开币安分享页，再复制跳转后的带单员主页地址粘贴到这里。")
        self.share_url = share_url


class IncompleteOrderHistory(CopyWatcherError):
    """The position endpoint succeeded even though detailed orders are unavailable."""

    def __init__(self, reason: str, settlements: dict):
        super().__init__(reason)
        self.settlements = settlements


def _public_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


@dataclass(frozen=True)
class PortfolioSlotSnapshot:
    portfolio_id: str
    nickname: str
    status: str
    portfolio_type: str
    current_copy_count: int
    max_copy_count: int
    min_copy_usd: float
    profit_sharing_rate: str
    aum_usd: float | None = None
    copier_assets_usd: float | None = None
    lead_margin_balance_usd: float | None = None
    # None skips this trade poll. An empty list clears any previous disclosure.
    public_position_leverages: list[dict[str, Any]] | None = None
    leverage_lookup_failed: bool = False

    @property
    def available_slots(self) -> int:
        return max(0, self.max_copy_count - self.current_copy_count)

    @property
    def has_open_slot(self) -> bool:
        return self.status == "ACTIVE" and self.max_copy_count > 0 and self.available_slots > 0

    @property
    def lead_url(self) -> str:
        return f"https://www.binance.com/zh-CN/copy-trading/lead-details/{self.portfolio_id}"

    @property
    def app_deeplink(self) -> str:
        encoded = base64.urlsafe_b64encode(self.lead_url.encode("utf-8")).decode("ascii").rstrip("=")
        return f"bnc://app.binance.com/webview/webview?type=default&url={encoded}"


@dataclass(frozen=True)
class LeadOrderRecord:
    order_time_ms: int
    time_bj: str
    symbol: str
    side: str
    position_side: str
    action_zh: str
    action_en: str
    order_type: str
    executed_qty: float
    avg_price: float
    realized_pnl: float
    order_id: str = ""
    one_way_reduction: bool = False
    pnl_disclosed: bool = True


@dataclass(frozen=True)
class InferredOpenPosition:
    symbol: str
    position_side: str
    side_zh: str
    qty: float
    avg_entry_price: float
    notional_usd: float
    mark_price: float
    unrealized_pnl_usd: float
    unrealized_roi_pct: float
    opened_at_bj: str
    last_action_bj: str
    opened_at_ms: int = 0


@dataclass(frozen=True)
class LeadTradeActivity:
    inferred_positions: tuple[InferredOpenPosition, ...]
    recent_orders: tuple[LeadOrderRecord, ...]
    orders: tuple[LeadOrderRecord, ...]
    uncertain_symbols: tuple[str, ...]
    close_summary: dict[str, Any]


def extract_portfolio_ids(raw: str) -> tuple[str, ...]:
    """Extract unique 15-22 digit Binance leadPortfolioIds preserving order from share text, URLs, or lists."""
    matches = _PORTFOLIO_ID_RE.findall(raw or "")
    seen: set[str] = set()
    ordered: list[str] = []
    for pid in matches:
        if pid not in seen:
            seen.add(pid)
            ordered.append(pid)
    return tuple(ordered)


def _watch_target_inputs(raw: str) -> tuple[str, ...]:
    """Keep mobile share codes intact, with numeric IDs still accepted in pasted text."""
    values: list[str] = []
    start = 0
    for match in _PASTED_URL_RE.finditer(raw):
        values.extend(extract_portfolio_ids(raw[start:match.start()]))
        url = re.split(r"[?#]", match.group(), maxsplit=1)[0].rstrip(".,;")
        lead = _LEAD_URL_RE.fullmatch(url)
        if lead:
            values.append(lead[1])
        elif _SHARE_URL_RE.fullmatch(url):
            values.append(url.rstrip("/"))
        elif "/qr/" not in url.lower():
            values.extend(extract_portfolio_ids(match.group()))
        start = match.end()
    values.extend(extract_portfolio_ids(raw[start:]))
    return tuple(dict.fromkeys(values))


def _classify_order_action(side: str, position_side: str) -> tuple[str, str]:
    s = (side or "").upper()
    ps = (position_side or "").upper()
    if ps == "LONG":
        return ("开多", "Open Long") if s == "BUY" else ("平多", "Close Long")
    if ps == "SHORT":
        return ("开空", "Open Short") if s == "SELL" else ("平空", "Close Short")
    return ("买入", "Buy") if s == "BUY" else ("卖出", "Sell")


class PublicCopyWatcherClient:
    """Strictly keyless read-only client for Binance public copy-trading endpoints."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        proxy_url: str = "",
        web_base_url: str = DEFAULT_BINANCE_WEB_BASE_URL,
        fapi_base_url: str = DEFAULT_BINANCE_FAPI_BASE_URL,
    ) -> None:
        self.web_base_url = web_base_url.rstrip("/")
        self.fapi_base_url = fapi_base_url.rstrip("/")
        self._owns_client = client is None
        self._last_history_post_mono: dict[str, float] = {}
        clean_proxy = (proxy_url or "").strip() or None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.5),
            follow_redirects=True,
            headers=DEFAULT_HTTP_HEADERS,
            proxy=clean_proxy,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _assert_no_auth_headers(self) -> None:
        for hdr_name in self._client.headers.keys():
            if hdr_name.lower() in _FORBIDDEN_AUTH_HEADERS:
                raise ReadOnlyGuardError(
                    f"Authenticated header {hdr_name!r} is strictly forbidden on public copy-trade watcher"
                )

    async def resolve_share_url(self, share_url: str) -> str:
        self._assert_no_auth_headers()
        url = share_url
        visited: set[str] = set()
        while _SHARE_URL_RE.fullmatch(url) and url not in visited and len(visited) < 3:
            visited.add(url)
            try:
                async with self._client.stream(
                    "GET", url, headers={"Accept": "text/html"}, follow_redirects=False,
                ) as response:
                    if not response.has_redirect_location:
                        break
                    location = urljoin(url, response.headers["Location"])
            except (ValueError, *HTTP_CLIENT_ERRORS):
                break
            url = re.split(r"[?#]", location, maxsplit=1)[0]
            lead = _LEAD_URL_RE.fullmatch(url)
            if lead:
                return lead[1]
        raise SharePageRequired(share_url)

    async def _public_get(self, url: str, params: Mapping[str, Any] | None = None) -> httpx.Response:
        if not url.startswith("https://"):
            raise ReadOnlyGuardError(f"Public copy watcher requires https:// URL, got {url!r}")
        self._assert_no_auth_headers()
        try:
            return await self._client.request("GET", url, params=params)
        except HTTP_CLIENT_ERRORS as exc:
            err_detail = f"{type(exc).__name__}: {exc}".rstrip(": ")
            raise CopyWatcherError(f"Network error probing Binance public page ({err_detail})") from exc

    async def _public_post(self, url: str, json_body: Mapping[str, Any]) -> httpx.Response:
        if not url.startswith("https://"):
            raise ReadOnlyGuardError(f"Public copy watcher requires https:// URL, got {url!r}")
        parsed = urlparse(url)
        if parsed.path not in _ALLOWED_PUBLIC_QUERY_POST_PATHS:
            raise ReadOnlyGuardError(f"Non-whitelisted POST path blocked by read-only guard: {parsed.path}")
        self._assert_no_auth_headers()
        try:
            return await self._client.request(
                "POST",
                url,
                json=dict(json_body),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        except HTTP_CLIENT_ERRORS as exc:
            err_detail = f"{type(exc).__name__}: {exc}".rstrip(": ")
            raise CopyWatcherError(f"Network error querying Binance public history ({err_detail})") from exc

    async def _public_position_leverages(self, pid: str) -> list[dict[str, Any]] | None:
        try:
            resp = await self._public_get(f"{self.web_base_url}{BINANCE_OPEN_POSITIONS_PATH}", {"portfolioId": pid})
            body = resp.json() if resp.status_code == 200 else None
        except (CopyWatcherError, ValueError):
            return None
        if not isinstance(body, Mapping) or body.get("code") != "000000" or not isinstance(body.get("data"), list):
            return None
        positions = []
        for row in body["data"]:
            if not isinstance(row, Mapping):
                continue
            amount = _public_number(row.get("positionAmount"))
            leverage = _public_number(row.get("leverage"))
            symbol = str(row.get("symbol") or "").strip().upper()
            side = str(row.get("positionSide") or "").upper()
            if not symbol or not amount:
                continue
            basis = {}
            if leverage is None or leverage <= 0:
                notional = _public_number(row.get("notional"))
                margin = _public_number(row.get("positionInitialMargin"))
                if not notional or margin is None or margin <= 0:
                    continue
                leverage = round(abs(notional) / margin, 2)
                if not math.isfinite(leverage) or leverage < 1:
                    continue
                basis = {"basis": "position_initial_margin"}
            if side == "BOTH":
                side = "LONG" if amount > 0 else "SHORT"
            if side in ("LONG", "SHORT"):
                positions.append({"symbol": symbol, "position_side": side, "leverage": leverage, **basis})
        return positions

    async def fetch_slot_snapshot(self, portfolio_id: str, *, refresh_positions: bool = True) -> PortfolioSlotSnapshot:
        pid = (portfolio_id or "").strip()
        if not pid:
            raise CopyWatcherError("Portfolio ID must not be empty")
        url = f"{self.web_base_url}{BINANCE_COPY_DETAIL_PATH}"
        resp = await self._public_get(url, params={"portfolioId": pid})
        if resp.status_code != 200:
            raise CopyWatcherError(f"Binance lead detail returned HTTP {resp.status_code} for {pid}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise CopyWatcherError(f"Binance lead detail returned invalid JSON for {pid}") from exc
        if not isinstance(payload, Mapping) or str(payload.get("code") or "") != "000000":
            msg = payload.get("message") if isinstance(payload, Mapping) else ""
            raise CopyWatcherError(f"Invalid or private Binance portfolio ID {pid} ({msg or 'not found'})")
        info = payload.get("data")
        if not isinstance(info, Mapping) or not info.get("leadPortfolioId"):
            raise CopyWatcherError(f"Portfolio {pid} not found or closed on Binance Copy Trading")

        min_usd_raw = info.get("fixedAmountMinCopyUsd")
        if min_usd_raw is None:
            min_usd_raw = info.get("fixedRadioMinCopyUsd")

        leverages = None
        leverage_lookup_failed = False
        if info.get("positionShow") is not True:
            leverages = []
        elif refresh_positions:
            leverages = await self._public_position_leverages(pid)
            if leverages is None:
                leverages = []
                leverage_lookup_failed = True

        return PortfolioSlotSnapshot(
            portfolio_id=str(info.get("leadPortfolioId") or pid).strip(),
            nickname=str(info.get("nickname") or pid).strip(),
            status=str(info.get("status") or "").strip().upper(),
            portfolio_type=str(info.get("portfolioType") or "PUBLIC").strip().upper(),
            current_copy_count=int(info.get("currentCopyCount") or 0),
            max_copy_count=int(info.get("maxCopyCount") or 0),
            min_copy_usd=float(min_usd_raw or 0.0),
            profit_sharing_rate=str(info.get("profitSharingRate") or ""),
            aum_usd=_public_number(info.get("aumAmount")),
            copier_assets_usd=_public_number(info.get("copyAum")),
            lead_margin_balance_usd=_public_number(info.get("marginBalance")),
            public_position_leverages=leverages,
            leverage_lookup_failed=leverage_lookup_failed,
        )

    async def _fetch_mark_price(self, symbol: str) -> float:
        try:
            resp = await self._public_get(
                f"{self.fapi_base_url}/fapi/v1/premiumIndex",
                params={"symbol": symbol},
            )
            if resp.status_code == 200:
                body = resp.json()
                if isinstance(body, Mapping):
                    mark = _public_number(body.get("markPrice"))
                    if mark is not None and mark > 0:
                        return mark
        except Exception:
            pass
        return 0.0

    async def _history_page(self, path: str, query: dict[str, Any]) -> tuple[list, int | None]:
        endpoint = path.rsplit("/", 1)[-1]
        pid = query["portfolioId"]
        backoffs = _HISTORY_BUSY_BACKOFF_SECS if self._owns_client else (0.0,)
        max_attempts = 1 + len(backoffs)
        for attempt in range(max_attempts):
            if self._owns_client:
                last_mono = self._last_history_post_mono.get(path, 0.0)
                if last_mono > 0.0:
                    wait_s = _HISTORY_POST_MIN_INTERVAL_SEC - (time.monotonic() - last_mono)
                    if wait_s > 0.0:
                        await asyncio.sleep(wait_s)
            response = await self._public_post(f"{self.web_base_url}{path}", query)
            if self._owns_client:
                self._last_history_post_mono[path] = time.monotonic()
            if response.status_code in {429, 500, 502, 503, 504}:
                if attempt + 1 < max_attempts:
                    if self._owns_client:
                        await asyncio.sleep(backoffs[attempt])
                    continue
                raise CopyWatcherError(f"Binance {endpoint} HTTP {response.status_code} for {pid}")
            if response.status_code != 200:
                raise CopyWatcherError(f"Binance {endpoint} HTTP {response.status_code} for {pid}")
            try:
                payload = response.json()
            except ValueError as exc:
                raise CopyWatcherError(f"Binance {endpoint} returned invalid JSON for {pid}") from exc
            code = str(payload.get("code") or "").strip() if isinstance(payload, Mapping) else ""
            if code in {"11012005", "-1003", "429"}:
                if attempt + 1 < max_attempts:
                    if self._owns_client:
                        await asyncio.sleep(backoffs[attempt])
                    continue
                msg = str(payload.get("message") or payload.get("msg") or "system is currently busy").strip()
                raise CopyWatcherError(f"Binance {endpoint} busy (code={code}): {msg}")
            data = payload.get("data") if isinstance(payload, Mapping) and code == "000000" else None
            if not isinstance(data, Mapping) or not isinstance(data.get("list"), list):
                msg = (
                    str(payload.get("message") or payload.get("msg") or "").strip()
                    if isinstance(payload, Mapping)
                    else ""
                )
                detail = f" (code={code}: {msg})" if (code and code != "000000") else ""
                raise CopyWatcherError(f"Binance {endpoint} unavailable for {pid}{detail}")
            total = data.get("total")
            if total is not None and not str(total).isdigit():
                raise CopyWatcherError(f"Binance {endpoint} incomplete: invalid total")
            return data["list"], int(total) if total is not None else None
        raise CopyWatcherError(f"Binance {endpoint} unavailable for {pid}")

    async def _order_history(self, pid: str, start: int, end: int) -> list:
        size = 200
        page_cap = size
        lo, hi = start, end
        lower, upper = start, end
        moved = False
        inclusive_end = False
        collected: list = []

        def row_ts(row: Any) -> int:
            return int(row.get("orderUpdateTime") or row.get("orderTime") or 0) if isinstance(row, Mapping) else 0

        while True:
            raw_rows, total = await self._history_page(BINANCE_ORDER_HISTORY_PATH, {
                "portfolioId": pid, "startTime": lo, "endTime": hi, "pageSize": size,
            })
            if not moved:
                if not raw_rows:
                    if (total or 0) > 0:
                        raise CopyWatcherError("Binance order-history incomplete: order count cannot be verified")
                    return []
                if total is not None and 10 <= len(raw_rows) < min(size, total):
                    page_cap = len(raw_rows)
                if len(raw_rows) < page_cap:
                    return raw_rows

            # Binance filters by update time (`startTime <= orderUpdateTime < endTime`,
            # or `<= endTime` on inclusive feeds). Reject an ignored time filter.
            for row in raw_rows:
                if not lo <= row_ts(row) <= hi:
                    raise CopyWatcherError("Binance order-history incomplete: time filter ignored")

            if moved and any(row_ts(row) > upper for row in raw_rows):
                inclusive_end = True
            rows = [row for row in raw_rows if lower <= row_ts(row) <= upper] if moved else raw_rows
            if len(raw_rows) < page_cap:
                collected.extend(rows)
                return collected
            if not rows:
                if inclusive_end and hi > upper:
                    hi = upper
                    continue
                raise CopyWatcherError("Binance order-history incomplete: order count cannot be verified")

            timestamps = [row_ts(row) for row in rows]
            oldest, newest = min(timestamps), max(timestamps)
            if oldest == newest:
                if inclusive_end and hi > upper:
                    hi = upper
                    continue
                raise CopyWatcherError("Binance order-history incomplete: order count cannot be verified")

            moved = True
            if row_ts(rows[0]) < row_ts(rows[-1]):
                collected.extend(row for row in rows if row_ts(row) < newest)
                lower = lo = newest
            else:
                collected.extend(row for row in rows if row_ts(row) > oldest)
                upper = oldest
                hi = oldest if inclusive_end else oldest + 1

    async def _position_history(self, pid: str, start: int) -> list:
        size, page_number = 200, 1
        page_cap = size
        collected: dict[str, dict] = {}
        while True:
            rows, total = await self._history_page(BINANCE_POSITION_HISTORY_PATH, {
                "portfolioId": pid, "pageNumber": page_number, "pageSize": size,
            })
            if page_number == 1:
                if not rows and (total or 0) > 0:
                    raise CopyWatcherError("Binance position-history incomplete: page did not advance")
                if total is not None and 10 <= len(rows) < min(size, total):
                    page_cap = len(rows)
            previous = len(collected)
            for row in rows:
                if isinstance(row, dict):
                    collected[json.dumps(row, sort_keys=True)] = row
            if ((page_number == 1 and total == len(rows)) or len(rows) < page_cap
                    or (rows and all(0 < int(r.get("closed") or r.get("updateTime") or 0) < start for r in rows))):
                return list(collected.values())
            if len(collected) == previous:
                raise CopyWatcherError("Binance position-history incomplete: page did not advance")
            page_number += 1

    async def fetch_trade_activity(
        self,
        portfolio_id: str,
        *,
        now_ms: int | None = None,
        recent_limit: int = 15,
    ) -> LeadTradeActivity:
        pid = (portfolio_id or "").strip()
        cur_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        start_ms = max(0, cur_ms - ORDER_HISTORY_WINDOW_MS)

        pos_list = await self._position_history(pid, start_ms)

        latest_all_closed_ms: dict[tuple[str, str], int] = {}
        latest_symbol_closed_ms: dict[str, int] = {}
        for row in pos_list:
            if not isinstance(row, Mapping):
                continue
            if str(row.get("status") or "").strip().upper() != "ALL CLOSED":
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            side_up = str(row.get("side") or "").strip().upper()
            closed_ts = int(row.get("closed") or row.get("updateTime") or 0)
            if sym and start_ms <= closed_ts <= cur_ms and closed_ts > 0:
                if side_up in ("LONG", "SHORT") and closed_ts > latest_all_closed_ms.get((sym, side_up), 0):
                    latest_all_closed_ms[(sym, side_up)] = closed_ts
                if side_up in ("LONG", "SHORT", "BOTH", "") and closed_ts > latest_symbol_closed_ms.get(sym, 0):
                    latest_symbol_closed_ms[sym] = closed_ts

        try:
            raw_orders = await self._order_history(pid, start_ms, cur_ms)
        except CopyWatcherError as exc:
            raise IncompleteOrderHistory(str(exc), close_summary(pos_list, [], start_ms, cur_ms)) from exc

        parsed_orders: list[LeadOrderRecord] = []
        for o in raw_orders:
            if not isinstance(o, Mapping):
                continue
            qty = float(o.get("executedQty") or 0.0)
            price = float(o.get("avgPrice") or 0.0)
            if qty <= 0.0 or price <= 0.0:
                continue
            ts_ms = int(o.get("orderTime") or o.get("orderUpdateTime") or 0)
            sym = str(o.get("symbol") or "").strip().upper()
            side = str(o.get("side") or "").strip().upper()
            pside = str(o.get("positionSide") or "BOTH").strip().upper()
            otype = str(o.get("type") or "MARKET").strip().upper()
            pnl = _public_number(o.get("totalPnl"))
            act_zh, act_en = _classify_order_action(side, pside)
            parsed_orders.append(
                LeadOrderRecord(
                    order_time_ms=ts_ms,
                    time_bj=fmt_bj_ms(ts_ms),
                    symbol=sym,
                    side=side,
                    position_side=pside,
                    action_zh=act_zh,
                    action_en=act_en,
                    order_type=otype,
                    executed_qty=qty,
                    avg_price=price,
                    realized_pnl=pnl or 0.0,
                    pnl_disclosed=pnl is not None,
                    order_id=str(o.get("orderId") or o.get("id") or ""),
                )
            )

        parsed_orders.sort(key=lambda r: r.order_time_ms, reverse=True)

        ledgers: dict[tuple[str, str], list[float]] = {}
        both_ledgers: dict[str, list[float]] = {}
        for index in reversed(range(len(parsed_orders))):
            rec = parsed_orders[index]
            if rec.position_side in ("LONG", "SHORT"):
                key = (rec.symbol, rec.position_side)
                if rec.order_time_ms <= latest_all_closed_ms.get(key, 0):
                    continue
                st = ledgers.setdefault(key, [0.0, 0.0, 0.0, 0.0])
                is_open_leg = (rec.position_side == "LONG" and rec.side == "BUY") or (
                    rec.position_side == "SHORT" and rec.side == "SELL"
                )
                if is_open_leg:
                    if st[0] <= 1e-9:
                        st[2] = float(rec.order_time_ms)
                    total_cost = st[0] * st[1] + rec.executed_qty * rec.avg_price
                    st[0] += rec.executed_qty
                    st[1] = total_cost / st[0]
                    st[3] = float(rec.order_time_ms)
                else:
                    st[0] = max(0.0, st[0] - rec.executed_qty)
                    st[3] = float(rec.order_time_ms)
                    if st[0] <= 1e-8:
                        st[0] = 0.0
                        st[1] = 0.0
                        st[2] = 0.0
            elif rec.position_side == "BOTH" and rec.side in ("BUY", "SELL"):
                base_closed_ms = latest_symbol_closed_ms.get(rec.symbol, 0)
                if base_closed_ms <= 0 or rec.order_time_ms <= base_closed_ms:
                    continue
                st_b = both_ledgers.setdefault(rec.symbol, [0.0, 0.0, 0.0, 0.0])
                delta = rec.executed_qty if rec.side == "BUY" else -rec.executed_qty
                cur_net = st_b[0]
                cur_avg = st_b[1]
                if cur_net * delta < 0:
                    parsed_orders[index] = replace(rec, one_way_reduction=True)
                if abs(cur_net) <= 1e-9:
                    st_b[0] = delta
                    st_b[1] = rec.avg_price
                    st_b[2] = float(rec.order_time_ms)
                    st_b[3] = float(rec.order_time_ms)
                elif (cur_net > 0 and delta > 0) or (cur_net < 0 and delta < 0):
                    new_abs = abs(cur_net) + abs(delta)
                    st_b[1] = (abs(cur_net) * cur_avg + abs(delta) * rec.avg_price) / new_abs
                    st_b[0] = new_abs if cur_net > 0 else -new_abs
                    st_b[3] = float(rec.order_time_ms)
                else:
                    if abs(delta) < abs(cur_net) - 1e-8:
                        rem_abs = abs(cur_net) - abs(delta)
                        st_b[0] = rem_abs if cur_net > 0 else -rem_abs
                        st_b[3] = float(rec.order_time_ms)
                    elif abs(abs(delta) - abs(cur_net)) <= 1e-8:
                        st_b[0] = 0.0
                        st_b[1] = 0.0
                        st_b[2] = 0.0
                        st_b[3] = float(rec.order_time_ms)
                    else:
                        flip_abs = abs(delta) - abs(cur_net)
                        st_b[0] = flip_abs if delta > 0 else -flip_abs
                        st_b[1] = rec.avg_price
                        st_b[2] = float(rec.order_time_ms)
                        st_b[3] = float(rec.order_time_ms)

        for sym_b, (net_q, avg_c, open_ms_b, last_ms_b) in both_ledgers.items():
            if abs(net_q) <= 1e-8:
                continue
            eff_side = "LONG" if net_q > 0 else "SHORT"
            abs_q = abs(net_q)
            if (sym_b, eff_side) in ledgers and ledgers[(sym_b, eff_side)][0] > 1e-8:
                prev_q, prev_avg, prev_open, prev_last = ledgers[(sym_b, eff_side)]
                tot_q = prev_q + abs_q
                ledgers[(sym_b, eff_side)] = [
                    tot_q,
                    (prev_q * prev_avg + abs_q * avg_c) / tot_q,
                    min(prev_open, open_ms_b) if prev_open > 0 else open_ms_b,
                    max(prev_last, last_ms_b),
                ]
            else:
                ledgers[(sym_b, eff_side)] = [abs_q, avg_c, open_ms_b, last_ms_b]

        inferred: list[InferredOpenPosition] = []
        for (sym, pside), (qty, avg_cost, opened_ms, last_ms) in ledgers.items():
            notional = qty * avg_cost
            if qty <= 1e-8 or notional < 5.0:
                continue
            mark = await self._fetch_mark_price(sym)
            if mark > 0.0:
                upnl = (mark - avg_cost) * qty if pside == "LONG" else (avg_cost - mark) * qty
                uroi = (upnl / notional * 100.0) if notional > 0 else 0.0
            else:
                upnl = 0.0
                uroi = 0.0
            inferred.append(
                InferredOpenPosition(
                    symbol=sym,
                    position_side=pside,
                    side_zh="多" if pside == "LONG" else "空",
                    qty=round(qty, 6),
                    avg_entry_price=round(avg_cost, 6),
                    notional_usd=round(notional, 8),
                    mark_price=round(mark, 6),
                    unrealized_pnl_usd=round(upnl, 8),
                    unrealized_roi_pct=round(uroi, 2),
                    opened_at_ms=int(opened_ms),
                    opened_at_bj=fmt_bj_ms(int(opened_ms)),
                    last_action_bj=fmt_bj_ms(int(last_ms)),
                )
            )

        inferred.sort(key=lambda p: p.notional_usd, reverse=True)
        uncertain_syms = {
            o.symbol
            for o in parsed_orders
            if o.position_side not in ("LONG", "SHORT", "BOTH")
            or (o.position_side == "BOTH" and latest_symbol_closed_ms.get(o.symbol, 0) <= 0)
        }
        return LeadTradeActivity(
            inferred_positions=tuple(inferred),
            recent_orders=tuple(parsed_orders[: max(1, recent_limit)]),
            orders=tuple(parsed_orders),
            uncertain_symbols=tuple(sorted(uncertain_syms)),
            close_summary=close_summary(pos_list, raw_orders, start_ms, cur_ms),
        )
