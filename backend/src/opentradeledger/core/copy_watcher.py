"""Built-in keyless public Copy-Trading slot & position radar (`CopyWatcherService`).

Security & Read-Only Guard:
- 100% keyless public queries; strictly forbids carrying any API key or authorization header.
- Enforces HTTP GET everywhere except the two explicitly whitelisted unauthenticated Binance
  public pagination endpoints (`order-history` and `position-history`).
- Zero personal defaults: fresh installations start with an empty target list (`[]`).
"""

from __future__ import annotations

import asyncio
import base64
from collections import Counter, defaultdict
import hashlib
import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import math
import random
import re
import time
from uuid import uuid4
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence
from urllib.parse import urljoin, urlparse

import httpx

from opentradeledger.config import AlertKind, NotificationPolicy, NotificationSettings, UserPreferences
from opentradeledger.core.copy_watcher_closes import close_summary, positions_with_leverage_estimates
from opentradeledger.core.lead_performance import PerformanceCache
from opentradeledger.core.network_errors import HTTP_CLIENT_ERRORS
from opentradeledger.core.notifier import bark_configured, bark_destination, bark_number, dispatch_notification, with_order_details
from opentradeledger.security.readonly_guard import ReadOnlyGuardError

if TYPE_CHECKING:
    from opentradeledger.core.store import LedgerStore

logger = logging.getLogger("opentradeledger.copy_watcher")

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
_BJ_TZ = timezone(timedelta(hours=8))

WATCHER_META_KEY = "copy_watcher_state_v1"
ORDER_HISTORY_WINDOW_MS = 14 * 86_400_000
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


def _legacy_order_keys(orders: Sequence[LeadOrderRecord]) -> dict[str, LeadOrderRecord]:
    """Prefer upstream IDs. Without IDs only multiplicity distinguishes identical fills."""
    occurrences: Counter[str] = Counter()
    result = {}
    for order in orders:
        if order.order_id:
            key = f"{order.symbol}:{order.order_id}"
        else:
            fields = (
                order.order_time_ms,
                order.symbol,
                order.side,
                order.position_side,
                order.order_type,
                order.executed_qty,
                order.avg_price,
                order.realized_pnl,
            )
            digest = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
            occurrences[digest] += 1
            key = f"{digest}:{occurrences[digest]}"
        result[key] = order
    return result


def _order_group(order: LeadOrderRecord) -> str:
    # Public order time has millisecond precision. A bucket may contain several genuine orders.
    return f"{order.order_time_ms}:{order.symbol}:{order.side}:{order.position_side}:{order.order_type}"


def _order_signature(order: LeadOrderRecord) -> list[float]:
    return [order.executed_qty, order.avg_price, order.realized_pnl]


def _match_order_group(
    group: str, orders: list[LeadOrderRecord], slots: list, known_ids: set,
) -> list[tuple[LeadOrderRecord, str]]:
    # Match strong evidence first so that an anonymous correction cannot use another order's slot.
    remaining = dict(enumerate(orders))
    available = dict(enumerate(slots))
    for rule in ("order_id", "same_fill", "anonymous", "id_changed_visibility"):
        for idx, order in list(remaining.items()):
            signature = _order_signature(order)
            for slot, (upstream_id, previous) in available.items():
                if upstream_id and order.order_id and upstream_id != order.order_id:
                    continue
                if rule == "order_id" and not (order.order_id and order.order_id == upstream_id):
                    continue
                if rule == "same_fill" and signature != previous:
                    continue
                if rule == "anonymous" and (order.order_id or upstream_id):
                    continue
                # A known ID at another timestamp is its own event, never an upgrade of this peer.
                if order.order_id and not upstream_id and (order.symbol, order.order_id) in known_ids:
                    continue
                slots[slot] = [order.order_id or upstream_id, signature]
                break
            else:
                continue
            del available[slot], remaining[idx]

    new = []
    for order in remaining.values():
        slot = len(slots)
        slots.append([order.order_id, _order_signature(order)])
        if order.order_id and (order.symbol, order.order_id) in known_ids:
            continue
        new.append((order, f"{group}:{slot}"))
    return new


def _advance_cursor(
    cursor: Any, orders: Sequence[LeadOrderRecord], now_ms: int, previous_orders: Sequence[dict] = (),
) -> tuple[dict, list[tuple[LeadOrderRecord, str]]]:
    initial = not isinstance(cursor, dict)
    floor = int(cursor or max((o.order_time_ms for o in orders), default=now_ms)) if initial else cursor["floor_ms"]
    buckets = {} if initial else dict(cursor.get("buckets", {}))
    legacy = {} if initial else dict(cursor.get("seen", {}))
    if legacy:
        # Restore old hashes using the snapshot from before the poll, then exact matches in the public window.
        previous = []
        for row in previous_orders:
            try:
                previous.append(LeadOrderRecord(**row))
            except (TypeError, KeyError):
                # Older snapshots may predate the order details used in the hash.
                continue
        for batch in (previous, orders):
            for key, order in _legacy_order_keys(batch).items():
                if key in legacy:
                    buckets.setdefault(_order_group(order), []).append([order.order_id, _order_signature(order)])
                    del legacy[key]

    # Very old entries missing from the saved 15-row snapshot may have only an opaque hash and time.
    old_at = defaultdict(list)
    for key, ts in legacy.items():
        if re.fullmatch(r"[0-9a-f]{64}:\d+", key):
            old_at[ts].append(key)
    by_group = defaultdict(list)
    ids_seen = set()
    for order in orders:
        identity = (order.symbol, order.order_id)
        if order.order_time_ms < floor or (order.order_id and identity in ids_seen):
            continue
        if order.order_id:
            ids_seen.add(identity)
        by_group[_order_group(order)].append(order)

    known_ids = {(group.split(":")[1], record_id)
                 for group, rows in buckets.items() for record_id, _ in rows if record_id}
    fresh = []
    for group, rows in by_group.items():
        ts = rows[0].order_time_ms
        matches = _match_order_group(group, rows, buckets.setdefault(group, []), known_ids)
        for event in matches:
            if old_at[ts]:
                # An old anonymous hash exposes only its timestamp. Use each such receipt once.
                del legacy[old_at[ts].pop()]
            elif not initial or ts > floor:
                fresh.append(event)

    newest = max([floor, *legacy.values(), *(int(group.split(":", 1)[0]) for group in buckets)])
    floor = max(floor, (newest if buckets or legacy else now_ms) - ORDER_HISTORY_WINDOW_MS)
    buckets = {group: rows for group, rows in buckets.items() if int(group.split(":", 1)[0]) >= floor}
    return {"floor_ms": floor, "buckets": buckets, "seen": {k: ts for k, ts in legacy.items() if ts >= floor}}, sorted(
        fresh, key=lambda e: e[0].order_time_ms
    )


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


def _fmt_bj_ms(ts_ms: int) -> str:
    if ts_ms <= 0:
        return "-"
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=_BJ_TZ).strftime("%m-%d %H:%M:%S")


def _classify_order_action(side: str, position_side: str) -> tuple[str, str]:
    s = (side or "").upper()
    ps = (position_side or "").upper()
    if ps == "LONG":
        return ("开多", "Open Long") if s == "BUY" else ("平多", "Close Long")
    if ps == "SHORT":
        return ("开空", "Open Short") if s == "SELL" else ("平空", "Close Short")
    return ("买入", "Buy") if s == "BUY" else ("卖出", "Sell")


def _public_fill_line(at_ms: int, qty: float, price: float | None, pnl: float | None = None) -> str:
    parts = [f"{_fmt_bj_ms(at_ms)}.{at_ms % 1000:03}", f"数量 {bark_number(qty)}"]
    if price is not None:
        parts.append(f"均价 {bark_number(price)}")
    if pnl is not None:
        parts.append(f"已实现 {bark_number(pnl)} U")
    return " · ".join(parts)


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
                    time_bj=_fmt_bj_ms(ts_ms),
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
                    opened_at_bj=_fmt_bj_ms(int(opened_ms)),
                    last_action_bj=_fmt_bj_ms(int(last_ms)),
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


def humanize_watcher_error(exc: Exception) -> tuple[str, str]:
    raw = str(exc or "Failed to query Binance public copy-trading endpoint")
    low = raw.lower()
    if "position-history" in low:
        endpoint, label = "position-history", "持仓历史"
    elif "order-history" in low:
        endpoint, label = "order-history", "订单历史"
    else:
        endpoint, label = "portfolio details", "组合详情"
    if "incomplete" in low:
        return f"Binance public {endpoint} is incomplete. Retrying.", f"币安公开{label}未取全，等待重试"
    if any(marker in low for marker in ("code=-1003", "code=429", "http 429")):
        code = "-1003" if "-1003" in low else "429"
        return (
            f"Binance public {endpoint} rate limit ({code}). Try again later.",
            f"币安公开{label}请求受限（{code}），请稍后重试",
        )
    if "11012005" in low or "system is currently busy" in low:
        en_code, zh_code = (" (11012005)", "（11012005）") if "11012005" in low else ("", "")
        return (
            f"Binance public {endpoint} service is temporarily busy{en_code}. Try again later.",
            f"币安公开{label}服务繁忙{zh_code}，请稍后重试",
        )
    if any(k in low for k in ("network error", "timeout", "connect", "ssl", "eof")):
        return (
            f"Cannot reach Binance public copy-trading API ({raw}). If running on a NAS in mainland China, configure an HTTP proxy in Settings.",
            f"无法连接币安公开带单接口（{raw}）。若部署在国内 NAS，请在「设置与连接」底部填写局域网 HTTP 代理地址后重试。",
        )
    if "not found" in low or "invalid" in low:
        return (
            f"Lead trader portfolio not found or private: {raw}",
            f"未找到该币安公开带单组合（可能链接有误或交易员已关闭公开带单）：{raw}",
        )
    return raw, f"盯盘查询异常：{raw}"


def build_demo_copy_watcher_status(
    *,
    interval_sec: int = 10,
    trade_poll_sec: int = 30,
    cooldown_sec: int = 180,
    has_bark: bool = False,
) -> dict[str, Any]:
    """Sanitized demonstration radar payload for Demo Mode (zero personal IDs)."""
    now_ms = int(time.time() * 1000)
    demo_id_1 = "3900000000000000101"
    demo_id_2 = "3900000000000000202"
    return {
        "demo_mode": True,
        "watcher_running": True,
        "interval_sec": int(interval_sec),
        "trade_poll_sec": int(trade_poll_sec),
        "cooldown_sec": int(cooldown_sec),
        "updated_at_ms": now_ms,
        "last_error": "",
        "last_error_zh": "",
        "open_slot_count": 2,
        "channels": {"bark": has_bark},
        "configured_targets": [demo_id_1, demo_id_2],
        "items": [
            {
                "portfolio_id": demo_id_1,
                "close_summary": {"pnl_usd": 642.5, "positions": [{
                    "id": "demo-close", "symbol": "SOLUSDT", "side": "LONG", "closed_at_ms": now_ms - 5400_000,
                    "qty": 120, "avg_close_price": 244.8, "pnl_usd": 642.5, "orders_complete": True,
                    "orders": [{"at_ms": now_ms - 5400_000, "qty": 120, "price": 244.8, "pnl_usd": 642.5}],
                }]},
                "venue": "binance",
                "nickname": "ApexTrend · 趋势量化 (演示)",
                "status": "ACTIVE",
                "portfolio_type": "PUBLIC",
                "enabled": True,
                "slot_alert": True,
                "trade_alert": True,
                "current_copy_count": 398,
                "max_copy_count": 400,
                "available_slots": 2,
                "has_open_slot": True,
                "min_copy_usd": 100.0,
                "aum_usd": 850000.0,
                "copier_assets_usd": 725000.0,
                "lead_margin_balance_usd": 125000.0,
                "public_position_leverages": [{"symbol": "BTCUSDT", "position_side": "LONG", "leverage": 5}],
                "profit_sharing_rate": "10",
                "lead_url": f"https://www.binance.com/zh-CN/copy-trading/lead-details/{demo_id_1}",
                "app_deeplink": "",
                "last_alert_ms": now_ms - 45_000,
                "inferred_positions": [
                    {
                        "symbol": "BTCUSDT",
                        "position_side": "LONG",
                        "side_zh": "多",
                        "qty": 1.25,
                        "avg_entry_price": 91420.0,
                        "notional_usd": 114275.0,
                        "mark_price": 92860.0,
                        "unrealized_pnl_usd": 1800.0,
                        "unrealized_roi_pct": 1.58,
                        "opened_at_bj": "11-24 20:15:08",
                        "last_action_bj": "11-24 22:40:12",
                    },
                    {
                        "symbol": "ETHUSDT",
                        "position_side": "SHORT",
                        "side_zh": "空",
                        "qty": 18.0,
                        "avg_entry_price": 3390.5,
                        "notional_usd": 61029.0,
                        "mark_price": 3348.0,
                        "unrealized_pnl_usd": 765.0,
                        "unrealized_roi_pct": 1.25,
                        "opened_at_bj": "11-24 21:05:44",
                        "last_action_bj": "11-24 21:05:44",
                    },
                ],
                "recent_orders": [
                    {
                        "order_time_ms": now_ms - 1800_000,
                        "time_bj": "11-24 22:40:12",
                        "symbol": "BTCUSDT",
                        "side": "BUY",
                        "position_side": "LONG",
                        "action_zh": "开多",
                        "action_en": "Open Long",
                        "order_type": "LIMIT",
                        "executed_qty": 0.45,
                        "avg_price": 91680.0,
                        "realized_pnl": 0.0,
                    },
                    {
                        "order_time_ms": now_ms - 5400_000,
                        "time_bj": "11-24 21:10:30",
                        "symbol": "SOLUSDT",
                        "side": "SELL",
                        "position_side": "LONG",
                        "action_zh": "平多",
                        "action_en": "Close Long",
                        "order_type": "MARKET",
                        "executed_qty": 120.0,
                        "avg_price": 244.8,
                        "realized_pnl": 642.5,
                    },
                ],
            },
            {
                "portfolio_id": demo_id_2,
                "close_summary": {"pnl_usd": 418.2, "positions": [{
                    "id": "demo-close", "symbol": "ETHUSDT", "side": "LONG", "closed_at_ms": now_ms - 7200_000,
                    "qty": 15, "avg_close_price": 3385, "pnl_usd": 418.2, "orders_complete": True,
                    "orders": [{"at_ms": now_ms - 7200_000, "qty": 15, "price": 3385, "pnl_usd": 418.2}],
                }]},
                "venue": "binance",
                "nickname": "SteadyAlpha · 稳健波段 (演示)",
                "status": "ACTIVE",
                "portfolio_type": "PUBLIC",
                "enabled": True,
                "slot_alert": True,
                "trade_alert": False,
                "current_copy_count": 500,
                "max_copy_count": 500,
                "available_slots": 0,
                "has_open_slot": False,
                "min_copy_usd": 200.0,
                "aum_usd": 320000.0,
                "copier_assets_usd": 272000.0,
                "lead_margin_balance_usd": 48000.0,
                "public_position_leverages": [],
                "profit_sharing_rate": "15",
                "lead_url": f"https://www.binance.com/zh-CN/copy-trading/lead-details/{demo_id_2}",
                "app_deeplink": "",
                "last_alert_ms": 0,
                "inferred_positions": [],
                "recent_orders": [
                    {
                        "order_time_ms": now_ms - 7200_000,
                        "time_bj": "11-24 19:52:05",
                        "symbol": "ETHUSDT",
                        "side": "SELL",
                        "position_side": "LONG",
                        "action_zh": "平多",
                        "action_en": "Close Long",
                        "order_type": "LIMIT",
                        "executed_qty": 15.0,
                        "avg_price": 3385.0,
                        "realized_pnl": 418.2,
                    }
                ],
            },
        ],
    }


class CopyWatcherService:
    """In-process async background service monitoring public copy-trading slots & open positions."""

    def __init__(
        self,
        *,
        store: "LedgerStore",
        interval_sec: float = 10.0,
        cooldown_sec: float = 180.0,
        trade_poll_every_n_cycles: int = 3,
        http_client: httpx.AsyncClient | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.interval_sec = max(3.0, float(interval_sec))
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self.trade_poll_every_n_cycles = max(1, int(trade_poll_every_n_cycles))
        self._injected_client = http_client
        self._clock_fn = clock_fn

        self._lock = asyncio.Lock()
        self._stop_event: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._bg_task: asyncio.Task[None] | None = None
        self._cycles = 0
        self._consecutive_failures = 0
        self._last_trade_poll_mono: dict[str, float] = {}
        self._last_error: str = ""
        self._last_error_zh: str = ""
        self._updated_at_ms: int = 0

        self.performance = PerformanceCache(self._make_client)
        self._bootstrap_legacy_targets()

    def _effective_timings(self, prefs: UserPreferences | None = None) -> tuple[float, float, float]:
        if prefs is None:
            prefs = self.store.get_preferences()
        slot_s = float(max(3, min(300, int(prefs.watcher_interval_sec or self.interval_sec))))
        trade_s = float(max(10, min(600, int(prefs.watcher_trade_interval_sec or (self.interval_sec * self.trade_poll_every_n_cycles)))))
        cool_s = float(max(30, min(3600, int(prefs.watcher_cooldown_sec or self.cooldown_sec))))
        return slot_s, trade_s, cool_s

    def notify_config_changed(self) -> None:
        if self._wake_event is not None:
            self._wake_event.set()

    def _load_state(self) -> dict[str, Any]:
        raw = self.store.get_meta(WATCHER_META_KEY, {})
        if not isinstance(raw, dict):
            raw = {}
        targets = raw.get("targets") if isinstance(raw.get("targets"), list) else []
        snapshots = raw.get("snapshots") if isinstance(raw.get("snapshots"), dict) else {}
        watermarks = raw.get("watermarks") if isinstance(raw.get("watermarks"), dict) else {}
        return {"targets": targets, "snapshots": snapshots, "watermarks": watermarks}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.store.set_meta(WATCHER_META_KEY, state)

    def _bootstrap_legacy_targets(self) -> None:
        state = self._load_state()
        if state["targets"]:
            return
        prefs = self.store.get_preferences()
        legacy_ids = extract_portfolio_ids(",".join(prefs.copy_watcher_targets or []))
        if not legacy_ids:
            return
        now_ms = int(time.time() * 1000)
        state["targets"] = [
            {
                "portfolio_id": pid,
                "venue": "binance",
                "nickname": pid,
                "enabled": True,
                "slot_alert": True,
                "trade_alert": True,
                "added_at_ms": now_ms,
            }
            for pid in legacy_ids
        ]
        self._save_state(state)

    def _sync_prefs_target_ids(self, targets: list[dict[str, Any]]) -> None:
        prefs = self.store.get_preferences()
        ids = [str(t.get("portfolio_id") or "") for t in targets if t.get("portfolio_id")]
        if prefs.copy_watcher_targets != ids:
            prefs.copy_watcher_targets = ids
            self.store.save_preferences(prefs)

    def _make_client(self) -> PublicCopyWatcherClient:
        prefs = self.store.get_preferences()
        return PublicCopyWatcherClient(
            client=self._injected_client,
            proxy_url=prefs.outbound_proxy_url,
        )

    async def start(self) -> None:
        if self._bg_task and not self._bg_task.done():
            return
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._bg_task = asyncio.create_task(self._watch_loop(), name="otl-copy-watcher")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._wake_event is not None:
            self._wake_event.set()
        if self._bg_task is not None:
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass
            self._bg_task = None

    async def _watch_loop(self) -> None:
        assert self._stop_event is not None
        assert self._wake_event is not None
        while not self._stop_event.is_set():
            self._wake_event.clear()
            slot_s, _trade_s, _cool_s = self._effective_timings()
            delay = slot_s + random.uniform(-0.5, 0.5)
            try:
                state = self._load_state()
                has_enabled = any(bool(t.get("enabled", True)) for t in state["targets"])
                saved_demo = self.store.get_meta("demo_mode_override", None)
                if has_enabled and saved_demo is not True:
                    await self.poll_once(force_trades=False)
                    slot_s, _trade_s, _cool_s = self._effective_timings()
                    delay = slot_s + random.uniform(-0.5, 0.5)
                    if self._consecutive_failures > 0:
                        exp = min(5, self._consecutive_failures - 1)
                        delay = min(60.0, slot_s * (2**exp))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Copy watcher background tick error: %s", exc)
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=max(3.0, delay))
            except asyncio.TimeoutError:
                continue

    def has_target(self, portfolio_id: str) -> bool:
        return any(t.get("portfolio_id") == portfolio_id for t in self._load_state()["targets"])

    def get_status(self, *, demo_mode: bool = False) -> dict[str, Any]:
        prefs = self.store.get_preferences()
        slot_s, trade_s, cool_s = self._effective_timings(prefs)
        notifications = prefs.notifications
        destination = bark_destination(notifications)
        has_bark = bool(destination)
        if demo_mode:
            return build_demo_copy_watcher_status(
                has_bark=has_bark,
                interval_sec=int(round(slot_s)),
                trade_poll_sec=int(round(trade_s)),
                cooldown_sec=int(round(cool_s)),
            )

        state = self._load_state()
        targets = state["targets"]
        snapshots = state["snapshots"]

        items: list[dict[str, Any]] = []
        open_slot_total = 0
        for t in targets:
            pid = str(t.get("portfolio_id") or "").strip()
            if not pid:
                continue
            cached = snapshots.get(pid) if isinstance(snapshots.get(pid), dict) else {}
            enabled = bool(t.get("enabled", True))
            has_open = bool(cached.get("has_open_slot", False)) and enabled and not cached.get("probe_error")
            avail = int(cached.get("available_slots") or 0) if enabled else 0
            if has_open:
                open_slot_total += avail
            lead_url = cached.get("lead_url") or f"https://www.binance.com/zh-CN/copy-trading/lead-details/{pid}"
            items.append(
                {
                    "portfolio_id": pid,
                    "venue": str(t.get("venue") or "binance"),
                    "nickname": str(cached.get("nickname") or t.get("nickname") or pid),
                    "status": str(cached.get("status") or ("PAUSED" if not enabled else "PENDING")),
                    "portfolio_type": str(cached.get("portfolio_type") or "PUBLIC"),
                    "enabled": enabled,
                    "slot_alert": has_bark and bool(t.get("slot_alert", True)),
                    "trade_alert": has_bark and bool(t.get("trade_alert", True)),
                    "current_copy_count": int(cached.get("current_copy_count") or 0),
                    "max_copy_count": int(cached.get("max_copy_count") or 0),
                    "available_slots": int(cached.get("available_slots") or 0),
                    "has_open_slot": bool(has_open),
                    "min_copy_usd": float(cached.get("min_copy_usd") or 0.0),
                    "aum_usd": cached.get("aum_usd"),
                    "copier_assets_usd": cached.get("copier_assets_usd"),
                    "leverage_lookup_failed": bool(cached.get("leverage_lookup_failed")),
                    "lead_margin_balance_usd": cached.get("lead_margin_balance_usd"),
                    "public_position_leverages": cached.get("public_position_leverages") or [],
                    "profit_sharing_rate": str(cached.get("profit_sharing_rate") or ""),
                    "lead_url": lead_url,
                    "app_deeplink": str(cached.get("app_deeplink") or ""),
                    "last_alert_ms": int(cached.get("last_alert_ms") or 0),
                    "slot_updated_at_ms": int(cached.get("slot_updated_at_ms") or 0),
                    "trade_updated_at_ms": int(cached.get("trade_updated_at_ms") or 0),
                    "trade_stale": bool(cached.get("trade_stale", not cached.get("trade_updated_at_ms"))),
                    "trade_error": cached.get("trade_error", ""),
                    "trade_error_zh": cached.get("trade_error_zh", ""),
                    "uncertain_symbols": cached.get("uncertain_symbols", []),
                    "pending_alert_count": (int(bool(cached.get("slot_pending"))) + len(cached.get("pending_trades", [])))
                                           if destination and destination == cached.get("pending_destination") else 0,
                    "inferred_positions": positions_with_leverage_estimates(cached),
                    "recent_orders": list(cached.get("recent_orders") or []),
                    "close_summary": cached.get("close_summary"),
                    "probe_error": str(cached.get("probe_error") or ""),
                    "probe_error_zh": str(cached.get("probe_error_zh") or ""),
                }
            )

        return {
            "demo_mode": False,
            "watcher_running": bool(self._bg_task and not self._bg_task.done()),
            "interval_sec": int(round(slot_s)),
            "trade_poll_sec": int(round(trade_s)),
            "cooldown_sec": int(round(cool_s)),
            "updated_at_ms": self._updated_at_ms,
            "last_error": self._last_error,
            "last_error_zh": self._last_error_zh,
            "open_slot_count": open_slot_total,
            "channels": {"bark": has_bark},
            "configured_targets": [str(t.get("portfolio_id")) for t in targets if t.get("portfolio_id")],
            "items": items,
        }

    async def add_targets(
        self,
        raw_input: str,
        *,
        slot_alert: bool = True,
        trade_alert: bool = True,
    ) -> list[dict[str, Any]]:
        inputs = _watch_target_inputs(raw_input)
        if not inputs:
            raise ValueError(
                "未识别到有效的带单员 ID。请粘贴币安带单员分享链接（含 lead-details/数字）或 15～22 位数字组合 ID。"
            )

        # Probes happen outside the polling lock. A later refresh or removal must win.
        initial = self._load_state()
        revisions = {
            row["portfolio_id"]: (
                row.get("added_at_ms"),
                initial["snapshots"].get(row["portfolio_id"], {}).get("revision", 0),
            )
            for row in initial["targets"]
        }
        watcher_client = self._make_client()
        try:
            probed: list[tuple[PortfolioSlotSnapshot, LeadTradeActivity | None, tuple[str, str] | None]] = []
            pids: list[str] = []
            for value in inputs:
                pid = value if value.isdigit() else await watcher_client.resolve_share_url(value)
                if pid not in pids:
                    pids.append(pid)
            for pid in pids:
                snap = await watcher_client.fetch_slot_snapshot(pid)
                history_error = None
                act: LeadTradeActivity | None = None
                try:
                    act = await watcher_client.fetch_trade_activity(pid)
                except Exception as exc:
                    history_error = humanize_watcher_error(exc)
                    logger.debug("Initial trade activity fetch skipped for %s: %s", pid, exc)
                probed.append((snap, act, history_error))
        finally:
            await watcher_client.aclose()

        async with self._lock:
            state = self._load_state()
            targets: list[dict[str, Any]] = list(state["targets"])
            snapshots: dict[str, Any] = dict(state["snapshots"])
            watermarks: dict[str, Any] = dict(state["watermarks"])
            now_ms = int(time.time() * 1000)

            has_bark = bark_configured(self.store.get_preferences().notifications)
            existing_by_id = {str(t.get("portfolio_id")): t for t in targets}
            added_rows: list[dict[str, Any]] = []
            for snap, act, history_error in probed:
                pid = snap.portfolio_id
                previous = snapshots.get(pid, {})
                existing = existing_by_id.get(pid)
                observed = (existing.get('added_at_ms'), previous.get('revision', 0)) if existing else None
                if observed != revisions.get(pid):
                    if existing:
                        added_rows.append(previous)
                    continue
                if pid not in watermarks:
                    if act is None:
                        watermarks[pid] = {"floor_ms": now_ms, "seen": {}}
                    else:
                        watermarks[pid], _ = _advance_cursor(None, act.orders, now_ms)

                if pid in existing_by_id:
                    existing_by_id[pid]["nickname"] = snap.nickname
                    existing_by_id[pid].setdefault("enabled", True)
                    existing_by_id[pid].setdefault("slot_alert", has_bark and bool(slot_alert))
                    existing_by_id[pid].setdefault("trade_alert", has_bark and bool(trade_alert))
                else:
                    row = {
                        "portfolio_id": pid,
                        "venue": "binance",
                        "nickname": snap.nickname,
                        "enabled": True,
                        "slot_alert": has_bark and slot_alert,
                        "trade_alert": has_bark and trade_alert,
                        "added_at_ms": now_ms,
                    }
                    targets.append(row)
                    existing_by_id[pid] = row

                snap_dict = self._snapshot(snap, act, snapshots.get(pid, {}), now_ms, history_error=history_error)
                if "close_alerts" not in snap_dict:
                    snap_dict["close_alerts"] = self._close_cursor(previous, initial["watermarks"].get(pid, {}), now_ms)
                snapshots[pid] = snap_dict
                added_rows.append(snap_dict)

            state["targets"] = targets
            state["snapshots"] = snapshots
            state["watermarks"] = watermarks
            self._save_state(state)
            self._sync_prefs_target_ids(targets)
            self._updated_at_ms = now_ms
            self._last_error = ""
            self._last_error_zh = ""
            return added_rows

    def set_target_ids_bulk(self, raw_targets: Sequence[str]) -> list[str]:
        pids = extract_portfolio_ids(",".join(str(x) for x in raw_targets))
        state = self._load_state()
        existing = {str(t.get("portfolio_id")): t for t in state["targets"]}
        now_ms = int(time.time() * 1000)
        has_bark = bark_configured(self.store.get_preferences().notifications)
        new_targets: list[dict[str, Any]] = []
        for pid in pids:
            if pid in existing:
                new_targets.append(existing[pid])
            else:
                new_targets.append(
                    {
                        "portfolio_id": pid,
                        "venue": "binance",
                        "nickname": pid,
                        "enabled": True,
                        "slot_alert": has_bark,
                        "trade_alert": has_bark,
                        "added_at_ms": now_ms,
                    }
                )
        state["targets"] = new_targets
        # Prune removed snapshots
        keep_set = set(pids)
        state["snapshots"] = {k: v for k, v in state["snapshots"].items() if k in keep_set}
        state["watermarks"] = {k: v for k, v in state["watermarks"].items() if k in keep_set}
        self._save_state(state)
        self._sync_prefs_target_ids(new_targets)
        return list(pids)

    def update_target(
        self,
        portfolio_id: str,
        *,
        enabled: bool | None = None,
        slot_alert: bool | None = None,
        trade_alert: bool | None = None,
    ) -> dict[str, Any]:
        pid = (portfolio_id or "").strip()
        state = self._load_state()
        found = None
        for t in state["targets"]:
            if str(t.get("portfolio_id")) == pid:
                if (slot_alert or trade_alert) and not bark_configured(self.store.get_preferences().notifications):
                    raise ValueError("请先配置 Bark，再开启手机提醒 / Configure Bark to enable mobile alerts")
                previous = state["snapshots"].get(pid, {})
                if enabled is False or trade_alert is False:
                    previous.pop("pending_trades", None)
                if enabled is False or slot_alert is False:
                    previous.pop("slot_pending", None)
                if (enabled is True and not t.get("enabled", True)) or (trade_alert is True and not t.get("trade_alert", True)):
                    resumed = int(time.time() * 1000)
                    state["watermarks"][pid] = {"floor_ms": resumed, "seen": {}}
                    previous["close_alerts"] = self._close_cursor({}, {}, resumed)
                if enabled is not None:
                    t["enabled"] = bool(enabled)
                if slot_alert is not None:
                    t["slot_alert"] = bool(slot_alert)
                if trade_alert is not None:
                    t["trade_alert"] = bool(trade_alert)
                found = t
                break
        if found is None:
            raise KeyError(f"Watched portfolio {pid} not found")
        self._save_state(state)
        return dict(found)

    def remove_target(self, portfolio_id: str) -> bool:
        pid = (portfolio_id or "").strip()
        state = self._load_state()
        before = len(state["targets"])
        state["targets"] = [t for t in state["targets"] if str(t.get("portfolio_id")) != pid]
        if len(state["targets"]) == before:
            return False
        state["snapshots"].pop(pid, None)
        state["watermarks"].pop(pid, None)
        self._last_trade_poll_mono.pop(pid, None)
        self._save_state(state)
        self._sync_prefs_target_ids(state["targets"])
        return True

    @staticmethod
    def _snapshot(
        snap: PortfolioSlotSnapshot,
        act: LeadTradeActivity | None,
        previous: dict,
        wall_ms: int,
        *,
        history_error: tuple[str, str] | None = None,
    ) -> dict:
        row = {
            **previous,
            **asdict(snap),
            "available_slots": snap.available_slots,
            "has_open_slot": snap.has_open_slot,
            "lead_url": snap.lead_url,
            "app_deeplink": snap.app_deeplink,
            "slot_updated_at_ms": wall_ms,
            "probe_error": "",
            "probe_error_zh": "",
            "revision": previous.get("revision", 0) + 1,
        }
        row.setdefault("last_alert_ms", 0)
        if snap.public_position_leverages is None:
            row["public_position_leverages"] = previous.get("public_position_leverages") or []
            row["leverage_lookup_failed"] = bool(previous.get("leverage_lookup_failed"))
        row.setdefault("inferred_positions", [])
        row.setdefault("recent_orders", [])
        row.setdefault("trade_updated_at_ms", 0)
        if not snap.has_open_slot:
            row.update(slot_reset=True, slot_pending=False, slot_blocked_until_ms=0)
        if act is not None:
            row.update(
                inferred_positions=[asdict(p) for p in act.inferred_positions],
                recent_orders=[asdict(o) for o in act.recent_orders],
                close_summary=act.close_summary,
                uncertain_symbols=list(act.uncertain_symbols),
                trade_updated_at_ms=wall_ms,
                trade_stale=False,
                trade_error="",
                trade_error_zh="",
            )
        elif history_error:
            row.update(trade_stale=True, trade_error=history_error[0], trade_error_zh=history_error[1])
        return row

    @staticmethod
    def _trade_kind(action: str) -> AlertKind:
        if action in ("开多", "开空"):
            return "watch_open"
        if action.startswith("首次减仓") or action in ("平多", "平空"):
            return "watch_reduce"
        if action.endswith("全部平仓"):
            return "watch_close"
        return "watch_one_way"

    @staticmethod
    def _trade_messages(
        snap: PortfolioSlotSnapshot, act: LeadTradeActivity, fresh: Sequence[tuple[LeadOrderRecord, str]], policy: NotificationPolicy
    ) -> list[dict]:
        groups: dict[tuple[str, str, str], list[tuple[LeadOrderRecord, str]]] = {}
        for order, event_key in fresh:
            if not policy.allows(CopyWatcherService._trade_kind(order.action_zh), at_ms=order.order_time_ms):
                continue
            groups.setdefault((order.symbol, order.position_side, order.action_zh), []).append((order, event_key))
        positions = {(p.symbol, p.position_side): p for p in act.inferred_positions}
        messages = []
        for (symbol, side, action), events in groups.items():
            legs = sorted((order for order, _ in events), key=lambda o: o.order_time_ms)
            collapse_key = json.dumps(["copy-trade", snap.portfolio_id, sorted(key for _, key in events)])
            bark_id = hashlib.sha256(collapse_key.encode()).hexdigest()
            qty = sum(Decimal(str(o.executed_qty)) for o in legs)
            avg = sum(o.executed_qty * o.avg_price for o in legs) / float(qty)
            pnl = sum(o.realized_pnl for o in legs)
            parts = [
                f"({len(legs)}笔合并) " if len(legs) > 1 else "",
                f"数量 {qty:f} 均价 {bark_number(avg)}",
            ]
            is_exit = CopyWatcherService._trade_kind(action) == "watch_reduce"
            if (is_exit or pnl) and all(o.pnl_disclosed for o in legs):
                parts.append(f"｜已实现 {bark_number(pnl)} U")
            position = positions.get((symbol, side))
            if position:
                parts.append(
                    f"｜在途{position.side_zh} {position.qty:g} 推算均价 {bark_number(position.avg_entry_price)}"
                )
            elif side in ("LONG", "SHORT"):
                parts.append(f"｜未推算到在途{'多' if side == 'LONG' else '空'}仓")
            parts.append(f" (北京时间 {legs[-1].time_bj}.{legs[-1].order_time_ms % 1000:03})")
            body = "".join(parts)
            if len(legs) > 1:
                lines = (_public_fill_line(o.order_time_ms, o.executed_qty, o.avg_price,
                                           o.realized_pnl if is_exit and o.pnl_disclosed else None) for o in reversed(legs))
                body = with_order_details(body, lines, len(legs))
            messages.append(
                {
                    "category": CopyWatcherService._trade_kind(action),
                    "title": f"📊 {snap.nickname} {symbol} {action}",
                    "body": body,
                    "bark_params": {"id": bark_id, "sound": "bell", "level": "timeSensitive", "group": "binance-copy-trade"},
                }
            )
        return messages

    @staticmethod
    def _receipt_key(pos: dict) -> str:
        # Fallback IDs in older snapshots include the mutable settlement time.
        identity = str(pos["id"])
        prefix, sep, rest = identity.partition(":")
        opened = rest.partition(":")[0]
        if sep and prefix == pos["side"] and opened.isdecimal() and int(opened) > 0:
            identity = f"opened-{opened}"
        return f"{pos['symbol']}:{pos['side']}:{identity}"

    @staticmethod
    def _close_cursor(previous: dict, order_cursor: dict | None, start_ms: int) -> dict:
        if "close_alerts" in previous:
            return previous["close_alerts"]
        # An upgraded target may already have alerted for dozens of reductions.
        # Seed it from its durable order cursor, including orders outside the 15-row preview.
        receipts = (previous.get("close_summary") or {}).get("positions", [])
        settled = {CopyWatcherService._receipt_key(p): p["closed_at_ms"] for p in receipts}
        last_close = {}
        for p in receipts:
            key = (p["symbol"], p["side"])
            last_close[key] = max(last_close.get(key, 0), p["closed_at_ms"])
        reductions = {}
        for group in (order_cursor.get("buckets", {}) if isinstance(order_cursor, dict) else {}):
            at, symbol, direction, side, _ = group.split(":", 4)
            if (side, direction) in (("LONG", "SELL"), ("SHORT", "BUY")) and int(at) > last_close.get((symbol, side), 0):
                key = f"{symbol}:{side}"
                reductions[key] = min(reductions.get(key, int(at)), int(at))
        return {"since_ms": previous.get("trade_updated_at_ms") or start_ms, "settled": settled, "reductions": reductions}

    @staticmethod
    def _exit_side(order: LeadOrderRecord) -> str:
        side = "LONG" if order.side == "SELL" else "SHORT"
        if order.position_side == side or (order.position_side == "BOTH" and (order.one_way_reduction or order.realized_pnl)):
            return side
        return ""

    def _position_messages(
        self, snap: PortfolioSlotSnapshot, summary: dict, act: LeadTradeActivity | None,
        fresh: Sequence[tuple[LeadOrderRecord, str]], cursor: dict, wall_ms: int, policy: NotificationPolicy,
    ) -> list[dict]:
        settled = cursor["settled"]
        reductions = cursor["reductions"]
        cutoff = wall_ms - ORDER_HISTORY_WINDOW_MS
        closed_through = {}
        for identity, closed in list(settled.items()):
            if closed < cutoff:
                del settled[identity]
                continue
            key = ":".join(identity.split(":", 2)[:2])
            closed_through[key] = max(closed_through.get(key, 0), closed)
        messages = []
        ended_reductions = cursor.setdefault("recheck_after_close", {})
        for pos in reversed(summary["positions"]):
            side, symbol, closed = pos["side"], pos["symbol"], pos["closed_at_ms"]
            key = f"{symbol}:{side}"
            identity = self._receipt_key(pos)
            new = identity not in settled and closed >= cursor["since_ms"]
            settled[identity] = max(settled.get(identity, 0), closed)
            closed_through[key] = max(closed_through.get(key, 0), closed)
            if key in reductions and reductions[key] <= closed:
                reductions.pop(key)
                ended_reductions[key] = closed
            if not new or not policy.allows("watch_close", at_ms=closed):
                continue
            label = {"LONG": "多仓", "SHORT": "空仓"}.get(side, "仓位")
            parts = []
            if pos["qty"] is not None:
                parts.append(f"累计平仓数量 {Decimal(str(pos['qty'])):f}")
            if pos["avg_close_price"] is not None:
                parts.append(f"平仓均价 {bark_number(pos['avg_close_price'])}")
            if pos["orders_complete"]:
                parts.append(f"{len(pos['orders'])} 笔平仓")
            pnl = pos["pnl_usd"]
            parts.append(f"结算收益 {'+' if pnl > 0 else ''}{bark_number(pnl)} U" if pnl is not None else "结算收益未公开")
            parts.append(f"北京时间 {_fmt_bj_ms(closed)}")
            orders = pos["orders"]
            if not pos["orders_complete"]:
                parts.append(f"已匹配 {len(orders)} 笔，逐笔明细不全" if orders else "逐笔明细未取得")
            lines = (_public_fill_line(o["at_ms"], o["qty"], o.get("price"), o.get("pnl_usd")) for o in orders)
            bark_id = hashlib.sha256(f"copy-settlement:{snap.portfolio_id}:{identity}".encode()).hexdigest()
            messages.append({
                "category": "watch_close",
                "title": f"📊 {snap.nickname} {symbol} {label}全部平仓",
                "body": with_order_details("｜".join(parts), lines, len(orders)),
                "bark_params": {"id": bark_id, "sound": "bell", "level": "timeSensitive", "group": "binance-copy-trade"},
            })

        if act is None:
            return messages
        # A late receipt can split a series of reductions that was previously
        # treated as a single position. Recover the first exit of the reopened side.
        candidates = list(fresh)
        if ended_reductions:
            fresh_orders = {order for order, _ in fresh}
            for order in reversed(act.orders):
                side = self._exit_side(order)
                key = f"{order.symbol}:{side}"
                if key in ended_reductions and order.order_time_ms > closed_through.get(key, ended_reductions[key]):
                    if order not in fresh_orders:
                        candidates.append((order, f"reopened:{_order_group(order)}:{order.order_id}"))
                    del ended_reductions[key]
            ended_reductions.clear()
            candidates.sort(key=lambda pair: pair[0].order_time_ms)
        ordinary = []
        for order, event_key in candidates:
            side = self._exit_side(order)
            if not side:
                ordinary.append((order, event_key))
                continue
            key = f"{order.symbol}:{side}"
            if key in reductions or order.order_time_ms <= closed_through.get(key, 0):
                continue
            reductions[key] = order.order_time_ms
            first = replace(order, position_side=side, action_zh="首次减仓（多）" if side == "LONG" else "首次减仓（空）")
            ordinary.append((first, event_key))
        return messages + self._trade_messages(snap, act, ordinary, policy)

    @staticmethod
    def _target(state: dict, original: dict) -> dict | None:
        return next(
            (
                row
                for row in state["targets"]
                if row["portfolio_id"] == original["portfolio_id"]
                and row.get("added_at_ms") == original.get("added_at_ms")
            ),
            None,
        )

    async def _send_pending(self, original: dict, message: dict, *, slot: bool = False) -> None:
        pid = original["portfolio_id"]
        state = self._load_state()
        target = self._target(state, original)
        setting = "slot_alert" if slot else "trade_alert"
        if not target or not target.get("enabled", True) or not target.get(setting, True):
            return
        row = state["snapshots"][pid]
        if not (row.get("slot_pending") if slot else message in row.get("pending_trades", [])):
            return
        notifications = self.store.get_preferences().notifications
        if row.get("pending_destination") != bark_destination(notifications):
            return
        # Queues created before categories were stored still obey the user's filters.
        category = "watch_slot" if slot else message.get("category") or self._trade_kind(message["title"].rsplit(" ", 1)[-1])
        result = await dispatch_notification(notifications, **{**message, "category": category}, client=self._injected_client)
        if not result["ok"] and not result.get("skipped"):
            return
        # A UI action may have removed or replaced the target during the HTTP request.
        state = self._load_state()
        if self._target(state, original) is None:
            return
        row = state["snapshots"][pid]
        if slot:
            row["slot_pending"] = False
            if result["ok"]:
                row.update(slot_reset=False, last_alert_ms=int(time.time() * 1000))
        elif message in row.get("pending_trades", []):
            row["pending_trades"].remove(message)
        self._save_state(state)

    @staticmethod
    def _bind_pending(row: dict, destination: str, wall_ms: int, cooldown_sec: float) -> None:
        if row.get("pending_destination") == destination:
            if "close_alerts" not in row and row.get("pending_trades"):
                # Collapse old per-poll exit messages before the first retry after upgrade.
                kept, exit_groups = [], set()
                for message in row["pending_trades"]:
                    words = str(message.get("title", "")).rsplit(" ", 2)
                    if len(words) == 3 and words[-1] in ("平多", "平空"):
                        group = tuple(words[-2:])
                        if group in exit_groups:
                            continue
                        exit_groups.add(group)
                    kept.append(message)
                row["pending_trades"] = kept
            for message in row.get("pending_trades", []):
                params = message.setdefault("bark_params", {})
                if not params.get("id"):
                    # Persist an ID before retrying a notification queued by an older release.
                    params["id"] = uuid4().hex
            return
        # A pending notification belongs to the device selected when the event was observed.
        if row.get("slot_pending"):
            row["slot_blocked_until_ms"] = wall_ms + int(cooldown_sec * 1000)
        row.update(pending_destination=destination, slot_pending=False, pending_trades=[])

    async def _poll_target(
        self,
        target: dict,
        client: PublicCopyWatcherClient,
        force_trades: bool,
        trade_sec: float,
        cooldown_sec: float,
    ) -> tuple[str, str] | None:
        pid = target["portfolio_id"]
        now = self._clock_fn()
        wall_ms = int(time.time() * 1000)
        last_trade = self._last_trade_poll_mono.get(pid)
        due = force_trades or last_trade is None or now - last_trade >= trade_sec
        try:
            snap = await client.fetch_slot_snapshot(pid, refresh_positions=due)
        except Exception as exc:
            error = humanize_watcher_error(exc)
            state = self._load_state()
            if self._target(state, target) is not None:
                row = state["snapshots"].setdefault(pid, {})
                row.update(
                    probe_error=error[0],
                    probe_error_zh=error[1],
                    trade_stale=True,
                    aum_usd=None,
                    copier_assets_usd=None,
                    leverage_lookup_failed=False,
                    lead_margin_balance_usd=None,
                    public_position_leverages=[],
                    revision=row.get("revision", 0) + 1,
                )
                self._bind_pending(
                    row, bark_destination(self.store.get_preferences().notifications), wall_ms, cooldown_sec
                )
                self._save_state(state)
                for msg in list(row.get("pending_trades", [])):
                    await self._send_pending(target, msg)
            return error

        current = self._target(self._load_state(), target)
        if current is None or not current.get("enabled", True):
            return None
        act = None
        history_error = None
        settlements = None
        if due:
            self._last_trade_poll_mono[pid] = now
            try:
                act = await client.fetch_trade_activity(pid, now_ms=wall_ms)
                settlements = act.close_summary
            except Exception as exc:
                if isinstance(exc, IncompleteOrderHistory):
                    settlements = exc.settlements
                history_error = humanize_watcher_error(exc)
                logger.debug("Trade activity fetch failed for %s: %s", pid, exc)

        state = self._load_state()
        current = self._target(state, target)
        if current is None:
            return None
        enabled = current.get("enabled", True)
        notifications = self.store.get_preferences().notifications
        destination = bark_destination(notifications)
        has_bark = bool(destination)
        row = self._snapshot(
            snap, act, state["snapshots"].get(pid, {}), wall_ms, history_error=history_error
        )
        self._bind_pending(row, destination, wall_ms, cooldown_sec)
        if settlements is not None:
            previous = state["snapshots"].get(pid, {})
            if act is None:
                cached = {self._receipt_key(p): p for p in (previous.get("close_summary") or {}).get("positions", [])}
                for pos in settlements["positions"]:
                    old = cached.get(self._receipt_key(pos))
                    if old and old["qty"] == pos["qty"] and old["closed_at_ms"] == pos["closed_at_ms"]:
                        pos.update(orders=old["orders"], orders_complete=old["orders_complete"])
                row["close_summary"] = settlements
            close_cursor = self._close_cursor(previous, state["watermarks"].get(pid), current.get("added_at_ms", wall_ms))
            row["close_alerts"] = close_cursor
            fresh = []
            if act is not None:
                cursor, fresh = _advance_cursor(
                    state["watermarks"].get(pid), act.orders, wall_ms, state["snapshots"].get(pid, {}).get("recent_orders", [])
                )
                state["watermarks"][pid] = cursor
            messages = self._position_messages(snap, settlements, act, fresh, close_cursor, wall_ms, notifications.policy)
            if enabled and has_bark and current.get("trade_alert", True):
                row.setdefault("pending_trades", []).extend(
                    m for m in messages if notifications.policy.allows(m["category"])
                )
        if not (enabled and has_bark and current.get("trade_alert", True)):
            row.pop("pending_trades", None)
        slot_due = (
            row.get("slot_reset")
            or not row["last_alert_ms"]
            or wall_ms - row["last_alert_ms"] >= cooldown_sec * 1000
        )
        row["slot_pending"] = bool(
            enabled
            and has_bark
            and current.get("slot_alert", True)
            and snap.has_open_slot
            and notifications.policy.allows("watch_slot")
            and slot_due
            and wall_ms >= row.get("slot_blocked_until_ms", 0)
        )
        state["snapshots"][pid] = row
        # Save the observation, cursor and pending notifications together before contacting Bark.
        self._save_state(state)
        if row["slot_pending"]:
            await self._send_pending(
                target,
                {
                    "title": f"🚨 {snap.nickname} 空出 {snap.available_slots} 个跟单名额！",
                    "body": f"当前 {snap.current_copy_count}/{snap.max_copy_count} (起跟 {snap.min_copy_usd:.0f} USDT)，点此通知直跳币安App秒抢",
                    "url": snap.app_deeplink,
                    "bark_params": {
                        "call": "1",
                        "sound": "alarm",
                        "level": "timeSensitive",
                        "group": "binance-copy-slot",
                    },
                },
                slot=True,
            )
        for message in list(row.get("pending_trades", [])):
            await self._send_pending(target, message)
        return None

    async def poll_once(self, *, force_trades: bool = False) -> dict[str, Any]:
        async with self._lock:
            targets = [t for t in self._load_state()["targets"] if t.get("enabled", True)]
            if not targets:
                return self.get_status(demo_mode=False)
            self._cycles += 1
            _, trade_sec, cooldown_sec = self._effective_timings()
            client = self._make_client()
            # Slow public endpoints or a Bark timeout for one trader must leave other probes running.
            limit = asyncio.Semaphore(4)

            async def check(target: dict) -> tuple[str, str] | None:
                async with limit:
                    current = self._target(self._load_state(), target)
                    if current is None or not current.get("enabled", True):
                        return None
                    return await self._poll_target(target, client, force_trades, trade_sec, cooldown_sec)

            try:
                results = await asyncio.gather(*(check(t) for t in targets))
                errors = [error for error in results if error]
            finally:
                await client.aclose()
            self._consecutive_failures = self._consecutive_failures + 1 if len(errors) == len(targets) else 0
            self._last_error, self._last_error_zh = errors[-1] if errors else ("", "")
            self._updated_at_ms = int(time.time() * 1000)
            return self.get_status(demo_mode=False)

    async def send_test_ring(
        self, portfolio_id: str = "", *, notifications: NotificationSettings | None = None
    ) -> dict[str, Any]:
        n = notifications or self.store.get_preferences().notifications
        state = self._load_state()
        pid = (portfolio_id or "").strip()

        cached = state["snapshots"].get(pid) if pid and isinstance(state["snapshots"].get(pid), dict) else None
        if cached:
            nick = str(cached.get("nickname") or pid)
            cur_c = int(cached.get("current_copy_count") or 0)
            max_c = int(cached.get("max_copy_count") or 0)
            avail = int(cached.get("available_slots") or 0)
            min_u = float(cached.get("min_copy_usd") or 0.0)
            title = f"[测试] 盯盘已就绪：{nick}"
            body = f"当前 {cur_c}/{max_c} (空位 {avail}｜起跟 {min_u:.0f}U)。实际空位提醒可点开币安跟单页。"
            return await dispatch_notification(
                n,
                title=title,
                body=body,
                bark_params={
                    "sound": "bell",
                    "level": "timeSensitive",
                    "group": "binance-copy-slot",
                },
                client=self._injected_client,
            )

        return await dispatch_notification(
            n,
            title="OpenTradeLedger · 推送通知已就绪",
            body="这是设备验证通知。账本会按账户汇总新平仓入账，并报告同步异常；公开盯盘提醒按交易员设置发送。",
            bark_params={"sound": "bell", "level": "timeSensitive"},
            client=self._injected_client,
        )
